from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import base64
import hashlib
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives.asymmetric import rsa
from datetime import UTC, datetime, timedelta
import jwt
import pytest

from apps.core.application.bff_auth import (
    BffSession,
    OidcConfig,
    OidcSessionManager,
)
from packages.contracts.http_identity import AuthenticationError


def _manager(tmp_path):
    manager = OidcSessionManager.__new__(OidcSessionManager)
    manager.config = OidcConfig(
        issuer="http://127.0.0.1:18090/realms/local",
        client_id="nexus-local",
        redirect_uri="http://127.0.0.1:18082/auth/callback",
        session_db=str(tmp_path / "sessions.sqlite3"),
        cookie_secure=False,
    )
    manager._lock = threading.RLock()
    manager._metadata = {
        "authorization_endpoint": "http://127.0.0.1:18090/auth",
        "token_endpoint": "http://127.0.0.1:18090/token",
        "jwks_uri": "http://127.0.0.1:18090/keys",
    }
    manager._initialize_db()
    return manager


def test_login_uses_pkce_s256_and_server_stored_state(tmp_path):
    manager = _manager(tmp_path)

    authorization_url, state = manager.begin_login("//attacker.invalid")

    query = parse_qs(urlsplit(authorization_url).query)
    assert query["state"] == [state]
    assert query["scope"] == ["openid"]
    assert query["nonce"][0]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    with manager._connect() as db:
        stored = db.execute(
            "SELECT verifier, nonce, return_path FROM bff_transactions"
        ).fetchone()
    assert stored[0] not in query["code_challenge"]
    assert stored[1] == query["nonce"][0]
    assert stored[2] == "/"
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(stored[0].encode()).digest()
    ).rstrip(b"=").decode()
    assert query["code_challenge"] == [expected]


def test_logout_provider_location_keeps_tokens_on_the_server(tmp_path):
    manager = _manager(tmp_path)
    manager._metadata["end_session_endpoint"] = "https://identity.example.test/logout"
    session = BffSession(
        "opaque-cookie", "private-access", "private-refresh", "private-id-jwt",
        manager.config.issuer, "subject-a", int(time.time()) + 60, "csrf",
    )
    manager._store(session)
    location = manager.logout(session.session_id)
    assert location is not None
    query = parse_qs(urlsplit(location).query)
    assert query["client_id"] == [manager.config.client_id]
    assert "id_token_hint" not in query
    for secret in (session.access_token, session.refresh_token, session.id_token):
        assert secret not in location
    assert manager.get_session(session.session_id) is None


def test_callback_consumes_state_and_rotates_to_fresh_session(tmp_path):
    manager = _manager(tmp_path)
    authorization_url, state = manager.begin_login()
    auth_query = parse_qs(urlsplit(authorization_url).query)
    token_request = {}

    def fake_token_endpoint(_url, values):
        token_request.update(values)
        return {
            "access_token": "synthetic-access",
            "refresh_token": "synthetic-refresh",
            "id_token": "synthetic-id-token",
            "expires_in": 300,
        }

    manager._post_form = fake_token_endpoint
    verified_nonces = []

    def verify_id_token(_token, nonce):
        verified_nonces.append(nonce)
        return {
            "iss": manager.config.issuer,
            "sub": "subject-a",
            "name": "  Verified Profile  ",
            "preferred_username": "profile-a",
        }

    manager._verify_id_token = verify_id_token
    session, return_path = manager.complete_login("authorization-code", state)
    assert return_path == "/"
    assert session.session_id != state
    assert session.display_name == "Verified Profile"
    selected = manager.select_workspace(session, "tenant-a")
    assert manager.get_session(selected.session_id) == selected
    assert selected.display_name == session.display_name
    assert verified_nonces == auth_query["nonce"]
    assert token_request["code_verifier"]
    with pytest.raises(AuthenticationError):
        manager.complete_login("authorization-code", state)


def test_id_token_signature_issuer_audience_expiry_and_nonce(tmp_path):
    manager = _manager(tmp_path)
    private_key = rsa.generate_private_key(
        public_exponent=65537, key_size=2048
    )
    manager._jwks = SimpleNamespace(
        get_signing_key_from_jwt=lambda _token: SimpleNamespace(
            key=private_key.public_key()
        )
    )
    nonce = "expected-nonce"
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": manager.config.issuer,
            "sub": "subject-a",
            "aud": manager.config.client_id,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=3)).timestamp()),
            "nonce": nonce,
        },
        private_key,
        algorithm="RS256",
    )

    assert manager._verify_id_token(token, nonce)["sub"] == "subject-a"
    with pytest.raises(AuthenticationError):
        manager._verify_id_token(token, "wrong-nonce")


def test_callback_rejects_missing_or_replayed_state(tmp_path):
    manager = _manager(tmp_path)
    with pytest.raises(AuthenticationError):
        manager.complete_login("synthetic-code", "unknown-state")


def test_session_tokens_stay_in_sqlite_and_logout_revokes_session(tmp_path):
    manager = _manager(tmp_path)
    session = BffSession(
        "opaque-session-id", "synthetic-access", "synthetic-refresh",
        "synthetic-id", manager.config.issuer, "subject-a",
        int(time.time()) + 60, "csrf-value", "tenant-a",
    )

    manager._store(session)
    with manager._connect() as db:
        raw = db.execute("SELECT payload FROM bff_sessions").fetchone()[0]
    assert "synthetic-access" in raw
    assert "synthetic-refresh" in raw
    assert manager.get_session(session.session_id) == session
    manager.logout(session.session_id)
    assert manager.get_session(session.session_id) is None


def test_concurrent_expiration_refresh_rotates_once(tmp_path):
    manager = _manager(tmp_path)
    old = BffSession(
        "opaque-session-id", "expired-access", "old-refresh",
        "synthetic-id", manager.config.issuer, "subject-a",
        int(time.time()) - 1, "csrf-value", "tenant-a", "Verified Profile",
    )
    manager._store(old)
    calls = 0
    calls_lock = threading.Lock()

    def fake_post(_url, values):
        nonlocal calls
        assert values["grant_type"] == "refresh_token"
        with calls_lock:
            calls += 1
        time.sleep(0.03)
        return {
            "access_token": "fresh-access",
            "refresh_token": "fresh-refresh",
            "expires_in": 300,
        }

    manager._post_form = fake_post
    with ThreadPoolExecutor(max_workers=8) as pool:
        sessions = list(
            pool.map(
                lambda _i: manager.get_session(old.session_id), range(8)
            )
        )

    assert calls == 1
    assert all(
        item is not None and item.access_token == "fresh-access"
        and item.display_name == "Verified Profile"
        for item in sessions
    )
