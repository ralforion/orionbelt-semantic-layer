# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""python-tds's check that a certificate belongs to the server connected to.

python-tds reads a certificate's names through ``X509.get_extension``, which
current pyOpenSSL no longer has, so its check raises ``AttributeError`` for
every certificate whose common name is not the host itself: Azure SQL's, for
one. The check runs inside the login, before the password is sent, and offers
no hook, so importing this module replaces the function.
"""

from __future__ import annotations

import ipaddress
from typing import Any

import pytds.tls
from cryptography import x509


def _matches(pattern: str, host: str) -> bool:
    """Whether a certificate's DNS name covers *host*. ``*`` stands for the
    whole first label and for that one only (RFC 6125)."""
    pattern, host = pattern.lower().rstrip("."), host.lower().rstrip(".")
    if not pattern.startswith("*."):
        return pattern == host
    label, _, parent = host.partition(".")
    return bool(label) and "." in parent and parent == pattern[2:]


def certificate_covers(cert: x509.Certificate, host: str) -> bool:
    """Whether *cert* was issued for *host*, a DNS name or an IP address.

    Its subject's common name counts only when it has no alternative names.
    """
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        common = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
        return any(_matches(str(name.value), host) for name in common)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return any(_matches(name, host) for name in names.get_values_for_type(x509.DNSName))
    return address in names.get_values_for_type(x509.IPAddress)


def _validate_host(cert: Any, name: bytes) -> bool:
    return certificate_covers(cert.to_cryptography(), name.decode("ascii"))


pytds.tls.validate_host = _validate_host
