"""Server-side OIDC session primitives for the Control Plane BFF.

The browser receives only an opaque session cookie. OAuth tokens and PKCE
material remain in a local SQLite session store and are never serialized to
HTTP responses.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import threading
import time
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import jwt
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from packages.contracts.http_identity import (
    AuthenticationError,
    AuthenticationUnavailable,
)


@dataclass(frozen=True, slots=True)
class OidcConfig:
    issuer: str
    client_id: str
    redirect_uri: str
    session_db: str
    client_secret: str | None = None
    cookie_secure: bool = True
    session_ttl_seconds: int = 28800
    timeout_seconds: float = 5.0


@dataclass(frozen=True, slots=True)
class BffSession:
    session_id: str
    access_token: str
    refresh_token: str | None
    id_token: str
    issuer: str
    subject: str
    expires_at: int
    csrf_token: str
    workspace_id: str | None = None
    display_name: str | None = None


class OidcSessionManager:
    """OIDC Authorization Code + PKCE S256 with SQLite server sessions."""

    def __init__(self, config: OidcConfig) -> None:
        self.config = config
        self._lock = threading.RLock()
        metadata_url = (
            config.issuer.rstrip("/")
            + "/.well-known/openid-configuration"
        )
        self._metadata = self._get_json(metadata_url)
        metadata_issuer = self._metadata.get("issuer", "").rstrip("/")
        if metadata_issuer != config.issuer.rstrip("/"):
            raise ValueError("OIDC issuer metadata mismatch")
        self._jwks = jwt.PyJWKClient(
            self._metadata["jwks_uri"], timeout=config.timeout_seconds
        )
        self._initialize_db()

    def _initialize_db(self) -> None:
        if os.name == "posix" and self.config.session_db != ":memory:":
            descriptor = os.open(
                self.config.session_db,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError("session store must be a regular file")
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS bff_sessions "
                "(sid_hash TEXT PRIMARY KEY, payload TEXT NOT NULL, "
                "expires_at INTEGER NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS bff_transactions "
                "(state_hash TEXT PRIMARY KEY, verifier TEXT NOT NULL, "
                "nonce TEXT NOT NULL, return_path TEXT NOT NULL, "
                "expires_at INTEGER NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.config.session_db, timeout=5)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _get_json(self, url: str) -> dict[str, Any]:
        request = Request(url, headers={"Accept": "application/json"})
        with urlopen(request, timeout=self.config.timeout_seconds) as response:
            value = json.loads(response.read(1_000_001).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("OIDC endpoint returned invalid JSON")
        return value

    @staticmethod
    def _hash(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def begin_login(self, return_path: str = "/") -> tuple[str, str]:
        # Never accept an absolute URL, scheme-relative URL, or backslash path.
        if (
            not return_path.startswith("/")
            or return_path.startswith("//")
            or "\\" in return_path
        ):
            return_path = "/"
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = (
            __import__("base64")
            .urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        with self._connect() as db:
            db.execute(
                "DELETE FROM bff_transactions WHERE expires_at <= ?",
                (int(time.time()),),
            )
            db.execute(
                "INSERT INTO bff_transactions VALUES (?, ?, ?, ?, ?)",
                (self._hash(state), verifier, nonce, return_path,
                 int(time.time()) + 600),
            )
        params = {
            "client_id": self.config.client_id,
            "response_type": "code",
            # The BFF only needs the authenticated subject. Requesting the
            # optional profile scope makes Keycloak reject this client when
            # that scope is not assigned in its effective client config.
            "scope": "openid",
            "redirect_uri": self.config.redirect_uri,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return (
            self._metadata["authorization_endpoint"]
            + "?"
            + urlencode(params),
            state,
        )

    def complete_login(self, code: str, state: str) -> tuple[BffSession, str]:
        if not code or not state:
            raise AuthenticationError("OIDC callback parameters are missing")
        with self._connect() as db:
            row = db.execute(
                "SELECT verifier, nonce, return_path FROM bff_transactions "
                "WHERE state_hash=? AND expires_at>?",
                (self._hash(state), int(time.time())),
            ).fetchone()
            db.execute(
                "DELETE FROM bff_transactions WHERE state_hash=?",
                (self._hash(state),),
            )
        if row is None:
            raise AuthenticationError("OIDC state is invalid or expired")
        verifier, nonce, return_path = row
        payload: dict[str, str] = {
            "grant_type": "authorization_code",
            "client_id": self.config.client_id,
            "code": code,
            "redirect_uri": self.config.redirect_uri,
            "code_verifier": verifier,
        }
        if self.config.client_secret:
            payload["client_secret"] = self.config.client_secret
        tokens = self._post_form(self._metadata["token_endpoint"], payload)
        claims = self._verify_id_token(tokens.get("id_token", ""), nonce)
        display_name = next(
            (
                value.strip()[:128]
                for key in ("name", "preferred_username")
                if isinstance(value := claims.get(key), str) and value.strip()
            ),
            None,
        )
        now = int(time.time())
        sid = secrets.token_urlsafe(32)
        session = BffSession(
            session_id=sid,
            access_token=str(tokens["access_token"]),
            refresh_token=tokens.get("refresh_token"),
            id_token=str(tokens["id_token"]),
            issuer=str(claims["iss"]),
            subject=str(claims["sub"]),
            expires_at=now + max(1, int(tokens.get("expires_in", 60))),
            csrf_token=secrets.token_urlsafe(32),
            display_name=display_name,
        )
        self._store(session)
        return session, return_path

    def _post_form(self, url: str, values: dict[str, str]) -> dict[str, Any]:
        body = urlencode(values).encode("ascii")
        request = Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
        )
        try:
            with urlopen(
                request, timeout=self.config.timeout_seconds
            ) as response:
                result = json.loads(response.read(1_000_001).decode("utf-8"))
        except HTTPError as exc:
            if exc.code >= 500:
                raise AuthenticationUnavailable(
                    "OIDC token endpoint unavailable"
                ) from exc
            raise AuthenticationError(
                "OIDC authorization code rejected"
            ) from exc
        except (URLError, TimeoutError) as exc:
            raise AuthenticationUnavailable(
                "OIDC token endpoint unavailable"
            ) from exc
        except ValueError as exc:
            raise AuthenticationError(
                "OIDC token response invalid"
            ) from exc
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("access_token"), str)
            or not isinstance(result.get("id_token"), str)
        ):
            raise AuthenticationError("OIDC token response invalid")
        return result

    def _verify_id_token(
        self, token: str, expected_nonce: str
    ) -> dict[str, Any]:
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=self.config.issuer.rstrip("/"),
                audience=self.config.client_id,
                options={
                    "require": [
                        "exp", "iat", "iss", "sub", "aud", "nonce"
                    ]
                },
            )
        except PyJWKClientConnectionError as exc:
            raise AuthenticationUnavailable(
                "OIDC signing keys unavailable"
            ) from exc
        except (PyJWKClientError, jwt.PyJWTError) as exc:
            raise AuthenticationError("OIDC ID token rejected") from exc
        if not secrets.compare_digest(
            str(claims.get("nonce", "")), expected_nonce
        ):
            raise AuthenticationError("OIDC nonce is invalid")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise AuthenticationError("OIDC subject is invalid")
        return claims

    def _store(self, session: BffSession) -> None:
        payload = json.dumps(
            {k: getattr(session, k) for k in session.__dataclass_fields__},
            separators=(",", ":"),
        )
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO bff_sessions VALUES (?, ?, ?)",
                (
                    self._hash(session.session_id), payload,
                    int(time.time()) + self.config.session_ttl_seconds,
                ),
            )

    def get_session(self, session_id: str | None) -> BffSession | None:
        if not session_id:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT payload, expires_at FROM bff_sessions "
                "WHERE sid_hash=?",
                (self._hash(session_id),),
            ).fetchone()
        if row is None or row[1] <= int(time.time()):
            return None
        values = json.loads(row[0])
        session = BffSession(**values)
        if session.expires_at <= int(time.time()):
            # Serialize token rotation and re-read after acquiring the lock:
            # parallel requests sharing a session must not reuse a rotated
            # refresh token or overwrite a newer token pair.
            with self._lock:
                current = self.get_session_no_refresh(session_id)
                if current is None:
                    return None
                if current.expires_at > int(time.time()):
                    return current
                return self.refresh(current)
        return session

    def refresh(self, session: BffSession) -> BffSession:
        if not session.refresh_token:
            self.logout(session.session_id)
            raise AuthenticationError("session expired")
        form = {
            "grant_type": "refresh_token",
            "client_id": self.config.client_id,
            "refresh_token": session.refresh_token,
        }
        if self.config.client_secret:
            form["client_secret"] = self.config.client_secret
        with self._lock:
            tokens = self._post_form(self._metadata["token_endpoint"], form)
            updated = replace(
                session,
                access_token=str(tokens["access_token"]),
                refresh_token=tokens.get("refresh_token", session.refresh_token),
                expires_at=int(time.time())
                + max(1, int(tokens.get("expires_in", 60))),
            )
            self._store(updated)
        return updated

    def select_workspace(
        self, session: BffSession, workspace_id: str
    ) -> BffSession:
        if not workspace_id or len(workspace_id) > 128:
            raise ValueError("invalid workspace id")
        updated = replace(session, workspace_id=workspace_id)
        self._store(updated)
        return updated

    def logout(self, session_id: str | None) -> str | None:
        if not session_id:
            return None
        session = self.get_session_no_refresh(session_id)
        with self._connect() as db:
            db.execute(
                "DELETE FROM bff_sessions WHERE sid_hash=?",
                (self._hash(session_id),),
            )
        if session:
            endpoint = self._metadata.get("end_session_endpoint")
            if endpoint:
                params = {
                    "post_logout_redirect_uri": urlunsplit((
                        urlsplit(self.config.redirect_uri).scheme,
                        urlsplit(self.config.redirect_uri).netloc,
                        "/",
                        "",
                        "",
                    )),
                    "client_id": self.config.client_id,
                }
                return endpoint + "?" + urlencode(params)
        return None

    def get_session_no_refresh(self, session_id: str) -> BffSession | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM bff_sessions "
                "WHERE sid_hash=? AND expires_at>?",
                (self._hash(session_id), int(time.time())),
            ).fetchone()
        return BffSession(**json.loads(row[0])) if row else None
