# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The Additional Use Grant of LICENSE and of every copy of it.

The grant gives production use outside a Commercial Offering, which the grant
defines, rather than taking away a right the Business Source License gives
everyone. LICENSES/BUSL-1.1.txt and the driver packages carry the same text.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_COPIES = [
    "LICENSE",
    "LICENSES/BUSL-1.1.txt",
    *sorted(str(path.relative_to(_REPO)) for path in _REPO.glob("drivers/*/LICENSE")),
]


def _grant_lines(text: str) -> list[str]:
    """The Additional Use Grant parameter's lines, up to the Change Date."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Additional Use Grant:"))
    end = next(i for i, line in enumerate(lines) if line.startswith("Change Date:"))
    return [line.strip() for line in lines[start:end]]


@pytest.mark.parametrize("name", _COPIES)
def test_the_grant_gives_production_use_outside_a_commercial_offering(name: str) -> None:
    grant = _grant_lines((_REPO / name).read_text(encoding="utf-8"))
    assert grant[0] == "Additional Use Grant: You may make production use of the Licensed Work,"
    assert 'A "Commercial Offering" is a product or service' in grant
    start = next(i for i, line in enumerate(grant) if line.startswith("(b)"))
    end = next(i for i, line in enumerate(grant) if line.startswith("(c)"))
    assert grant[start:end] == [
        "(b) delivering what You create with the Licensed",
        "Work, such as ontologies, semantic models,",
        "queries, reports or data, when the Licensed",
        "Work is not part of the delivery, the",
        "recipients do not use it themselves, for",
        "example by submitting requests or input for",
        "it to process, and the delivery is not made",
        "as part of an ongoing service, such as a",
        "subscription, data feed or API, that runs",
        "the Licensed Work to produce it;",
    ]
