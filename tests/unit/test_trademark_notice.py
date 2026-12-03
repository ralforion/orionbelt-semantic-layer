# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""OrionBelt's ® goes with the notice that says where the mark is registered.

The word mark is registered in the European Union only, and a bare ® claims
registration wherever it is read. So the notice names the register and the
owners, it is the only place that shows the ®, and nothing the server shows
carries one.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SRC = _REPO / "src" / "orionbelt"

_NOTICE = re.compile(
    r"OrionBelt(?:®|&reg;) is a trademark registered in the European Union "
    r"\(EUTM 019338987\), owned by Ralf Becher and RALFORION d\.o\.o\."
)
_MARK = re.compile(r"®|&reg;|&#174;|&#xae;|\\u00ae|\\xae", re.IGNORECASE)


def _bare_marks(text: str) -> list[str]:
    """The ® signs in ``text``, written in any form, that are not a notice's."""
    return _MARK.findall(_NOTICE.sub("", text))


@pytest.mark.parametrize("name", ["README.md", "docs/index.md", "mkdocs.yml"])
def test_the_notice_says_where_the_mark_is_registered(name: str) -> None:
    text = (_REPO / name).read_text(encoding="utf-8")
    assert len(_NOTICE.findall(text)) == 1
    assert not _bare_marks(text), f"every ® in {name} needs that notice"


def test_the_server_shows_no_unqualified_registration_mark() -> None:
    """No string in the package, nor the token page, holds a ® (comments may)."""
    offenders = [
        f"{path.relative_to(_SRC)}:{node.lineno}"
        for path in sorted(_SRC.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _bare_marks(node.value)
    ]
    offenders += [
        str(path.relative_to(_SRC))
        for path in sorted((_SRC / "api" / "token_page").iterdir())
        if path.suffix in {".html", ".js", ".css"} and _bare_marks(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, f"® in the server: {offenders}"
