# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Signing in to Azure SQL with Microsoft Entra ID.

The ADBC driver gets its token itself, told how by its ``fedauth`` parameter.
python-tds takes a token, which the ``azure-identity`` package gets for it
(``pip install "ob-mssql[entra]"``).
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from ob_mssql.exceptions import InterfaceError, OperationalError, ProgrammingError

EntraAuth = Literal["service_principal", "managed_identity", "cli", "default"]

#: The ADBC driver's name for each way to sign in.
_FEDAUTH: dict[str, str] = {
    "service_principal": "ActiveDirectoryServicePrincipal",
    "managed_identity": "ActiveDirectoryManagedIdentity",
    "cli": "ActiveDirectoryAzCli",
    "default": "ActiveDirectoryDefault",
}

#: What a token for Azure SQL is asked for.
_SCOPE = "https://database.windows.net/.default"


#: The ADBC driver's parameters that say who signs in: ``entra_auth`` does.
_SIGN_IN_OPTIONS = frozenset(
    {
        "fedauth",
        "authenticator",
        "user id",
        "user",
        "uid",
        "password",
        "pwd",
        "resource id",
        "applicationclientid",
        "clientcertpath",
        "clientassertion",
        "userassertion",
        "serviceconnectionid",
        "systemtoken",
        "tokenfilepath",
    }
)

#: The values of its ``encrypt`` that encrypt the whole connection.
_ENCRYPTED = frozenset({"strict", "mandatory", "true", "yes", "t", "1"})


def check_options(options: dict[str, str]) -> None:
    """Refuse further ADBC parameters that would undo an Entra sign-in: another
    way to sign in, or a token sent in the clear. The driver reads their names
    in any case."""
    for name, value in options.items():
        key = name.strip().lower()
        if key in _SIGN_IN_OPTIONS:
            raise ProgrammingError(f"options has '{name}', which entra_auth sets.")
        if key == "encrypt" and str(value).strip().lower() not in _ENCRYPTED:
            raise ProgrammingError(
                f"options has {name}='{value}', but entra_auth needs an encrypted connection: "
                "a token is not sent in the clear."
            )


@dataclass(frozen=True)
class EntraSignIn:
    """How a connection signs in with Entra ID, checked when it is made."""

    auth: str
    tenant_id: str | None = None
    client_id: str | None = None
    client_secret: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.auth not in _FEDAUTH:
            ways = ", ".join(get_args(EntraAuth))
            raise ProgrammingError(f"entra_auth is '{self.auth}'; give one of {ways}.")
        given = {
            name
            for name in ("tenant_id", "client_id", "client_secret")
            if getattr(self, name) is not None
        }
        needed = {"tenant_id", "client_id", "client_secret"}
        if self.auth == "service_principal":
            if missing := sorted(needed - given):
                raise ProgrammingError(
                    f"entra_auth='service_principal' needs {', '.join(missing)} too."
                )
            return
        # A managed identity of its own, rather than the machine's, has a client ID.
        taken = {"client_id"} if self.auth == "managed_identity" else set()
        if unused := sorted(given - taken):
            raise ProgrammingError(f"entra_auth='{self.auth}' does not use {', '.join(unused)}.")

    def adbc(self) -> tuple[str | None, str | None, dict[str, str]]:
        """The ADBC driver's user, password and further parameters."""
        user = self.client_id
        if self.auth == "service_principal":
            user = f"{self.client_id}@{self.tenant_id}"
        return user, self.client_secret, {"fedauth": _FEDAUTH[self.auth]}

    def token(self) -> Callable[[], str]:
        """What python-tds calls for an access token."""
        try:
            identity: Any = importlib.import_module("azure.identity")
            azure_error: type[Exception] = importlib.import_module(
                "azure.core.exceptions"
            ).AzureError
        except ImportError as error:
            raise InterfaceError(
                "Signing in with Entra ID through python-tds needs the azure-identity package: "
                "run `pip install 'ob-mssql[entra]'`, or install the ADBC driver "
                "(`pip install dbc`, `dbc install mssql`)."
            ) from error
        credential: Any
        try:
            if self.auth == "service_principal":
                credential = identity.ClientSecretCredential(
                    self.tenant_id, self.client_id, self.client_secret
                )
            elif self.auth == "managed_identity":
                credential = identity.ManagedIdentityCredential(client_id=self.client_id)
            elif self.auth == "cli":
                credential = identity.AzureCliCredential()
            else:
                credential = identity.DefaultAzureCredential()
        except ValueError as error:  # such as a tenant ID that cannot be one
            raise ProgrammingError(str(error)) from error

        def token() -> str:
            try:
                with credential:
                    return str(credential.get_token(_SCOPE).token)
            except azure_error as error:
                raise OperationalError(str(error)) from error

        return token
