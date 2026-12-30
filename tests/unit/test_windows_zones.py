# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The Windows name of each IANA time zone, which SQL Server knows a zone by."""

from __future__ import annotations

import zoneinfo

import pytest

from orionbelt.dialect.windows_zones import WINDOWS_ZONES

#: Zones CLDR has no Windows name for. ``Factory`` is no place; Windows has no
#: zone with Troll's two-hour summer time.
_UNKNOWN = {"Antarctica/Troll", "CST6CDT", "EST5EDT", "Factory", "MST7MDT", "PST8PDT"}


def test_every_zone_python_knows_has_a_windows_name() -> None:
    """A zone that is missing was added to the tz database since: run
    ``scripts/generate_windows_zones.py`` with the latest CLDR release."""
    names = {n for n in zoneinfo.available_timezones() if not n.startswith(("posix", "right"))}
    assert names - set(WINDOWS_ZONES) - _UNKNOWN - {"localtime"} == set()


@pytest.mark.parametrize(
    ("iana", "windows"),
    [
        ("UTC", "UTC"),
        ("Etc/UTC", "UTC"),
        ("Europe/Berlin", "W. Europe Standard Time"),
        ("Europe/Zagreb", "Central European Standard Time"),
        ("America/New_York", "Eastern Standard Time"),
        # One zone, whose old name alone is in CLDR's Windows table.
        ("Asia/Calcutta", "India Standard Time"),
        ("Asia/Kolkata", "India Standard Time"),
        ("Asia/Kathmandu", "Nepal Standard Time"),
    ],
)
def test_the_windows_name(iana: str, windows: str) -> None:
    assert WINDOWS_ZONES[iana] == windows
