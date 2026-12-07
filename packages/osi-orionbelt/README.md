# osi-orionbelt

Bidirectional converter between **OBML** (OrionBelt Markup Language) semantic
models and **OSI** ([Open Semantic Interchange](https://open-semantic-interchange.org/)),
the open standard for portable semantic models (metrics, dimensions,
relationships).

This package is licensed under **Apache-2.0** and may be used freely. It is the
OrionBelt converter in the OSI converter ecosystem. The canonical source is
developed in the
[orionbelt-semantic-layer](https://github.com/ralforion/orionbelt-semantic-layer)
repository (under `packages/osi-orionbelt`) and published to PyPI from there;
file issues and contributions upstream.

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip

## Install

```bash
pip install osi-orionbelt
```

Optional deep OBML semantic validation (cycles, duplicate names, invalid refs)
via the full OrionBelt engine:

```bash
pip install "osi-orionbelt[obml-validation]"
```

Without that extra, OBML validation runs JSON-schema checks only and emits a
warning for the deeper semantic pass.

## CLI

A single `osi-orionbelt` command with two subcommands (mirroring `osi-dbt`):

| Subcommand | Direction | In | Out |
|---------|-----------|----|----|
| `obml-to-osi` | OBML -> OSI core-spec | OBML YAML | OSI YAML |
| `osi-to-obml` | OSI core-spec -> OBML | OSI YAML | OBML YAML |

```bash
osi-orionbelt obml-to-osi -i model.obml.yaml -o model.osi.yaml
osi-orionbelt osi-to-obml -i model.osi.yaml -o model.obml.yaml
```

`-i/--input` and `-o/--output` are required. Each subcommand prints conversion
warnings and a validation summary to stderr, and exits non-zero when the
produced document fails schema validation (unless `--no-validate`). Run
`osi-orionbelt --help` or `osi-orionbelt obml-to-osi --help` for the full
option list.

## Python API

```python
import yaml
from osi_orionbelt import OBMLtoOSI, OSItoOBML, validate_osi

obml = yaml.safe_load(open("model.obml.yaml"))
osi = OBMLtoOSI(obml, "sales", "Sales model").convert()
result = validate_osi(osi)
assert result.schema_validation_performed and result.valid

obml_again = OSItoOBML(osi).convert()
```

`validate_osi` checks the document against the Apache Ossie JSON Schema, then
checks unique names and relationship references. If `jsonschema` or the schema
file is unavailable, the schema check is skipped with a warning, the summary
reports `JSON Schema: skipped`, and `schema_validation_performed` is `False`.
The other checks still run, but they do not check required fields or types, so
`valid` then means only that those checks found nothing. Require both, as above,
when the document must be structurally valid.

## Vendor extensions

OSI `custom_extensions` carry vendor-tagged payloads. This converter:

- emits OrionBelt/OBML-proprietary data under the **`ORIONBELT`** vendor on OBML
  to OSI (OBML-only filters, settings, owner, refresh, type info, etc.);
- stashes OSI-native fields that OBML can't represent (unique keys, field
  labels, leftover `ai_context`) under the **`OSI`** vendor when going OSI to
  OBML, restoring them to first-class OSI fields on the way back;
- **preserves third-party vendor extensions verbatim** (e.g. `SNOWFLAKE`,
  `DBT`, `SALESFORCE`, `GOODDATA`) at the model, dataset, field, and
  measure/metric levels, so a full OSI to OBML to OSI roundtrip keeps the
  original vendor and data. OSI has no separate dimension entity, so an OBML
  dimension's foreign extensions surface on its OSI field.

Legacy `COMMON` / `OBSL` tags from earlier converter versions are still accepted
on read.

## Limitations / unsupported constructs

Some OBML constructs have no native OSI equivalent and are carried in vendor
`custom_extensions` (`obml_*` payloads) so they round-trip without loss back to
OBML, but are not interpreted by other OSI consumers:

- **Many-to-many joins** - Ossie's relationship `cardinality` has no
  many-to-many value: the relationship is written without one, which other
  tools read as `ManyToOne`, with a warning, and the join type rides in the
  `ORIONBELT` extension.
- **Named secondary join paths** - OBML's multiple join paths between the same
  pair of objects are an OBML-specific topology feature.
- **OSI metrics with no OBML representation** - a metric whose only expression is
  in a non-SQL dialect (`MDX`, `TABLEAU`, `MAQL`), or whose SQL expression cannot
  be decomposed into OBML measures/metrics, is **not** dropped: the original OSI
  metric is preserved verbatim in a model-level `OSI`-vendor extension
  (`obml_unconverted_metrics`) and re-emitted on OBML to OSI, so the OSI to OBML
  to OSI roundtrip stays lossless. A `LOSSY:` warning is raised for each such
  metric because it is **not queryable through OBML**. SQL expressions in the
  `ANSI_SQL`, `OSSIE_SQL_2026`, `SNOWFLAKE`, and `DATABRICKS` dialects are all read on import.

Apache Ossie **0.3.0.dev0** is written, and 0.3.0.dev0, 0.2.0.dev0 and (via a
legacy normalization shim) 0.1.x documents are read. On import, a 0.3.0.dev0
`expression.sql` is the `OSSIE_SQL_2026` form, metrics declared on a dataset
become measures with qualified references, `AGG(dataset.metric)` reads the
measure that metric became, and `nonportable_extensions` are read like
`custom_extensions`. An expression's other dialects are read from
`nonportable_dialects` and, in documents written before that rename, from
`dialects`; the export writes `sql` and `nonportable_dialects`. A relationship's
`cardinality` places the OBML join: `OneToMany` joins from `to` back to `from`.
A field's or metric's `display_name` and `extended_metadata` are kept and
written back. A dataset metric that is a measure of its source alone,
`AGG(source.measure)`, becomes a measure with `aggregation: measure` naming
the source's measure column, which Databricks evaluates as `MEASURE()` over a
metric view; the export writes it back on its dataset, and the column is not a
field. One that uses a source measure inside a larger expression is preserved
verbatim with a `LOSSY:` warning. A
relationship from a dataset to itself has no OBML join; it is preserved
verbatim (with a `LOSSY:` warning) and written back on export.

See [`osi_obml_mapping_analysis.md`](./osi_obml_mapping_analysis.md) for the
full OBML <-> OSI core-spec mapping.

## Development

```bash
uv sync          # install
uv run pytest    # run the test suite (includes a TPC-DS baseline)
uv run ruff check && uv run mypy src/osi_orionbelt
```
