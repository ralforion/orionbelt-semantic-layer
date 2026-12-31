# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Which batches may be stopped halfway."""

from __future__ import annotations

import pytest

from ob_mssql.batches import only_reads


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "/* why */ -- don't\n ; WITH q AS (SELECT 1 a) SELECT a FROM q",
        "SELECT [Update], \"delete\", 'it''s; DROP TABLE t', [a]]INSERT] FROM t -- INSERT",
        "SELECT @update, #insert.a FROM #insert; SELECT 2",
        "SELECT CASE WHEN a = 1 THEN 2 END FROM t ORDER BY a OFFSET 0 ROWS FETCH NEXT 5 ROWS ONLY",
        "SELECT a FROM t ORDER BY a OFFSET @o ROWS fetch first (@n) row only",
        "SELECT a FROM t OPTION (RECOMPILE, USE HINT ('DISABLE_OPTIMIZER_ROWGOAL'))",
        "SELECT updated_at, last_insert FROM t",
    ],
)
def test_reads(sql):
    assert only_reads(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "sp_rename 'a', 'b'",
        "DECLARE @t TABLE (a INT); SELECT 1",
        "SELECT 1; insert t VALUES (1)",
        "SELECT 1 DELETE t",
        "SELECT * INTO u FROM t",
        "WITH q AS (SELECT 1 a) MERGE t USING q ON 1 = 1 WHEN MATCHED THEN DELETE;",
        "SELECT 1; EXEC p",
        "SELECT 1; USE tempdb",
        "SELECT 1 set language French",
        "SELECT 1; FETCH NEXT FROM c",
        "SELECT a FROM t ORDER BY a OFFSET 0 ROWS; FETCH NEXT FROM c",
        "SELECT a FROM t AS rows FETCH NEXT FROM c",
        "SELECT a FROM t AS row FETCH NEXT c",
        "SELECT a FROM t AS rows FETCH FIRST FROM c SELECT 1 ORDER BY 1 OFFSET 0 ROWS "
        "FETCH NEXT 5 ROWS ONLY",
        "SELECT 1; USE hint",
        "SELECT 1 -- x\r; INSERT t VALUES (1)",
        "SELECT 1; IF 1 = 1 THROW 50000, 'stop', 1",
        "SELECT '-- ', 1; TRUNCATE TABLE t",
        "SELECT 1 /* /* */ ' */; INSERT t VALUES ('x')",
    ],
)
def test_may_write(sql):
    assert not only_reads(sql)
