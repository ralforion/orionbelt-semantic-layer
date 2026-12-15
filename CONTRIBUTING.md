# Contributing to OrionBelt Semantic Layer

Thank you for your interest in contributing. OrionBelt Semantic Layer is owned and maintained by
RALFORION d.o.o. and licensed under the [Business Source License 1.1](LICENSE).

## Contributor License Agreement

Every contribution is made under the [Contributor License Agreement](CLA.md). Submitting a pull
request, issue, patch or other contribution means you agree to it, so please read it first. In
short: you keep the copyright in your work, and you grant RALFORION d.o.o. the right to use and
relicense it, including under the Business Source License, Apache License 2.0 or a commercial
license. If your employer has rights to what you write, make sure you are allowed to contribute it.

Pull requests are also signed explicitly. The CLA Assistant bot identifies the contributors from a
pull request's commits, not only whoever opened it, and posts one comment listing those who have not
signed yet, with a link to sign. Each signs once with their GitHub account, and that signature
covers their later pull requests to all OrionBelt repositories until the CLA text changes. A pull
request can be merged only when the CLA check passes, that is, when every contributor the bot
identifies has signed. A contribution made outside a pull request, such as a patch in an issue or by
email, is taken only after you have signed through CLA Assistant or confirmed the CLA in writing.

## Before you start

For anything bigger than a small fix, open an issue first and describe what you want to change,
so the approach is agreed before you write the code.

Security problems are the exception: report them privately, as [SECURITY.md](SECURITY.md)
describes, not in an issue.

## Development setup

```bash
uv sync                    # all dependencies
uv run pytest              # tests
uv run ruff check src/     # lint
uv run ruff format src/ tests/
uv run mypy src/           # type check (strict)
uvx --from 'reuse[charset-normalizer]==6.2.0' reuse lint  # every file states its license
```

The [development guide](docs/getting-started/development.md) covers the project layout, the docs
build, and what to update together when the OBML model format changes.

## Pull requests

- Branch off `main` and keep one topic per pull request.
- `ruff check`, `ruff format`, `mypy` and `pytest` must pass; CI runs them on every pull request.
- Add tests for any change in behavior.
- Start every new code file (`.py`, `.sh`, `.ts`, Dockerfile) with the SPDX header the others carry; `reuse annotate` writes it (see the development guide). Third-party files and new file types go into `REUSE.toml`.
- Describe user-visible changes in [CHANGELOG.md](CHANGELOG.md) under `[Unreleased]`.
- A change to the OBML format also updates the JSON Schema, the contract manifest, the docs and
  the converter in `packages/osi-orionbelt`; see "Changing the OBML model" in the development
  guide.

## Commercial licensing

For a commercial license, contact licensing@ralforion.com.
