from __future__ import annotations

from dataclasses import replace
from http.client import HTTPConnection
import json
import threading
from urllib.parse import urlencode

from apps.core.application.bff_auth import BffSession, OidcConfig
from packages.contracts.http_identity import (
    AuthenticatedPrincipal,
    AuthenticationUnavailable,
)
from packages.contracts.security import WorkspaceMembership, WorkspaceRole
import scripts.control_plane_readonly_runtime as runtime


class FakeOidcManager:
    def __init__(self) -> None:
        self.config = OidcConfig(
            issuer="https://identity.example.test/realms/nexus",
            client_id="nexus-control-plane",
            redirect_uri="https://app.example.test/auth/callback",
            session_db=":memory:",
            cookie_secure=True,
        )
        self.state = "synthetic-state"
        self.session = BffSession(
            session_id="fresh-opaque-session",
            access_token="server-only-access",
            refresh_token="server-only-refresh",
            id_token="server-only-id",
            issuer=self.config.issuer,
            subject="oidc-subject",
            expires_at=4_102_444_800,
            csrf_token="session-csrf",
        )
        self.active = False

    def begin_login(self, _return_path):
        return "https://identity.example.test/authorize", self.state

    def complete_login(self, code, state):
        assert code == "synthetic-code"
        assert state == self.state
        self.active = True
        return self.session, "/"

    def get_session(self, session_id):
        if self.active and session_id == self.session.session_id:
            return self.session
        return None

    def select_workspace(self, _session, workspace_id):
        self.session = replace(self.session, workspace_id=workspace_id)
        return self.session

    def logout(self, session_id):
        assert session_id == self.session.session_id
        self.active = False
        return "https://identity.example.test/logout"


def _start(monkeypatch, manager):
    class Verifier:
        def verify_authorization_header(self, _authorization):
            raise AssertionError(
                "BFF routes must not use browser bearer tokens"
            )

    monkeypatch.setattr(runtime, "_bff", lambda: manager)

    async def resolve(_workspace_id, _issuer, _subject):
        return AuthenticatedPrincipal("tenant-a", 70001)

    monkeypatch.setattr(runtime, "_resolve_oidc_principal", resolve)
    server = runtime.ControlPlaneHTTPServer(
        ("127.0.0.1", 0), runtime.ControlPlaneHandler,
        request_identity_verifier=Verifier(),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _call(server, method, path, *, cookie=None, csrf=None, body=None):
    connection = HTTPConnection(*server.server_address, timeout=3)
    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    if csrf:
        headers["X-CSRF-Token"] = csrf
    if body is not None:
        headers["Content-Type"] = "application/json"
    connection.request(
        method,
        path,
        body=json.dumps(body).encode() if body is not None else None,
        headers=headers,
    )
    response = connection.getresponse()
    payload = response.read()
    result = response.status, payload, response.getheaders()
    connection.close()
    return result


def test_login_state_cookie_session_cookie_and_secret_confinement(monkeypatch):
    manager = FakeOidcManager()
    server, _thread = _start(monkeypatch, manager)
    try:
        status, _body, headers = _call(server, "GET", "/auth/login")
        assert status == 302
        state_cookie = next(
            value for key, value in headers if key == "Set-Cookie"
        )
        assert "HttpOnly" in state_cookie and "Secure" in state_cookie
        status, _body, _headers = _call(
            server,
            "GET",
            "/auth/callback?"
            + urlencode({"code": "synthetic-code", "state": "wrong"}),
            cookie=state_cookie.split(";", 1)[0],
        )
        assert status == 401

        status, _body, headers = _call(
            server,
            "GET",
            "/auth/callback?"
            + urlencode({
                "code": "synthetic-code", "state": manager.state
            }),
            cookie=state_cookie.split(";", 1)[0],
        )
        assert status == 303
        session_cookie = next(
            value for key, value in headers
            if key == "Set-Cookie" and value.startswith("nexus_session=")
        )
        assert "HttpOnly" in session_cookie and "Secure" in session_cookie
        assert "fresh-opaque-session" in session_cookie

        status, body, _headers = _call(
            server, "GET", "/api/v2/auth/session",
            cookie=session_cookie.split(";", 1)[0],
        )
        assert status == 200
        response_text = body.decode()
        assert "server-only-access" not in response_text
        assert "server-only-refresh" not in response_text
        assert "server-only-id" not in response_text
    finally:
        server.shutdown()
        server.server_close()


def test_profile_role_is_scoped_to_active_server_membership(monkeypatch):
    manager = FakeOidcManager()
    manager.active = True
    manager.session = replace(manager.session, display_name="Verified User")
    memberships = {
        "tenant-a": WorkspaceMembership("tenant-a", 70001, WorkspaceRole.ADMIN),
        "tenant-b": WorkspaceMembership("tenant-b", 70001, WorkspaceRole.VIEWER),
    }

    async def membership(workspace_id, issuer, subject):
        assert issuer == manager.config.issuer and subject == manager.session.subject
        if workspace_id == "tenant-unavailable":
            raise AuthenticationUnavailable("membership database unavailable")
        return memberships.get(workspace_id)

    monkeypatch.setattr(runtime, "_resolve_oidc_membership", membership)
    server, _thread = _start(monkeypatch, manager)
    cookie = f"nexus_session={manager.session.session_id}"
    try:
        for workspace_id, expected_role in (
            (None, None),
            ("tenant-a", "ADMIN"),
            ("tenant-b", "VIEWER"),
            ("tenant-revoked", None),
            ("tenant-unavailable", None),
        ):
            manager.session = replace(manager.session, workspace_id=workspace_id)
            status, body, _headers = _call(
                server, "GET", "/api/v2/auth/session", cookie=cookie
            )
            assert status == 200
            assert json.loads(body) == {
                "authenticated": True,
                "subject": "oidc-subject",
                "displayName": "Verified User",
                "workspaceId": workspace_id,
                "workspaceRole": expected_role,
                "csrfToken": "session-csrf",
            }
    finally:
        server.shutdown()
        server.server_close()


def test_csrf_workspace_membership_and_logout(monkeypatch):
    manager = FakeOidcManager()
    manager.active = True
    server, _thread = _start(monkeypatch, manager)
    cookie = f"nexus_session={manager.session.session_id}"
    try:
        status, _body, _headers = _call(
            server, "POST", "/api/v2/auth/workspace", cookie=cookie,
            body={"workspaceId": "tenant-a"},
        )
        assert status == 403
        status, body, _headers = _call(
            server, "POST", "/api/v2/auth/workspace", cookie=cookie,
            csrf=manager.session.csrf_token,
            body={"workspaceId": "tenant-a"},
        )
        assert status == 200
        assert json.loads(body)["workspaceId"] == "tenant-a"
        status, _body, headers = _call(
            server, "POST", "/api/v2/auth/logout", cookie=cookie,
            csrf=manager.session.csrf_token, body={},
        )
        assert status == 303
        clear_cookie = next(
            value for key, value in headers
            if key == "Set-Cookie" and value.startswith("nexus_session=")
        )
        assert "Max-Age=0" in clear_cookie and "HttpOnly" in clear_cookie
        status, _body, _headers = _call(
            server, "GET", "/api/v2/auth/session", cookie=cookie,
        )
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()
