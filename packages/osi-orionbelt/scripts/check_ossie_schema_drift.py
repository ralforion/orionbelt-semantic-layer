# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
"""Detect drift between the vendored Ossie core-spec schema and upstream.

Fetches the current Apache Ossie ``core-spec/ossie-schema.json`` and compares it
with the copy vendored in this package: first the structural surface (``$defs``
names, per-def properties + ``required`` + enum members), then everything else,
so a property whose type changed or a definition whose wording changed is drift
too. Upstream has changed a rule by rewording a description alone
(apache/ossie#868). Prints a Markdown report and exits non-zero when they differ,
so a scheduled CI job can open an issue.

Exit codes:

- ``0``: in sync, or the fetch failed for a transient reason (network, server
  error, a response cut short).
- ``1``: drift; the report lists it. Nothing else exits 1: an uncaught exception
  would, and it would file a drift issue with an empty report.
- ``2``: the check itself is broken: the upstream URL is gone (HTTP 404/410),
  does not serve a JSON schema, or the check failed in a way it does not expect.
  Upstream moved the schema once (``osi-schema.json`` -> ``ossie-schema.json``)
  and the check kept passing on a 404, so this must fail the run instead of
  reading as "in sync".

Usage::

    python check_ossie_schema_drift.py           # fetch upstream, diff, exit 1 on drift
    python check_ossie_schema_drift.py --help
"""

from __future__ import annotations

import http.client
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

UPSTREAM_URL = "https://raw.githubusercontent.com/apache/ossie/main/core-spec/ossie-schema.json"
EXIT_IN_SYNC = 0
EXIT_DRIFT = 1
EXIT_BROKEN = 2
# The schema is not at the URL any more: the check has to be repointed.
_GONE = frozenset({404, 410})
VENDORED = (
    Path(__file__).resolve().parent.parent / "src" / "osi_orionbelt" / "schemas" / "osi-schema.json"
)


def _defs(schema: dict[str, Any]) -> dict[str, Any]:
    return schema.get("$defs") or schema.get("definitions") or {}


def _version_const(schema: dict[str, Any]) -> Any:
    """The pinned document `version` const (e.g. "0.2.0.dev0").

    Ossie hard-pins the document version via ``properties.version.const``, and
    two structurally different schemas can share the same value - so a change
    here (e.g. the ``.dev0`` -> released ``0.2.0`` flip) is itself drift worth
    catching, independent of the ``$defs`` surface.
    """
    return schema.get("properties", {}).get("version", {}).get("const")


def _fingerprint(schema: dict[str, Any]) -> dict[str, Any]:
    """Structural surface we depend on: per-def props, required, enum."""
    out: dict[str, Any] = {}
    for name, spec in _defs(schema).items():
        out[name] = {
            "properties": sorted((spec.get("properties") or {}).keys()),
            "required": sorted(spec.get("required") or []),
            "enum": spec.get("enum"),
        }
    return out


def _changed_keys(old: Any, new: Any, skip: tuple[str, ...] = ()) -> list[str]:
    """The keys, outside *skip*, whose value differs between two schema objects."""
    old = old if isinstance(old, dict) else {}
    new = new if isinstance(new, dict) else {}
    return sorted(k for k in set(old) | set(new) if k not in skip and old.get(k) != new.get(k))


def _root(schema: dict[str, Any]) -> dict[str, Any]:
    """The schema outside ``$defs``, its version const left out (reported apart)."""
    root = {k: v for k, v in schema.items() if k not in ("$defs", "definitions")}
    version = (root.get("properties") or {}).get("version")
    if isinstance(version, dict) and "const" in version:
        root["properties"] = {**root["properties"], "version": {**version, "const": None}}
    return root


def _quoted(keys: list[str]) -> str:
    return ", ".join(f"`{k}`" for k in keys)


def diff(vendored: dict[str, Any], upstream: dict[str, Any]) -> list[str]:
    """Return human-readable drift lines; empty list means in sync."""
    lines: list[str] = []

    v_ver, u_ver = _version_const(vendored), _version_const(upstream)
    if v_ver != u_ver:
        lines.append(f"- **document `version` const changed** `{v_ver}` -> `{u_ver}`")
    root_changed = _changed_keys(_root(vendored), _root(upstream))
    if root_changed:
        lines.append(f"- **document root changed upstream:** {_quoted(root_changed)}")

    v, u = _fingerprint(vendored), _fingerprint(upstream)
    v_defs, u_defs = _defs(vendored), _defs(upstream)

    for name in sorted(set(u) - set(v)):
        lines.append(f"- **def added upstream:** `{name}`")
    for name in sorted(set(v) - set(u)):
        lines.append(f"- **def removed upstream:** `{name}`")

    for name in sorted(set(v) & set(u)):
        vp, up = set(v[name]["properties"]), set(u[name]["properties"])
        for p in sorted(up - vp):
            lines.append(f"- `{name}`: **property added upstream** `{p}`")
        for p in sorted(vp - up):
            lines.append(f"- `{name}`: **property removed upstream** `{p}`")
        if v[name]["required"] != u[name]["required"]:
            lines.append(
                f"- `{name}`: **required changed** {v[name]['required']} -> {u[name]['required']}"
            )
        if v[name]["enum"] != u[name]["enum"]:
            lines.append(f"- `{name}`: **enum changed** {v[name]['enum']} -> {u[name]['enum']}")
        # Beyond the surface above: a property whose definition changed (its
        # type, its description) and any other keyword of the definition.
        v_props = v_defs[name].get("properties") or {}
        u_props = u_defs[name].get("properties") or {}
        for p in sorted(vp & up):
            if v_props[p] != u_props[p]:
                lines.append(f"- `{name}`: **property changed upstream** `{p}`")
        other = _changed_keys(v_defs[name], u_defs[name], skip=("properties", "required", "enum"))
        if other:
            lines.append(f"- `{name}`: **changed upstream:** {_quoted(other)}")
    return lines


def _broken(reason: str) -> int:
    print(f"## Ossie schema drift check is broken\n\n{reason}")
    return EXIT_BROKEN


def _check() -> int:
    vendored = json.loads(VENDORED.read_text())
    try:
        with urllib.request.urlopen(UPSTREAM_URL, timeout=30) as resp:  # noqa: S310 (trusted host)
            body = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code in _GONE:
            return _broken(
                f"Upstream answered HTTP {exc.code} for {UPSTREAM_URL}: the schema moved or "
                "was removed. Point `UPSTREAM_URL` at its new location."
            )
        print(f"Could not fetch upstream schema ({exc}); skipping drift check.")
        return EXIT_IN_SYNC
    # URLError and timeouts are OSErrors; a response cut short (IncompleteRead)
    # or malformed is an HTTPException, which is not. All are transient.
    except (OSError, http.client.HTTPException) as exc:
        print(f"Could not fetch upstream schema ({exc!r}); skipping drift check.")
        return EXIT_IN_SYNC
    try:
        upstream = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _broken(f"{UPSTREAM_URL} did not return JSON ({exc}).")
    if not isinstance(upstream, dict):
        return _broken(f"{UPSTREAM_URL} returned JSON that is not a schema object.")

    lines = diff(vendored, upstream)
    if not lines:
        print("Vendored Ossie schema is in sync with upstream `apache/ossie`.")
        return EXIT_IN_SYNC

    print("## Ossie schema drift detected\n")
    print(f"The vendored `osi-schema.json` differs from upstream ({UPSTREAM_URL}):\n")
    print("\n".join(lines))
    print(
        "\nUpdate the vendored copy and propagate any type/field changes through the converter "
        "and `test_osi_schema_freshness.py`."
    )
    return EXIT_DRIFT


def main() -> int:
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        return EXIT_IN_SYNC
    try:
        return _check()
    except Exception as exc:  # noqa: BLE001 - uncaught, Python exits 1, which reads as drift
        return _broken(f"The check failed unexpectedly: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
