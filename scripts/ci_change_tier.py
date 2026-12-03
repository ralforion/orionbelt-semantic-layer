#!/usr/bin/env python3

# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Decide how much of CI a pull request needs, from the paths it changes.

A full CI run costs about 80 runner minutes and 20 minutes of wall clock,
almost all of it in the test matrix and the coverage job. A pull request that
edits only Markdown needs none of that, and one that edits the documentation
site needs only the tests that read it. Three tiers:

``prose``
    Only Markdown files at the repository root (README, CHANGELOG, ...). No
    test reads them, so the test, coverage, lint and UI jobs are skipped.
``docs``
    The documentation site (``docs/``, ``mkdocs.yml``), with or without root
    Markdown. Some tests check what a docs page claims, so the ``docs`` job
    builds the site strictly and runs every test module that names a docs path.
``full``
    Anything else, including Markdown outside the root and ``docs/`` (tests
    read the ``integrations/`` examples). Every job runs.

What this script does not recognise is ``full``, and so is an empty path list:
a pull request always changes something, so no paths means the diff could not
be read.

Prints ``tier=<tier>`` and ``docs=<true|false>``, whether the documentation
site changed (a ``full`` run builds it too then), as ``$GITHUB_OUTPUT`` lines.

Usage:
    git diff --name-only HEAD^1 HEAD | python scripts/ci_change_tier.py
"""

from __future__ import annotations

import sys
from collections.abc import Iterable

PROSE = "prose"
DOCS = "docs"
FULL = "full"


def _is_docs_site(path: str) -> bool:
    return path == "mkdocs.yml" or path.startswith("docs/")


def _is_root_markdown(path: str) -> bool:
    return "/" not in path and path.endswith(".md")


def classify(paths: Iterable[str]) -> tuple[str, bool]:
    """Return the tier the changed paths need and whether the docs site changed."""
    seen = False
    docs_changed = False
    other_changed = False
    for path in paths:
        seen = True
        if _is_docs_site(path):
            docs_changed = True
        elif not _is_root_markdown(path):
            other_changed = True
    if other_changed or not seen:
        return FULL, docs_changed
    return (DOCS if docs_changed else PROSE), docs_changed


def main() -> int:
    paths = [line.strip() for line in sys.stdin if line.strip()]
    tier, docs_changed = classify(paths)
    print(f"tier={tier}")
    print(f"docs={'true' if docs_changed else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
