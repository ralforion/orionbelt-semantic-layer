# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tests for ob_bigquery.connect()."""

from __future__ import annotations

from unittest.mock import patch

import pytest

import ob_bigquery


def test_connect_names_the_client_in_the_user_agent() -> None:
    with patch("google.cloud.bigquery.Client") as client:
        ob_bigquery.connect(project="p", client_name="app/1.0")
        assert client.call_args.kwargs["client_info"].user_agent == "app/1.0"
        ob_bigquery.connect(project="p")
        assert "client_info" not in client.call_args.kwargs


def test_connect_with_an_access_token() -> None:
    """A federated user's Google access token, instead of a key file or ADC."""
    from google.oauth2.credentials import Credentials

    with patch("google.cloud.bigquery.Client") as client:
        ob_bigquery.connect(project="p", access_token="the-token", credentials_file=None)
        credentials = client.call_args.kwargs["credentials"]
        assert isinstance(credentials, Credentials)
        assert credentials.token == "the-token"


def test_connect_with_the_content_of_a_credentials_file() -> None:
    """A caller that read the key file once signs in with what it read,
    through Google's own loader."""
    import json

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from google.oauth2 import service_account

    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode()
    )
    info = json.dumps(
        {
            "type": "service_account",
            "client_email": "a@p.iam.gserviceaccount.com",
            "private_key": pem,
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )
    with patch("google.cloud.bigquery.Client") as client:
        ob_bigquery.connect(project="p", credentials_json=info.encode())
        credentials = client.call_args.kwargs["credentials"]
        assert isinstance(credentials, service_account.Credentials)
        assert credentials.service_account_email == "a@p.iam.gserviceaccount.com"

        with pytest.raises(ValueError, match="not both"):
            ob_bigquery.connect(project="p", credentials_json=info, credentials_file="k.json")
