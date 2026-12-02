"""How much of CI a pull request runs, decided from the paths it changes.

``scripts/ci_change_tier.py`` lets a Markdown-only pull request skip the test
matrix, so a wrong answer here skips tests a change needed. Anything the
script does not recognise must come out ``full``.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci_change_tier.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_change_tier", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tier_script = _load()


@pytest.mark.parametrize(
    ("paths", "tier", "docs"),
    [
        (["README.md"], "prose", False),
        (["README.md", "CHANGELOG.md", "AGENTS.md"], "prose", False),
        (["docs/index.md"], "docs", True),
        (["docs/index.md", "README.md"], "docs", True),
        (["mkdocs.yml"], "docs", True),
        (["docs/assets/ui-ontology-graph-dark.png"], "docs", True),
        (["src/orionbelt/compiler/star.py"], "full", False),
        (["docs/guide/adbc.md", "src/orionbelt/flight/server.py"], "full", True),
        (["README.md", "pyproject.toml"], "full", False),
        # Markdown below the root is not prose: tests read the integrations/
        # examples, and a package README ships with its wheel.
        (["integrations/langchain/README.md"], "full", False),
        (["packages/osi-orionbelt/README.md"], "full", False),
        # A workflow change runs every job, so the change is checked by them.
        ([".github/workflows/ci.yml"], "full", False),
        # No paths means the diff could not be read, not that nothing changed.
        ([], "full", False),
    ],
)
def test_classify(paths: list[str], tier: str, docs: bool) -> None:
    assert tier_script.classify(paths) == (tier, docs)


def test_prints_github_output_lines() -> None:
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        input="README.md\n\ndocs/index.md\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == ["tier=docs", "docs=true"]
