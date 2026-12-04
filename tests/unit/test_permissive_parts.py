# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The parts of the repository licensed for reuse in other work.

The agent-framework integrations, the examples and the JSON Schemas are under
Apache-2.0, the OBSL vocabulary under CC-BY-4.0, so that they can go into other
people's products without the commercial license the Business Source License
asks for there. The server, the drivers and everything else stay BUSL-1.1.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_PARTS = {
    "integrations": "Apache-2.0",
    "examples": "Apache-2.0",
    "schema": "Apache-2.0",
    "ontology": "CC-BY-4.0",
}
# In two parts, so that `reuse lint` does not read it as this file's own tag.
_TAG = "SPDX-License-" + "Identifier: "


@pytest.mark.parametrize(("folder", "spdx"), sorted(_PARTS.items()))
def test_each_part_carries_its_license_text(folder: str, spdx: str) -> None:
    """A copy of the folder taken out of the repository keeps its terms."""
    text = (_REPO / folder / "LICENSE").read_bytes()
    assert text == (_REPO / "LICENSES" / f"{spdx}.txt").read_bytes()


@pytest.mark.parametrize("folder", ["integrations", "examples"])
def test_the_code_files_state_apache_2_0(folder: str) -> None:
    """Headers win over REUSE.toml, so a BUSL header left in one of these
    files would keep it under the Business Source License."""
    files = sorted(path for suffix in ("*.py", "*.ts") for path in (_REPO / folder).rglob(suffix))
    assert files
    for path in files:
        head = path.read_text(encoding="utf-8").splitlines()[:5]
        assert f"# {_TAG}Apache-2.0" in head or f"// {_TAG}Apache-2.0" in head, path


def test_reuse_toml_maps_the_parts_after_the_busl_catch_all() -> None:
    """The last matching table wins, so the parts' tables must follow the
    catch-all that labels data files BUSL-1.1."""
    text = (_REPO / "REUSE.toml").read_text(encoding="utf-8")
    catch_all = text.index('SPDX-License-Identifier = "BUSL-1.1"')
    apache = text.index('path = ["integrations/**", "examples/**", "schema/**"]')
    cc_by = text.index('path = "ontology/**"')
    assert catch_all < apache < cc_by


def test_the_wheel_declares_the_schemas_license() -> None:
    """The wheel force-includes schema/, so its expression names Apache-2.0
    and it ships the text."""
    project = tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["license"] == "BUSL-1.1 AND Apache-2.0"
    assert "LICENSES/Apache-2.0.txt" in project["license-files"]


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "Dockerfile.flight", "Dockerfile.ui"])
def test_the_images_carry_the_apache_text(dockerfile: str) -> None:
    """Every image copies schema/, and hatchling drops a license-files entry it
    cannot find without an error, so each Dockerfile copies the text."""
    text = (_REPO / dockerfile).read_text(encoding="utf-8")
    assert "COPY LICENSES/Apache-2.0.txt LICENSES/LicenseRef-RALFORION-Logo.txt LICENSES/" in text
    assert 'LABEL org.opencontainers.image.licenses="BUSL-1.1 AND Apache-2.0"' in text


def test_the_vocabulary_says_cc_by_4_0_itself() -> None:
    """obsl.ttl declared CC-BY-4.0 in its own metadata before REUSE said so."""
    text = (_REPO / "ontology" / "obsl.ttl").read_text(encoding="utf-8")
    assert "dcterms:license <https://creativecommons.org/licenses/by/4.0/>" in text
