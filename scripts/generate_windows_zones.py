# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Write ``src/orionbelt/dialect/windows_zones.py``: the Windows name of each IANA
time zone, which SQL Server knows a zone by.

From two files of Unicode CLDR: ``windowsZones.xml`` has the Windows zone of one
name of each zone, ``timezone.xml`` the zone's other names (``Asia/Kolkata`` is
``Asia/Calcutta`` there). Run it for a new CLDR release::

    uv run python scripts/generate_windows_zones.py release-49-1

``tests/unit/test_windows_zones.py`` checks the table against the time zones
Python knows.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections import defaultdict
from pathlib import Path

SOURCE = "https://raw.githubusercontent.com/unicode-org/cldr/{release}/common/{path}"
TARGET = Path(__file__).resolve().parents[1] / "src/orionbelt/dialect/windows_zones.py"

HEADER = '''\
# SPDX-FileCopyrightText: Unicode, Inc.
#
# SPDX-License-Identifier: Unicode-3.0

"""The Windows name of each IANA time zone. Generated from Unicode CLDR {release} by
``scripts/generate_windows_zones.py``; do not edit.

A Windows zone may stand for several IANA zones, whose clocks agree today and may
not have in the past.
"""

from __future__ import annotations

_IANA_BY_WINDOWS: dict[str, str] = {{
{zones}
}}

#: ``Europe/Zagreb`` -> ``Central European Standard Time``.
WINDOWS_ZONES: dict[str, str] = {{
    iana: windows for windows, names in _IANA_BY_WINDOWS.items() for iana in names.split()
}}
'''


def _read(release: str, path: str) -> ElementTree.Element:
    with urllib.request.urlopen(SOURCE.format(release=release, path=path), timeout=30) as reply:
        return ElementTree.fromstring(reply.read())


def windows_zones(release: str) -> dict[str, str]:
    """The Windows zone of every IANA name CLDR has one for."""
    zones: dict[str, str] = {}
    for zone in _read(release, "supplemental/windowsZones.xml").iter("mapZone"):
        for name in zone.attrib["type"].split():
            if zones.setdefault(name, zone.attrib["other"]) != zone.attrib["other"]:
                raise SystemExit(f"{name} has two Windows zones")
    for zone in _read(release, "bcp47/timezone.xml").iter("type"):
        names = zone.attrib.get("alias", "").split()
        windows = {zones[name] for name in names if name in zones}
        if len(windows) > 1:
            raise SystemExit(f"{names} have several Windows zones: {windows}")
        if windows:
            zones.update(dict.fromkeys(names, windows.pop()))
    return zones


def main(release: str) -> None:
    grouped = defaultdict(list)
    for name, windows in windows_zones(release).items():
        grouped[windows].append(name)
    entries = []
    for windows, names in sorted(grouped.items()):
        lines = textwrap.wrap(" ".join(sorted(names)), 88, break_on_hyphens=False)
        text = "\n".join(f'        "{line} "' for line in lines[:-1])
        text += ("\n" if text else "") + f'        "{lines[-1]}"'
        entries.append(f'    "{windows}": (\n{text}\n    ),')
    TARGET.write_text(
        HEADER.format(release=release.removeprefix("release-"), zones="\n".join(entries))
    )
    subprocess.run(["ruff", "format", str(TARGET)], check=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
