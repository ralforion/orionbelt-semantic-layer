# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""HTTP client for the ``obsl --server`` remote path.

Targets a deployed OrionBelt REST API.

``compile`` / ``execute`` run against the server's **curated** model via the
top-level ``/v1/query/sql``, ``/v1/query/execute`` and
``/v1/query/semantic-ql[/compile]`` shortcuts — the deployed model is
auto-resolved and **no model is uploaded**, so governed single-model
deployments (where ad-hoc model upload is disabled) are respected. ``validate``
and ``convert`` post the model / file you pass to their dedicated stateless
endpoints.
"""

from __future__ import annotations

import os
import ssl
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import httpx

from orionbelt import __version__
from orionbelt.cli._local import CliError, RuleOutcome
from orionbelt.models.query import QueryObject

# Generous default: a remote ``execute`` may hit a cold warehouse connection.
_TIMEOUT = httpx.Timeout(120.0, connect=10.0)


@dataclass(frozen=True)
class ClientTLS:
    """Certificate material for the ``--server`` connection.

    Only the ``--server`` path uses this. Local mode opens no HTTP connection at
    all, and a local ``execute`` reaches the warehouse through its vendor
    driver, whose TLS is that driver's business.

    Holds the *built* context rather than the paths: httpx 0.28 deprecates
    ``cert=`` in favour of ``verify=<ssl_context>``, and building once means the
    material validated at flag-resolution time is the same object that goes on
    the wire.
    """

    context: ssl.SSLContext | None = None

    @property
    def verify(self) -> Any:
        """The value for httpx's ``verify``.

        ``True`` keeps the default trust store and full verification. A context
        carries whatever was configured; it is never ``False``, because there is
        deliberately no flag for that - a CLI that can be told to trust anything
        gets told to trust anything.
        """
        return self.context if self.context is not None else True


def resolve_tls(client_cert: str | None, client_key: str | None, ca_cert: str | None) -> ClientTLS:
    """Validate the three settings and build a :class:`ClientTLS`.

    Every failure here is a configuration failure and says which setting is
    wrong, for the same reason the listener loaders do: a path that is missing,
    unreadable, or present but not what it claims otherwise surfaces as an SSL
    error from inside the HTTP client, naming none of them.
    """
    if client_key and not client_cert:
        raise CliError(
            "--client-key was given without --client-cert. A private key alone "
            "cannot identify a client; supply the certificate too."
        )

    # Expand here and use the expanded form everywhere below. Checking
    # ``~/ca.pem`` and then handing the literal string to OpenSSL would pass
    # this validation and fail in the handshake, which is the opposite of what
    # validating early is for.
    expanded: dict[str, str | None] = {"cert": None, "key": None, "ca": None}
    for slot, label, value in (
        ("cert", "--client-cert", client_cert),
        ("key", "--client-key", client_key),
        ("ca", "--ca-cert", ca_cert),
    ):
        if value is None:
            continue
        path = Path(value).expanduser()
        if not path.is_file():
            raise CliError(f"{label}: no such file: {path}")
        if not os.access(path, os.R_OK):
            raise CliError(f"{label}: not readable: {path}")
        expanded[slot] = str(path)

    if expanded["cert"] is None and expanded["ca"] is None:
        return ClientTLS()

    # Two paths, and the split is the point.
    #
    # With no --ca-cert we must land on *httpx's* default trust, not ssl's:
    # httpx falls back to the certifi bundle (honouring SSL_CERT_FILE /
    # SSL_CERT_DIR first), while ssl's default is OpenSSL's own store, which on
    # some platforms is close to empty. Building our own there would have meant
    # that adding --client-cert silently changed which authorities the *server*
    # is checked against.
    #
    # With --ca-cert we are replacing that store deliberately, so there is no
    # default to preserve and we build the context directly. httpx deprecates
    # ``verify=<str>`` and points at exactly this construction.
    try:
        if expanded["ca"]:
            context = ssl.create_default_context(cafile=expanded["ca"])
        else:
            context = httpx.create_ssl_context(verify=True)
    except (ssl.SSLError, OSError) as exc:
        raise CliError(
            f"--ca-cert: not a usable PEM CA bundle ({path_reason(exc)}): {expanded['ca']}"
        ) from None
    if expanded["cert"]:
        try:
            context.load_cert_chain(expanded["cert"], expanded["key"])
        except (ssl.SSLError, OSError) as exc:
            flag = "--client-cert/--client-key" if expanded["key"] else "--client-cert"
            raise CliError(f"{flag}: could not load the certificate ({path_reason(exc)})") from None
    return ClientTLS(context=context)


def path_reason(exc: BaseException) -> str:
    """The useful half of an ssl/OS error, without the file path repeated."""
    reason = getattr(exc, "reason", None) or getattr(exc, "strerror", None)
    return str(reason or exc).strip() or exc.__class__.__name__


def _query_params(dialect: str | None, timezone: str | None) -> dict[str, Any] | None:
    """A query request's ``?dialect=`` and ``?timezone=``, where given."""
    params = {"dialect": dialect, "timezone": timezone}
    return {key: value for key, value in params.items() if value} or None


class RemoteClient:
    """Thin wrapper over the OrionBelt REST API for the CLI's remote path."""

    def __init__(
        self, server: str, api_key: str | None = None, tls: ClientTLS | None = None
    ) -> None:
        self.base = server.rstrip("/")
        self._tls = tls if tls is not None else ClientTLS()
        # Identify as obsl rather than the default "python-httpx/..." — some
        # WAFs (e.g. Cloud Armor in front of the demo deployment) deny the
        # generic httpx agent.
        self._headers: dict[str, str] = {"User-Agent": f"obsl/{__version__}"}
        if api_key:
            # The API accepts the key via X-API-Key (default) or Bearer; send
            # both so a server configured with a custom header name still works
            # through the Authorization fallback.
            self._headers["X-API-Key"] = api_key
            self._headers["Authorization"] = f"Bearer {api_key}"

    # -- low-level ----------------------------------------------------------

    def _post(self, path: str, json: dict[str, Any], params: dict[str, Any] | None = None) -> Any:
        return self._request("POST", path, json=json, params=params)

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params)

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        text: bool = False,
    ) -> Any:
        url = f"{self.base}/v1{path}"
        try:
            # A Client rather than ``httpx.request``: the module-level helper
            # cannot take a prepared SSL context, and the client certificate
            # lives on that context.
            with httpx.Client(
                headers=self._headers,
                timeout=_TIMEOUT,
                verify=self._tls.verify,
            ) as client:
                resp = client.request(method, url, json=json, params=params)
        except httpx.RequestError as exc:
            raise CliError(f"Could not reach server {self.base}: {exc}") from None
        if resp.status_code >= 400:
            raise CliError(f"Server returned {resp.status_code}: {_detail(resp)}")
        return resp.text if text else resp.json()

    # -- operations ---------------------------------------------------------

    def validate(
        self,
        model_yaml: str,
        *,
        online: bool = False,
        dialect: str | None = None,
        sample: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"online": "true"} if online else {}
        if online and dialect:
            params["dialect"] = dialect
        if sample is not None:
            params["sample"] = sample
        return cast(
            "dict[str, Any]",
            self._post("/validate", {"model_yaml": model_yaml}, params=params or None),
        )

    def _query_body(self, query: QueryObject) -> dict[str, Any]:
        return query.model_dump(by_alias=True, mode="json", exclude_none=True)

    def compile(
        self, query: QueryObject, dialect: str | None, timezone: str | None = None
    ) -> dict[str, Any]:
        """Compile a query against the server's curated model (no upload).

        Uses the top-level ``/query/sql`` shortcut, which auto-resolves the
        single deployed model — so this respects governed, single-model
        deployments where ad-hoc model upload is disabled.
        """
        params = _query_params(dialect, timezone)
        return cast(
            "dict[str, Any]", self._post("/query/sql", self._query_body(query), params=params)
        )

    def execute(
        self, query: QueryObject, dialect: str | None, timezone: str | None = None
    ) -> dict[str, Any]:
        """Execute a query against the server's curated model (no upload)."""
        params = _query_params(dialect, timezone)
        return cast(
            "dict[str, Any]", self._post("/query/execute", self._query_body(query), params=params)
        )

    def search_values(
        self, dimension: str, search: str | None, dialect: str | None, limit: int
    ) -> dict[str, Any]:
        """List or search a dimension's values on the server's curated model."""
        body: dict[str, Any] = {"dimension": dimension, "limit": limit}
        if search:
            body["search"] = search
        if dialect:
            body["dialect"] = dialect
        return cast("dict[str, Any]", self._post("/values", body))

    def _obsql_body(self, sql: str, dialect: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {"sql": sql}
        if dialect:
            body["dialect"] = dialect
        return body

    def compile_obsql(
        self, sql: str, dialect: str | None, timezone: str | None = None
    ) -> dict[str, Any]:
        """Compile an OBSQL string against the server's curated model."""
        return cast(
            "dict[str, Any]",
            self._post(
                "/query/semantic-ql/compile",
                self._obsql_body(sql, dialect),
                params=_query_params(None, timezone),
            ),
        )

    def execute_obsql(
        self, sql: str, dialect: str | None, timezone: str | None = None
    ) -> dict[str, Any]:
        """Execute an OBSQL string against the server's curated model."""
        return cast(
            "dict[str, Any]",
            self._post(
                "/query/semantic-ql",
                self._obsql_body(sql, dialect),
                params=_query_params(None, timezone),
            ),
        )

    def convert_osi_to_obml(self, input_yaml: str) -> dict[str, Any]:
        return cast(
            "dict[str, Any]", self._post("/convert/osi-to-obml", {"input_yaml": input_yaml})
        )

    def convert_obml_to_osi(
        self,
        input_yaml: str,
        *,
        model_name: str = "semantic_model",
        model_description: str = "",
        ai_instructions: str = "",
    ) -> dict[str, Any]:
        return cast(
            "dict[str, Any]",
            self._post(
                "/convert/obml-to-osi",
                {
                    "input_yaml": input_yaml,
                    "model_name": model_name,
                    "model_description": model_description,
                    "ai_instructions": ai_instructions,
                },
            ),
        )

    def datasources(self) -> list[dict[str, Any]]:
        data = self._get("/datasources")
        return list(data.get("datasources", []))

    def dialects(self) -> list[str]:
        data = self._get("/dialects")
        return [d["name"] for d in data.get("dialects", [])]

    def diagram(self, *, show_columns: bool, theme: str) -> str:
        """The curated model's Mermaid ER diagram."""
        params = {"show_columns": str(show_columns).lower(), "theme": theme}
        return str(self._get("/diagram/er", params=params)["mermaid"])

    def graph(self) -> str:
        """The curated model's OBSL-Core RDF graph as Turtle."""
        return str(self._request("GET", "/graph", text=True))

    def sparql(self, query: str) -> dict[str, Any]:
        """Run a read-only SPARQL query against the server's curated model graph."""
        return cast("dict[str, Any]", self._post("/sparql", {"query": query}))

    def lineage(
        self,
        kind: str,
        name: str | None,
        fmt: str,
        *,
        query: QueryObject | None = None,
        dialect: str | None = None,
    ) -> Any:
        """Lineage from the curated model: JSON as a dict, Mermaid or Turtle as text.

        *kind* is ``dimension``, ``measure``, ``metric``, ``rule`` or ``query``.
        """
        text = fmt != "json"
        if kind == "query":
            assert query is not None
            params: dict[str, Any] = {"format": fmt}
            if dialect:
                params["dialect"] = dialect
            return self._request(
                "POST", "/query/lineage", json=self._query_body(query), params=params, text=text
            )
        path = f"/{kind}s/{quote(str(name), safe='')}/lineage"
        return self._request("GET", path, params={"format": fmt}, text=text)

    # -- business rules -----------------------------------------------------
    #
    # The rules endpoints answer in several shapes; each method maps its answer
    # onto ``RuleOutcome`` so the commands render local and remote results the
    # same way.

    def list_rules(self, dialect: str | None) -> tuple[str, list[RuleOutcome]]:
        """Every rule of the curated model, and whether its query compiles."""
        data = self._get("/rules", params={"dialect": dialect} if dialect else None)
        outcomes = [
            RuleOutcome(
                name=r["name"],
                type=r.get("type", ""),
                level=r.get("level", ""),
                findings=r.get("findings", ""),
                severity=r.get("severity"),
                status="compiled" if r.get("executable") else "failed",
                error=r.get("error"),
            )
            for r in data.get("rules", [])
        ]
        return str(data.get("dialect", "")), outcomes

    def compile_rules(
        self, dialect: str | None, names: list[str] | None = None
    ) -> tuple[str, list[RuleOutcome]]:
        """Compile the named rules, or every rule when none are named."""
        body = {"dialect": dialect} if dialect else {}
        if not names:
            data = self._post("/rules/compile", body)
            outcomes = [_outcome(r) for r in data.get("results", [])]
            return str(data.get("dialect", dialect or "")), outcomes
        results = [
            self._per_rule(name, "compile", body, lambda d: {**d, "status": "compiled"})
            for name in names
        ]
        return dialect or _first_dialect(results), [o for o, _ in results]

    def evaluate_rules(
        self,
        dialect: str | None,
        *,
        names: list[str] | None = None,
        types: list[str] | None = None,
        severities: list[str] | None = None,
        limit: int = 20,
    ) -> tuple[str, list[RuleOutcome]]:
        """Run the named rules, or every rule matching the filters when none are named."""
        if not names:
            body: dict[str, Any] = {"limit": limit, "include_rows": True, "include_sql": True}
            for key, value in (("dialect", dialect), ("types", types), ("severities", severities)):
                if value:
                    body[key] = value
            data = self._post("/rules/evaluate", body)
            report = [_outcome(r) for r in data.get("results", [])]
            return str(data.get("dialect", dialect or "")), report

        # Select before running, as local mode does: resolve each named rule's
        # type and severity from the rule list, refuse unknown names, and run
        # only the rules that match. A selected rule that then fails keeps its
        # row, so a failure can never be filtered away into a passing exit.
        _, listed = self.list_rules(dialect)
        known = {o.name: o for o in listed}
        unknown = [n for n in names if n not in known]
        if unknown:
            raise CliError(
                f"Unknown rule(s): {', '.join(unknown)}. "
                f"Rules in the model: {', '.join(known) or 'none'}"
            )
        selected = [
            known[n]
            for n in names
            if (not types or known[n].type in types)
            and (not severities or known[n].severity in severities)
        ]
        per_rule_body: dict[str, Any] = {"limit": limit}
        if dialect:
            per_rule_body["dialect"] = dialect
        outcomes = []
        dialects: list[tuple[RuleOutcome, str | None]] = []
        for rule in selected:
            outcome, used = self._per_rule(rule.name, "evaluate", per_rule_body, _evaluated)
            if outcome.status == "failed":
                outcome = replace(
                    outcome,
                    type=rule.type,
                    level=rule.level,
                    findings=rule.findings,
                    severity=rule.severity,
                )
            outcomes.append(outcome)
            dialects.append((outcome, used))
        return dialect or _first_dialect(dialects), outcomes

    def _per_rule(
        self, name: str, action: str, body: dict[str, Any], shape: Any
    ) -> tuple[RuleOutcome, str | None]:
        """Call ``/rules/{name}/{action}``; a refusal is that rule's failed row."""
        try:
            data = self._post(f"/rules/{quote(name, safe='')}/{action}", body)
        except CliError as exc:
            failed = RuleOutcome(
                name=name,
                type="",
                level="",
                findings="",
                severity=None,
                status="failed",
                error=str(exc),
            )
            return failed, None
        return _outcome(shape(data)), data.get("dialect")


def _outcome(item: dict[str, Any]) -> RuleOutcome:
    """A ``RuleOutcome`` from any rules endpoint's per-rule item."""
    return RuleOutcome(
        name=item["name"],
        type=item.get("type", ""),
        level=item.get("level", ""),
        findings=item.get("findings", ""),
        severity=item.get("severity"),
        status=item.get("status", "compiled"),
        sql=item.get("sql"),
        error=item.get("error"),
        finding_count=item.get("finding_count"),
        columns=[c if isinstance(c, str) else c.get("name", "") for c in item.get("columns", [])],
        rows=item.get("rows") or [],
    )


def _evaluated(data: dict[str, Any]) -> dict[str, Any]:
    """Shape a ``/rules/{name}/evaluate`` answer like a report item."""
    return {**data, "status": "executed", "finding_count": data.get("row_count")}


def _first_dialect(results: list[tuple[RuleOutcome, str | None]]) -> str:
    return next((d for _, d in results if d), "")


def _detail(resp: httpx.Response) -> str:
    """Best-effort extraction of an error message from a JSON error body."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:500]
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])
    return str(body)[:500]
