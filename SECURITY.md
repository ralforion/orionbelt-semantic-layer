# Security Policy

## Reporting a vulnerability

Please report security problems privately. Do not open a public issue, pull request or
discussion for them.

Email **info@ralforion.com** with "Security" in the subject line. Please include:

- the component and its version, for example `orionbelt-semantic-layer 3.3.1`, a driver such as
  `ob-postgres`, or a Docker image tag;
- how it is configured, in particular `AUTH_MODE`;
- the steps to reproduce the problem;
- what an attacker can do with it.

We will confirm that we received your report, keep you informed while we work on it, and tell
you when a fix is released. Please keep the details private until then. When the fix is out, the
[changelog](CHANGELOG.md) describes the problem and names you, if you agree.

We do not run a paid bug bounty program.

## Supported versions

Security fixes go into the next release. Older versions do not get fixes, so upgrade to the
latest release on PyPI or Docker Hub to receive them.

## Scope

In scope is everything in this repository and what is published from it:

- the `orionbelt-semantic-layer` package: the REST API, Arrow Flight SQL, the Postgres wire
  protocol, the Gradio UI and the `obsl` CLI;
- the DB-API drivers in [`drivers/`](drivers/);
- the Apache Ossie converter in [`packages/osi-orionbelt`](packages/osi-orionbelt/);
- the Docker images `ralforion/orionbelt-semantic-layer-api`, `-ui` and `-flight`.

Please test against your own installation. Do not scan or load-test the public demo at
`orionbelt.ralforion.com`.

These are not vulnerabilities:

- **An instance with authentication off.** `AUTH_MODE` is `none` by default, so a local install
  works without credentials. Turn authentication on before you expose OrionBelt to a network; the
  [authentication guide](https://ralforion.com/orionbelt-semantic-layer/guide/authentication/)
  shows how.
- **Response headers of the documentation site**, such as `Access-Control-Allow-Origin: *`.
  GitHub Pages sets them for every page, and the site serves only public, static files.
- **Scanner output without a demonstrated impact**, such as a missing header or file with no way
  to exploit it.
