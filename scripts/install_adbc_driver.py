# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Install the ADBC drivers that are not on PyPI, pinned and checksummed.

``ob_mysql`` and ``ob_mssql`` each read through one. ``dbc install <name>``
installs the latest release; the Docker images take these pinned ones instead,
verified against the checksum the publisher gives for the archive.

    python scripts/install_adbc_driver.py /opt/adbc mysql mssql

writes ``/opt/adbc/lib/libadbc_driver_<name>.so``, unmodified, with the LICENSE
and NOTICE it must be redistributed with, and the manifest
``/opt/adbc/drivers/<name>.toml``; set ``ADBC_DRIVER_PATH=/opt/adbc/drivers`` so
the ADBC driver manager finds it. Linux only (amd64, arm64).
"""

from __future__ import annotations

import hashlib
import io
import platform
import sys
import tarfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


@dataclass(frozen=True)
class Driver:
    title: str
    license: str
    version: str
    #: The directory the archives are in, with ``{version}`` for the release.
    release: str
    sha256: dict[str, str]


DRIVERS = {
    # Checksums as GitHub publishes them for the release's assets.
    "mysql": Driver(
        title="ADBC Driver Foundry Driver for MySQL",
        license="Apache-2.0",
        version="0.7.0",
        release="https://github.com/adbc-drivers/mysql/releases/download/go/v{version}",
        sha256={
            "amd64": "5800af8ac8158895d16361ff8c7338ec62c980ffb7ca5921aa59719d2af024b2",
            "arm64": "b646f810dfcc8ce0a33bd6e5bdceeeb6f6669d518478b9c47fa2e34be4124520",
        },
    ),
    # Checksums as in the index ``dbc`` reads, https://dbc-cdn.columnar.tech/index.yaml.
    "mssql": Driver(
        title="Columnar Microsoft SQL Server Driver",
        license="LicenseRef-PBL",  # the Permissive Binary License 1.0
        version="1.9.0",
        release="https://dbc-cdn.columnar.tech/mssql/v{version}",
        sha256={
            "amd64": "a3cf60069aab7ec8f69c3a209aa6bb244b886cb9a0b331e406276c7c1d6ed8be",
            "arm64": "2a2215f4af7b2e367063eb3c4493da6c39a77afe757abc0c24a903ece0e56646",
        },
    ),
}


def install(name: str, dest: Path) -> Path:
    driver = DRIVERS[name]
    arch = ARCH[platform.machine().lower()]
    asset = f"{name}_linux_{arch}_v{driver.version}.tar.gz"
    url = f"{driver.release.format(version=driver.version)}/{asset}"
    with urllib.request.urlopen(url, timeout=120) as response:
        payload = response.read()
    digest = hashlib.sha256(payload).hexdigest()
    if digest != driver.sha256[arch]:
        raise SystemExit(f"{asset}: sha256 {digest}, expected {driver.sha256[arch]}")

    library = dest / "lib" / f"libadbc_driver_{name}.so"
    library.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        for member_name, target in (
            (library.name, library),
            ("LICENSE", library.parent / f"LICENSE.adbc-driver-{name}"),
            ("NOTICE", library.parent / f"NOTICE.adbc-driver-{name}"),
        ):
            member = archive.extractfile(member_name)
            assert member is not None, f"{asset} has no {member_name}"
            target.write_bytes(member.read())

    manifest = dest / "drivers" / f"{name}.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "manifest_version = 1\n"
        f"name = '{driver.title}'\n"
        f"license = '{driver.license}'\n"
        f"version = '{driver.version}'\n"
        "\n"
        "[ADBC]\n"
        "version = '1.1.0'\n"
        "\n"
        "[Driver]\n"
        "[Driver.shared]\n"
        f"linux_{arch} = '{library}'\n"
    )
    return manifest


if __name__ == "__main__":
    for requested in sys.argv[2:]:
        print(install(requested, Path(sys.argv[1])))
