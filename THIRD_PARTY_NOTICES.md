# Third-party notices

OrionBelt Semantic Layer is distributed under the [Business Source License 1.1](LICENSE)
(SPDX: `BUSL-1.1`); each version converts to the Apache License 2.0 four years
after its first public release.

This document covers third-party works that OrionBelt **redistributes**, with
their sources, licences, and where their licence text lives. Attribution
obligations attach to redistribution, so the two cases are listed separately:
what ships inside the wheel, and what ships inside the container images.

## Bundled in the Python wheel

Two third-party files are copied into the package and published on PyPI as
part of `orionbelt-semantic-layer`, each with its licence text next to it.

| Shipped as | Upstream | Version | Licence | Text |
|---|---|---|---|---|
| `orionbelt/ui/static/vis-network.min.js` | [vis-network](https://visjs.github.io/vis-network/) | 9.1.2 | Apache-2.0 OR MIT (redistributed under MIT) | `orionbelt/ui/static/vis-network.LICENSE.txt` |
| `orionbelt/ui/static/ace-sparql.min.js` | [Ace](https://ace.c9.io/) ([ace-builds](https://github.com/ajaxorg/ace-builds)) | 1.44.0 | BSD-3-Clause | `orionbelt/ui/static/ace.LICENSE.txt` |

vis-network is dual licensed and may be distributed under either licence;
OrionBelt redistributes it under the MIT License. The minified file carries a
header naming both licences but **not** their text, which MIT requires to
accompany redistribution, hence the adjacent `.LICENSE.txt`.

`ace-sparql.min.js` joins Ace's editor, its SPARQL mode and two of its themes
into one file, with a local fix to the SPARQL mode's keyword matching. The
minified file carries no notice of its own; `ace.LICENSE.txt` holds Ace's
copyright notice and licence and describes the fix.

In the Gradio UI, vis-network draws the Ontology Graph tab and Ace is
the SPARQL tab's editor. Nothing else in the wheel is
third-party: the JSON Schemas under `orionbelt/schema/` are OrionBelt's own
work.

Two parts of OrionBelt's own in the wheel are not under the Business Source
License:

- The JSON Schemas under `orionbelt/schema/` are under the Apache License 2.0,
  so that other tools can validate OBML and queries with them;
  `LICENSES/Apache-2.0.txt` is among the package's licence files. The images
  carry them too, and the UI image also carries the examples, which are
  Apache-2.0 as well.
- `orionbelt/ui/favicon.png`, the OrionBelt logo. Like every RALFORION and
  OrionBelt logo it is not licensed; `LICENSES/LicenseRef-RALFORION-Logo.txt`,
  shipped with this file among the package's licence files, says what you may
  do with it.

## Python runtime dependencies

Installed by every distribution path, and present in all three container
images. Licences are read from each distribution's metadata.

| Package | Licence |
|---|---|
| fastapi | MIT |
| httpx | BSD-3-Clause |
| jsonschema | MIT |
| networkx | BSD-3-Clause |
| opentelemetry-api | Apache-2.0 |
| prometheus-client | Apache-2.0 AND BSD-2-Clause |
| pydantic | MIT |
| pydantic-settings | MIT |
| pytz | MIT |
| pyyaml | MIT |
| rdflib | BSD-3-Clause |
| ruamel.yaml | MIT |
| sqlglot | MIT |
| structlog | MIT OR Apache-2.0 |
| typer | MIT |
| tzdata | Apache-2.0 |
| uvicorn | BSD-3-Clause |

All permissive (MIT, BSD-3-Clause, Apache-2.0). None is copyleft, so none
imposes a licensing obligation on OrionBelt's own source.

Installing from PyPI does not redistribute these: pip fetches them itself.
They are listed because the container images below *do* contain them.

## Bundled in the container images

Publishing an image redistributes everything installed inside it, so the images
carry more than the wheel does. Each is built from a different optional-
dependency group, so they differ from one another too; the tables list what
each group adds **on top of** the runtime dependencies above.

Most packages ship their own licence text in `dist-info/licenses/` inside the
image. A few declare a licence in metadata and ship no file at all; for those
the upstream project is the authoritative source. Measured per image when this
was written; the images differ, so a single figure would be wrong for two of
them:

| Image | Carry licence text | Ship none |
|---|---|---|
| `…-api` | 50 of 50 | none |
| `…-flight` | 109 of 112 | `et_xmlfile`, `openpyxl`, `thrift` |
| `…-ui` | 71 of 73 | `ffmpy`, `gradio_client` |

Those counts move with every dependency bump. The command under *Transitive
dependencies* below reads the current state out of an image, which is
authoritative where this table is a snapshot.

### `ralforion/orionbelt-semantic-layer-api`

Built from `Dockerfile` with `OB_EXTRA` defaulting to `flight-duckdb-only`.

| Package | Licence |
|---|---|
| pyarrow | Apache-2.0 |
| ob-flight-extension, ob-driver-core, ob-duckdb, osi-orionbelt | OrionBelt's own, see below |

### `ralforion/orionbelt-semantic-layer-flight`

Built from `Dockerfile.flight` with the `flight` extra, which adds every vendor
driver, and the `hardcharger` extra, the driver for DuckDB sources whose queries
run on Hardcharger workers.

| Package | Licence |
|---|---|
| pyarrow | Apache-2.0 |
| adbc-driver-hardcharger | Apache-2.0 |
| ob-flight-extension, ob-driver-core, osi-orionbelt, and the ten `ob-<vendor>` drivers | OrionBelt's own, see below |

The vendor drivers each depend on that vendor's own client SDK
(`snowflake-connector-python`, `databricks-sql-connector`,
`google-cloud-bigquery`, `clickhouse-connect`, `pymysql`,
`adbc-driver-manager`, `duckdb`, `adbc-driver-postgresql`, `oracledb`, `python-tds`), so
this image carries the largest third-party tree of the three. `oracledb`
(python-oracledb) is dual-licensed UPL-1.0 or Apache-2.0. `ob-mssql` also brings `pyopenssl`
(Apache-2.0) and `certifi` (MPL-2.0, the Mozilla list of certificate authorities,
unmodified).

It also carries two native libraries that are not Python packages:

| Library | Used by | Licence |
|---|---|---|
| [ADBC Driver Foundry MySQL driver](https://github.com/adbc-drivers/mysql) | `ob-mysql` | Apache-2.0 |
| Columnar ADBC Driver for Microsoft SQL Server, Copyright (c) 2025 [Columnar Technologies Inc.](https://columnar.tech/) | `ob-mssql` | Permissive Binary License 1.0 |

The SQL Server driver is not open source. It is a binary its licence lets anyone
use and redistribute unmodified, and forbids to reverse engineer or decompile.
Nothing in OrionBelt's own licence changes those terms.

[`scripts/install_adbc_driver.py`](scripts/install_adbc_driver.py) installs both,
pinned and checksummed, into `/opt/adbc/lib/`, each with its licence and notice
beside it (`LICENSE.adbc-driver-mssql`, `NOTICE.adbc-driver-mssql`). The licence
file also holds the notices of the open-source code linked into the driver. The
API image built with `OB_EXTRA=flight` carries both too.

### `ralforion/orionbelt-semantic-layer-ui`

Built from `Dockerfile.ui` with the `ui` extra. It proxies execution to the
API, so it carries no drivers and no converter.

| Package | Licence |
|---|---|
| gradio | Apache-2.0 |
| pyarrow | Apache-2.0 |

### Transitive dependencies

Not enumerated here, including the vendor client SDKs the drivers pull in, and
everything `gradio` brings with it. They are resolved and pinned in
[`uv.lock`](uv.lock), which records the exact version of every package in a
build, and each carries its own licence in its distribution metadata.

For an authoritative per-image list, read the metadata inside the image rather
than trusting this file to stay current:

```bash
docker run --rm ralforion/orionbelt-semantic-layer-api \
  python -c "import importlib.metadata as m; [print(d.name, d.version) for d in m.distributions()]"
```

## Not redistributed

Installing `orionbelt-semantic-layer` from PyPI pulls its dependencies from
PyPI directly; OrionBelt does not vendor or re-publish them, so that path
redistributes nothing but OrionBelt's own code and the two bundled files above.

## Where these terms came from

- vis-network: the `@license` header of the bundled `vis-network.min.js`
  (version 9.1.2, dated 2022-03-28) and the upstream project page.
- Python packages: the `License-Expression`, `License`, and `License ::`
  classifier fields of each installed distribution's metadata, read from the
  resolved environment rather than transcribed by hand.

## OrionBelt's own components

The workspace publishes several packages under their own terms:

| Package | Licence |
|---|---|
| `orionbelt-semantic-layer` | BUSL-1.1 |
| `ob-driver-core`, `ob-bigquery`, `ob-clickhouse`, `ob-databricks`, `ob-dremio`, `ob-duckdb`, `ob-flight-extension`, `ob-mssql`, `ob-mysql`, `ob-oracle`, `ob-postgres`, `ob-snowflake` | BUSL-1.1 |
| `osi-orionbelt` | Apache-2.0 |

`osi-orionbelt` is deliberately Apache-2.0: it implements the Apache Ossie
(formerly OSI) interchange format and is meant to be usable by anyone working
with that specification, independently of OrionBelt.
