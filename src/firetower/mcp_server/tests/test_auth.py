"""Tests for the @sentry.io Workspace gate (Hop 1), incl. signature verification."""

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastmcp.exceptions import FastMCPError

from firetower.mcp_server import auth
from firetower.mcp_server.auth import (
    ACCESS_GROUP,
    SentryGoogleProvider,
    require_sentry_account,
)
from firetower.testing import as_mock

TEST_AUD = "test-client-id.apps.googleusercontent.com"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _id_token(
    signing_key: rsa.RSAPrivateKey = _KEY,
    aud: str = TEST_AUD,
    iss: str = "https://accounts.google.com",
    exp: int | None = None,
    **claims: str | bool | None,
):
    payload = {
        "aud": aud,
        "iss": iss,
        "exp": exp if exp is not None else int(time.time()) + 3600,
        "sub": "google-subject",
        **claims,
    }
    return jwt.encode(payload, signing_key, algorithm="RS256")


def _provider(
    jwks_public_key: rsa.RSAPublicKey | None = None, audience: str = TEST_AUD
) -> SentryGoogleProvider:
    provider = object.__new__(SentryGoogleProvider)  # skip GoogleProvider.__init__
    provider._expected_audience = audience
    jwks = MagicMock()
    jwks.get_signing_key_from_jwt.return_value = SimpleNamespace(
        key=jwks_public_key or _KEY.public_key()
    )
    provider._jwks_client = jwks
    provider._token_validator = MagicMock(
        verify_token=AsyncMock(
            return_value=SimpleNamespace(
                claims={
                    "aud": audience,
                    "sub": "google-subject",
                    "email": "a@sentry.io",
                    "email_verified": True,
                }
            )
        )
    )
    provider._group_membership_checker = MagicMock(
        is_member=AsyncMock(return_value=True)
    )
    return provider


def _extract(
    idp_tokens: dict[str, Any],
    include_access_token: bool = True,
    jwks_public_key: rsa.RSAPublicKey | None = None,
) -> dict[str, Any] | None:
    tokens = dict(idp_tokens)
    if include_access_token and "id_token" in tokens:
        tokens.setdefault("access_token", "opaque-google-token")
    return asyncio.run(_provider(jwks_public_key)._extract_upstream_claims(tokens))


def test_admits_verified_sentry_account():
    token = _id_token(hd="sentry.io", email="a@sentry.io", email_verified=True)
    assert _extract({"id_token": token}) == {
        "sub": "google-subject",
        "hd": "sentry.io",
        "email": "a@sentry.io",
        "email_verified": True,
        "group": ACCESS_GROUP,
    }


def test_rejects_sentry_account_outside_access_group():
    provider = _provider()
    as_mock(provider._group_membership_checker.is_member).return_value = False
    token = _id_token(hd="sentry.io", email="a@sentry.io", email_verified=True)

    with pytest.raises(FastMCPError, match=ACCESS_GROUP):
        asyncio.run(
            provider._extract_upstream_claims(
                {"id_token": token, "access_token": "opaque-google-token"}
            )
        )

    as_mock(provider._group_membership_checker.is_member).assert_awaited_once_with(
        "opaque-google-token", "a@sentry.io"
    )


def test_rejects_wrong_domain():
    token = _id_token(hd="evil.com", email="a@evil.com", email_verified=True)
    with pytest.raises(FastMCPError):
        _extract({"id_token": token})


def test_rejects_missing_hd():
    token = _id_token(email="a@gmail.com", email_verified=True)
    with pytest.raises(FastMCPError):
        _extract({"id_token": token})


def test_rejects_unverified_email():
    token = _id_token(hd="sentry.io", email="a@sentry.io", email_verified=False)
    with pytest.raises(FastMCPError):
        _extract({"id_token": token})


def test_rejects_missing_subject():
    token = _id_token(
        sub=None, hd="sentry.io", email="a@sentry.io", email_verified=True
    )
    with pytest.raises(FastMCPError):
        _extract({"id_token": token})


def test_rejects_bad_signature():
    # Signed with a key that does NOT match the JWKS public key.
    token = _id_token(signing_key=_OTHER_KEY, hd="sentry.io", email_verified=True)
    with pytest.raises(FastMCPError):
        _extract({"id_token": token}, jwks_public_key=_KEY.public_key())


def test_rejects_wrong_algorithm():
    token = jwt.encode(
        {
            "aud": TEST_AUD,
            "iss": "https://accounts.google.com",
            "exp": int(time.time()) + 3600,
        },
        "not-an-rsa-key-long-enough-for-hs256",
        algorithm="HS256",
    )
    with pytest.raises(FastMCPError):
        _extract({"id_token": token})


def test_rejects_wrong_audience():
    token = _id_token(aud="some-other-client", hd="sentry.io", email_verified=True)
    with pytest.raises(FastMCPError):
        _extract({"id_token": token})


def test_rejects_wrong_issuer():
    token = _id_token(iss="https://evil.example", hd="sentry.io", email_verified=True)
    with pytest.raises(FastMCPError):
        _extract({"id_token": token})


def test_tolerates_token_set_without_id_token():
    # A token set with no id_token at all yields no claims (rather than raising).
    assert _extract({}) is None


def test_admits_refresh_with_access_token_and_no_id_token():
    # fastmcp re-extracts on refresh from the merged raw_token_data. A Google
    # refresh response carries an access_token but no id_token; if the merged set
    # has no id_token, we must NOT raise (would lock out the user).
    assert _extract({"access_token": "opaque-google-token"}) is None


def test_admits_refresh_with_expired_login_id_token():
    # The real refresh case: fastmcp merges {**stored, **refresh_response}, so the
    # ORIGINAL (now-expired) login id_token survives. We must still admit, since
    # the successful upstream refresh proves liveness and identity is immutable.
    expired = _id_token(
        exp=int(time.time()) - 3600,
        hd="sentry.io",
        email="a@sentry.io",
        email_verified=True,
    )
    assert _extract({"id_token": expired, "access_token": "opaque"}) == {
        "sub": "google-subject",
        "hd": "sentry.io",
        "email": "a@sentry.io",
        "email_verified": True,
        "group": ACCESS_GROUP,
    }


def test_rejects_expired_token_without_active_access_token():
    expired = _id_token(
        exp=int(time.time()) - 3600,
        hd="sentry.io",
        email="a@sentry.io",
        email_verified=True,
    )
    with pytest.raises(FastMCPError):
        _extract({"id_token": expired}, include_access_token=False)


def test_rejects_expired_token_for_different_access_token_identity():
    expired = _id_token(
        exp=int(time.time()) - 3600,
        hd="sentry.io",
        email="different@sentry.io",
        email_verified=True,
    )
    with pytest.raises(FastMCPError):
        _extract({"id_token": expired, "access_token": "opaque"})


def test_rejects_expired_token_for_different_access_token_subject():
    provider = _provider()
    as_mock(provider._token_validator.verify_token).return_value.claims["sub"] = (
        "other-subject"
    )
    expired = _id_token(
        exp=int(time.time()) - 3600,
        hd="sentry.io",
        email="a@sentry.io",
        email_verified=True,
    )

    with pytest.raises(FastMCPError):
        asyncio.run(
            provider._extract_upstream_claims(
                {"id_token": expired, "access_token": "opaque"}
            )
        )


def test_rejects_expired_token_with_bad_signature():
    # Skipping exp must NOT weaken signature verification: an expired token signed
    # by the wrong key is still rejected.
    expired_bad = _id_token(
        signing_key=_OTHER_KEY,
        exp=int(time.time()) - 3600,
        hd="sentry.io",
        email_verified=True,
    )
    with pytest.raises(FastMCPError):
        _extract({"id_token": expired_bad}, jwks_public_key=_KEY.public_key())


def test_rejects_expired_token_for_wrong_domain():
    # Skipping exp must NOT weaken the domain gate either.
    expired_evil = _id_token(
        exp=int(time.time()) - 3600, hd="evil.com", email_verified=True
    )
    with pytest.raises(FastMCPError):
        _extract({"id_token": expired_evil})


def test_rejects_when_jwks_fetch_fails():
    # A transient JWKS fetch failure (or a token kid with no matching key) raises
    # jwt.PyJWKClientError, which is NOT a subclass of InvalidTokenError. It must
    # still surface as a controlled FastMCPError, not propagate raw.
    provider = _provider()
    as_mock(
        provider._jwks_client.get_signing_key_from_jwt
    ).side_effect = jwt.PyJWKClientError("boom")
    token = _id_token(hd="sentry.io", email="a@sentry.io", email_verified=True)
    with pytest.raises(FastMCPError):
        asyncio.run(provider._extract_upstream_claims({"id_token": token}))


def test_group_membership_checker_uses_transitive_membership(
    monkeypatch: pytest.MonkeyPatch,
):
    requests = []

    class FakeResponse:
        def __init__(self, status_code: int, body: dict[str, Any]):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(
            self, url: str, *, params: dict[str, str], headers: dict[str, str]
        ):
            requests.append((url, params, headers))
            if url == auth.GOOGLE_GROUPS_LOOKUP_URL:
                return FakeResponse(200, {"name": "groups/team"})
            return FakeResponse(200, {"hasMembership": True})

    monkeypatch.setattr(auth.httpx, "AsyncClient", lambda **_kwargs: FakeClient())

    assert asyncio.run(
        auth.GoogleGroupMembershipChecker().is_member(
            "access-token", "employee@sentry.io"
        )
    )
    assert requests == [
        (
            auth.GOOGLE_GROUPS_LOOKUP_URL,
            {"groupKey.id": ACCESS_GROUP},
            {"Authorization": "Bearer access-token"},
        ),
        (
            "https://cloudidentity.googleapis.com/v1/groups/team/"
            "memberships:checkTransitiveMembership",
            {"query": "member_key_id == 'employee@sentry.io'"},
            {"Authorization": "Bearer access-token"},
        ),
    ]


def test_group_membership_checker_fails_closed(monkeypatch: pytest.MonkeyPatch):
    class FakeResponse:
        status_code = 403

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(auth.httpx, "AsyncClient", lambda **_kwargs: FakeClient())

    assert not asyncio.run(
        auth.GoogleGroupMembershipChecker().is_member(
            "access-token", "employee@sentry.io"
        )
    )


def test_init_requires_client_id():
    with pytest.raises(ValueError):
        SentryGoogleProvider(client_id="", client_secret="x", base_url="https://x")


class _FakeToken:
    def __init__(self, claims: dict[str, Any]):
        self.claims = claims


def test_fallback_admits_sentry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        auth,
        "get_access_token",
        lambda: _FakeToken(
            {
                "upstream_claims": {
                    "sub": "google-subject",
                    "hd": "sentry.io",
                    "email_verified": True,
                    "group": ACCESS_GROUP,
                }
            }
        ),
    )
    require_sentry_account()  # no raise


@pytest.mark.parametrize(
    "claims",
    [
        {},
        {
            "upstream_claims": {
                "sub": "google-subject",
                "hd": "evil.com",
                "email_verified": True,
            }
        },
        {
            "upstream_claims": {
                "sub": "google-subject",
                "hd": "sentry.io",
                "email_verified": False,
            }
        },
        {
            "upstream_claims": {
                "hd": "sentry.io",
                "email_verified": True,
                "group": ACCESS_GROUP,
            }
        },
        {
            "upstream_claims": {
                "sub": "google-subject",
                "hd": "sentry.io",
                "email_verified": True,
                "group": "contractors@sentry.io",
            }
        },
    ],
)
def test_fallback_rejects(monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]):
    monkeypatch.setattr(auth, "get_access_token", lambda: _FakeToken(claims))
    with pytest.raises(FastMCPError):
        require_sentry_account()


def test_fallback_rejects_when_no_token(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(auth, "get_access_token", lambda: None)
    with pytest.raises(FastMCPError):
        require_sentry_account()
