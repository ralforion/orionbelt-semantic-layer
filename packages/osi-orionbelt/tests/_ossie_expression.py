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
"""Read an expression the export wrote in the Ossie ``0.3.0.dev0`` shape.

The export writes the portable ``OSSIE_SQL_2026`` text as ``sql`` and every other
dialect under ``nonportable_dialects`` (apache/ossie#817).
"""

from __future__ import annotations

from typing import Any

OSSIE_SQL = "OSSIE_SQL_2026"


def dialect_entries(expression: dict[str, Any]) -> list[dict[str, Any]]:
    """The expression's entries, ``nonportable_dialects`` first, then ``sql``.

    That is the order the export used to list them in under ``dialects``: the
    ``ANSI_SQL`` form first, the ``OSSIE_SQL_2026`` one after it.
    """
    entries = list(expression.get("nonportable_dialects", []))
    if "sql" in expression:
        entries.append({"dialect": OSSIE_SQL, "expression": expression["sql"]})
    return entries
