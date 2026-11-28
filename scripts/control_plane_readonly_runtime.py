"""Control Plane HTTP runtime backed by canonical V2 persistence."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from sqlalchemy.exc import SQLAlchemyError

from apps.core.application.http_identity import authorize_principal
from apps.core.application.bff_auth import (
    BffSession,
    OidcConfig,
    OidcSessionManager,
)
from apps.core.application.identity_binding_admin import (
    IdentityBindingAdminService,
)
from apps.core.application.oidc_jwks_verifier import OidcJwksIdentityVerifier
from apps.core.application.request_identity_verifier import (
    PyJWTRequestIdentityVerifier,
)
from packages.contracts.http_identity import (
    AuthenticatedPrincipal,
    AuthenticationError,
    AuthenticationUnavailable,
    VerifiedExternalIdentity,
)
from packages.contracts.security import Permission, WorkspaceMembership
from infra.persistence.repositories.platform_security import (
    PlatformSecurityRepository,
)
from infra.persistence.application.control_plane_workspace import (
    load_widget_availability,
)

from infra.persistence.application.control_plane_workspace import (
    WorkspaceCreateConflict,
    WorkspaceCreateInvalid,
    WorkspaceRestoreConflict,
    WorkspaceRestoreInvalid,
    WorkspaceRestoreNotFound,
    WorkspaceRestoreStateError,
    WorkspaceSaveConflict,
    WorkspaceSaveInvalid,
    WorkspaceSaveNotFound,
    WorkspaceSaveStateError,
    create_blank_workspace,
    restore_workspace_layout,
    save_existing_workspace,
    WorkspaceTemplateCreateConflict,
    WorkspaceTemplateCreateInvalid,
    WorkspaceTemplateCreateNotFound,
    WorkspaceTemplateCreateStateError,
    create_workspace_from_curated_template,
    list_curated_workspace_templates,
)
from infra.persistence.application.control_plane_workspace import (
    WorkspaceContextInvalid,
    WorkspaceContextNotFound,
    WorkspaceContextStateError,
    publish_workspace_context,
)
from infra.persistence.repositories.control_plane import ControlPlaneRepository
from infra.persistence.repositories.control_plane_read import (
    ControlPlaneReadRepository,
)
from infra.persistence.session import (
    create_persistence_engine,
    create_session_factory,
)

WEB_ROOT = Path(__file__).resolve().parents[1] / "apps" / "web"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18082
_PUBLIC_STATIC_ASSETS = frozenset({
    "index.html",
    "compiled/api.js",
    "compiled/app.js",
    "compiled/contracts.js",
    "compiled/i18n.js",
    "compiled/auth.js",
    "compiled/presentation_runtime.js",
})

_READ_ROUTES = frozenset({
    "/api/v2/control-plane/overview",
    "/api/v2/control-plane/workspaces",
    "/api/v2/control-plane/workspace-templates",
    "/api/v2/control-plane/widget-availability",
})
_WRITE_ROUTES = frozenset({
    "/api/v2/control-plane/workspaces",
    "/api/v2/control-plane/workspaces/from-template",
    "/api/v2/control-plane/workspaces/restore",
    "/api/v2/control-plane/workspaces/save",
    "/api/v2/control-plane/context",
})


RequestVerifier = PyJWTRequestIdentityVerifier | OidcJwksIdentityVerifier

_bff_manager: OidcSessionManager | None = None
_bff_lock = __import__("threading").Lock()


def _bff() -> OidcSessionManager:
    global _bff_manager
    with _bff_lock:
        if _bff_manager is None:
            _bff_manager = OidcSessionManager(OidcConfig(
                issuer=_required_env("NEXUS_OIDC_ISSUER"),
                client_id=_required_env("NEXUS_OIDC_CLIENT_ID"),
                redirect_uri=_required_env("NEXUS_BFF_REDIRECT_URI"),
                session_db=_required_env("NEXUS_BFF_SESSION_DB"),
                client_secret=(
                    os.environ.get("NEXUS_OIDC_CLIENT_SECRET") or None
                ),
                cookie_secure=(
                    os.environ.get("NEXUS_BFF_COOKIE_SECURE", "true")
                    .lower() != "false"
                ),
            ))
        return _bff_manager


def _cookie_value(header: str | None, name: str) -> str | None:
    if header:
        for item in header.split(";"):
            key, separator, value = item.strip().partition("=")
            if separator and key == name:
                return value
    return None


def _request_identity_verifier() -> RequestVerifier:
    oidc_names = (
        "NEXUS_OIDC_ISSUER",
        "NEXUS_OIDC_AUDIENCE",
        "NEXUS_OIDC_JWKS_URI",
    )
    configured_oidc = [
        bool(os.environ.get(name, "").strip()) for name in oidc_names
    ]
    if any(configured_oidc):
        if not all(configured_oidc):
            raise AuthenticationUnavailable(
                "OIDC verifier configuration is incomplete"
            )
        return OidcJwksIdentityVerifier(
            issuer=_required_env(oidc_names[0]),
            audience=_required_env(oidc_names[1]),
            jwks_uri=_required_env(oidc_names[2]),
        )
    key_path = _required_env("NEXUS_CONTROL_PLANE_JWT_PUBLIC_KEY_FILE")
    issuer = _required_env("NEXUS_CONTROL_PLANE_JWT_ISSUER")
    audience = _required_env("NEXUS_CONTROL_PLANE_JWT_AUDIENCE")
    try:
        key = Path(key_path).read_bytes()
        public_key = load_pem_public_key(key)
        if not isinstance(public_key, RSAPublicKey):
            raise ValueError("JWT verification key must be RSA public key")
    except (OSError, ValueError, TypeError) as exc:
        raise AuthenticationUnavailable(
            "JWT verification configuration is unavailable"
        ) from exc
    return PyJWTRequestIdentityVerifier(
        verification_key=key,
        algorithms=("RS256",),
        issuer=issuer,
        audience=audience,
    )


async def _authorize_request(
    principal: AuthenticatedPrincipal,
    permission: Permission,
) -> bool:
    database_url = _required_env("NEXUS_V2_DATABASE_URL")
    engine = create_persistence_engine(database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            membership = await PlatformSecurityRepository(
                session
            ).get_membership(
                workspace_id=principal.workspace_id,
                user_id=principal.user_id,
            )
            decision = authorize_principal(
                principal=principal,
                membership=membership,
                permission=permission,
            )
            return decision.granted
    finally:
        await engine.dispose()


async def _resolve_oidc_principal(
    workspace_id: str, issuer: str, subject: str
) -> AuthenticatedPrincipal | None:
    """Resolve verified iss/sub through active tenant membership."""
    membership = await _resolve_oidc_membership(workspace_id, issuer, subject)
    if membership is None:
        return None
    return AuthenticatedPrincipal(
        workspace_id=membership.workspace_id, user_id=membership.user_id
    )


async def _resolve_oidc_membership(
    workspace_id: str, issuer: str, subject: str
) -> WorkspaceMembership | None:
    database_url = _required_env("NEXUS_V2_DATABASE_URL")
    engine = create_persistence_engine(database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            return await IdentityBindingAdminService(session).resolve_membership(
                workspace_id=workspace_id, issuer=issuer, subject=subject
            )
    except Exception as exc:
        raise AuthenticationUnavailable(
            "identity binding service is unavailable"
        ) from exc
    finally:
        await engine.dispose()


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def _json_default(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


async def _load_overview(principal: AuthenticatedPrincipal) -> dict[str, Any]:
    database_url = _required_env("NEXUS_V2_DATABASE_URL")
    workspace_id = principal.workspace_id
    user_id = principal.user_id

    engine = create_persistence_engine(database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            value = await ControlPlaneReadRepository(session).overview(
                workspace_id=workspace_id,
                user_id=user_id,
            )
            return asdict(value)
    finally:
        await engine.dispose()


def _workspace_projection(workspace: Any, layout: Any) -> dict[str, Any]:
    widgets: list[dict[str, Any]] = []

    for item in layout.widgets:
        placement = item.placement
        widgets.append(
            {
                "id": placement.instance_id,
                "key": placement.widget_key,
                "widgetVersion": placement.widget_version,
                "column": placement.column,
                "row": placement.row,
                "width": placement.size.columns,
                "height": placement.size.rows,
                "contextGroup": placement.context_group,
                "settingsJson": item.settings_json,
            }
        )

    return {
        "id": workspace.user_workspace_id,
        "name": workspace.name,
        "locale": workspace.locale.value,
        "theme": workspace.theme.value,
        "activeLayoutVersion": workspace.active_layout_version,
        "widgets": widgets,
    }


async def _load_workspaces(
    principal: AuthenticatedPrincipal,
) -> list[dict[str, Any]]:
    database_url = _required_env("NEXUS_V2_DATABASE_URL")
    tenant_workspace_id = principal.workspace_id
    user_id = principal.user_id

    engine = create_persistence_engine(database_url)
    factory = create_session_factory(engine)

    try:
        async with factory() as session:
            repository = ControlPlaneRepository(session)

            workspaces = await repository.list_user_workspaces(
                tenant_workspace_id=tenant_workspace_id,
                user_id=user_id,
            )

            result: list[dict[str, Any]] = []

            for workspace in workspaces:
                layout = await repository.get_layout(
                    tenant_workspace_id=tenant_workspace_id,
                    user_id=user_id,
                    user_workspace_id=workspace.user_workspace_id,
                    version=workspace.active_layout_version,
                )

                if layout is None:
                    raise RuntimeError(
                        "active workspace layout unavailable"
                    )

                result.append(_workspace_projection(workspace, layout))

            return result
    finally:
        await engine.dispose()


async def _create_blank_workspace_payload(
    payload: object,
    principal: AuthenticatedPrincipal,
) -> dict[str, Any]:
    database_url = _required_env(
        "NEXUS_V2_DATABASE_URL"
    )

    tenant_workspace_id = principal.workspace_id
    user_id = principal.user_id

    engine = create_persistence_engine(
        database_url
    )

    factory = create_session_factory(
        engine
    )

    try:
        workspace, layout = (
            await create_blank_workspace(
                session_factory=factory,
                tenant_workspace_id=(
                    tenant_workspace_id
                ),
                user_id=user_id,
                payload=payload,
                created_at=datetime.now(UTC),
            )
        )

        return _workspace_projection(
            workspace,
            layout,
        )

    finally:
        await engine.dispose()


async def _restore_workspace_payload(
    payload: object,
    principal: AuthenticatedPrincipal,
) -> dict[str, Any]:
    database_url = _required_env(
        "NEXUS_V2_DATABASE_URL"
    )

    tenant_workspace_id = principal.workspace_id
    user_id = principal.user_id

    engine = create_persistence_engine(
        database_url
    )

    factory = create_session_factory(
        engine
    )

    try:
        workspace, layout = (
            await restore_workspace_layout(
                session_factory=factory,
                tenant_workspace_id=(
                    tenant_workspace_id
                ),
                user_id=user_id,
                payload=payload,
                created_at=datetime.now(UTC),
            )
        )

        return _workspace_projection(
            workspace,
            layout,
        )

    finally:
        await engine.dispose()


def _workspace_template_projection(
    template: Any,
) -> dict[str, Any]:
    return {
        "key": template.template_key,
        "version": template.version,
        "titleKey": template.title_key,
        "widgetCount": len(
            template.widgets
        ),
    }


async def _workspace_templates_payload(
    principal: AuthenticatedPrincipal,
) -> list[dict[str, Any]]:
    now = datetime.now(UTC)

    return [
        _workspace_template_projection(
            template
        )
        for template in (
            list_curated_workspace_templates(
                created_at=now
            )
        )
    ]


async def _create_workspace_from_template_payload(
    payload: object,
    principal: AuthenticatedPrincipal,
) -> dict[str, Any]:
    database_url = _required_env(
        "NEXUS_V2_DATABASE_URL"
    )

    tenant_workspace_id = principal.workspace_id
    user_id = principal.user_id

    engine = create_persistence_engine(
        database_url
    )

    factory = create_session_factory(
        engine
    )

    try:
        workspace, layout, _template = (
            await create_workspace_from_curated_template(
                session_factory=factory,
                tenant_workspace_id=(
                    tenant_workspace_id
                ),
                user_id=user_id,
                payload=payload,
                created_at=datetime.now(UTC),
            )
        )

        return _workspace_projection(
            workspace,
            layout,
        )

    finally:
        await engine.dispose()


async def _save_workspace_payload(
    payload: object,
    principal: AuthenticatedPrincipal,
) -> dict[str, Any]:
    database_url = _required_env(
        "NEXUS_V2_DATABASE_URL"
    )
    tenant_workspace_id = principal.workspace_id
    user_id = principal.user_id

    engine = create_persistence_engine(
        database_url
    )
    factory = create_session_factory(engine)

    try:
        workspace, layout = (
            await save_existing_workspace(
                session_factory=factory,
                tenant_workspace_id=tenant_workspace_id,
                user_id=user_id,
                payload=payload,
                created_at=datetime.now(UTC),
            )
        )

        return _workspace_projection(
            workspace,
            layout,
        )
    finally:
        await engine.dispose()


async def _publish_context_payload(
    payload: object,
    principal: AuthenticatedPrincipal,
) -> tuple[dict[str, object], ...]:
    database_url = _required_env(
        "NEXUS_V2_DATABASE_URL"
    )

    tenant_workspace_id = principal.workspace_id
    user_id = principal.user_id

    engine = create_persistence_engine(
        database_url
    )

    factory = create_session_factory(
        engine
    )

    try:
        return await publish_workspace_context(
            session_factory=factory,
            tenant_workspace_id=tenant_workspace_id,
            user_id=user_id,
            payload=payload,
        )
    finally:
        await engine.dispose()


async def _load_widget_availability_payload(
    principal: AuthenticatedPrincipal,
) -> dict[str, object]:
    database_url = _required_env(
        "NEXUS_V2_DATABASE_URL"
    )

    tenant_workspace_id = principal.workspace_id
    user_id = principal.user_id

    engine = create_persistence_engine(
        database_url
    )

    factory = create_session_factory(
        engine
    )

    try:
        return await load_widget_availability(
            session_factory=factory,
            tenant_workspace_id=(
                tenant_workspace_id
            ),
            user_id=user_id,
            now=datetime.now(UTC),
        )
    finally:
        await engine.dispose()


class ControlPlaneHTTPServer(ThreadingHTTPServer):
    """HTTP server that owns one verifier for its entire lifetime."""

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        *,
        request_identity_verifier: RequestVerifier | None = None,
    ) -> None:
        self._request_identity_verifier = (
            request_identity_verifier or _request_identity_verifier()
        )
        super().__init__(server_address, RequestHandlerClass)

    @property
    def request_identity_verifier(self) -> RequestVerifier:
        return self._request_identity_verifier


class ControlPlaneHandler(BaseHTTPRequestHandler):
    server_version = "NEXUS-V2-Control-Plane"

    def _bff_session(
        self, *, require_csrf: bool = False, require_workspace: bool = True
    ) -> BffSession | None:
        try:
            session = _bff().get_session(
                _cookie_value(self.headers.get("Cookie"), "nexus_session")
            )
        except Exception:
            if self.command in {"POST", "PUT", "PATCH"}:
                self._discard_rejected_request_body()
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {
                "code": "AUTHENTICATION_UNAVAILABLE",
                "message": "authentication service unavailable",
            })
            return None
        if session is None:
            if self.command in {"POST", "PUT", "PATCH"}:
                self._discard_rejected_request_body()
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {
                    "code": "UNAUTHENTICATED",
                    "message": "authentication required",
                },
            )
            return None
        if require_csrf and not __import__("hmac").compare_digest(
            self.headers.get("X-CSRF-Token", ""), session.csrf_token
        ):
            self._discard_rejected_request_body()
            self._json(
                HTTPStatus.FORBIDDEN,
                {
                    "code": "CSRF_REJECTED",
                    "message": "request verification failed",
                },
            )
            return None
        if require_workspace and not session.workspace_id:
            if self.command in {"POST", "PUT", "PATCH"}:
                self._discard_rejected_request_body()
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "code": "WORKSPACE_REQUIRED",
                    "message": "select a workspace",
                },
            )
            return None
        if self.headers.get("Authorization"):
            self.headers.replace_header(
                "Authorization", f"Bearer {session.access_token}"
            )
        else:
            self.headers.add_header(
                "Authorization", f"Bearer {session.access_token}"
            )
        if session.workspace_id:
            if self.headers.get("X-Nexus-Workspace"):
                self.headers.replace_header(
                    "X-Nexus-Workspace", session.workspace_id
                )
            else:
                self.headers.add_header(
                    "X-Nexus-Workspace", session.workspace_id
                )
        return session

    def _auth_route(self, method: str) -> bool:
        path = urlsplit(self.path)
        try:
            if method == "GET" and path.path == "/auth/login":
                manager = _bff()
                target, state = manager.begin_login("/")
                cookie = (
                    f"nexus_oidc_state={state}; Path=/auth/callback; "
                    "Max-Age=600; HttpOnly; SameSite=Lax"
                )
                if manager.config.cookie_secure:
                    cookie += "; Secure"
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", target)
                self.send_header("Set-Cookie", cookie)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return True
            if method == "GET" and path.path == "/auth/callback":
                from urllib.parse import parse_qs
                manager = _bff()
                query = parse_qs(path.query)
                state = query.get("state", [""])[0]
                browser_state = _cookie_value(
                    self.headers.get("Cookie"), "nexus_oidc_state"
                )
                if not browser_state or not __import__("hmac").compare_digest(
                    state, browser_state
                ):
                    raise AuthenticationError("OIDC state binding failed")
                callback_session, return_path = manager.complete_login(
                    query.get("code", [""])[0], state
                )
                cookie = (
                    f"nexus_session={callback_session.session_id}; Path=/; "
                    f"Max-Age={manager.config.session_ttl_seconds}; "
                    "HttpOnly; SameSite=Lax"
                )
                if manager.config.cookie_secure:
                    cookie += "; Secure"
                self.send_response(HTTPStatus.SEE_OTHER)
                self.send_header("Location", return_path)
                self.send_header("Set-Cookie", cookie)
                self.send_header(
                    "Set-Cookie",
                    "nexus_oidc_state=; Path=/auth/callback; Max-Age=0; "
                    "HttpOnly; SameSite=Lax",
                )
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return True
            if method == "GET" and path.path == "/api/v2/auth/session":
                session = _bff().get_session(
                    _cookie_value(self.headers.get("Cookie"), "nexus_session")
                )
                if not session:
                    self._json(
                        HTTPStatus.UNAUTHORIZED,
                        {
                            "code": "UNAUTHENTICATED",
                            "message": "authentication required",
                        },
                    )
                else:
                    membership = None
                    if session.workspace_id:
                        try:
                            membership = asyncio.run(
                                _resolve_oidc_membership(
                                    session.workspace_id,
                                    session.issuer,
                                    session.subject,
                                )
                            )
                        except (RuntimeError, ValueError, SQLAlchemyError):
                            # Keep the login session usable while membership is unavailable.
                            pass
                    self._json(
                        HTTPStatus.OK,
                        {
                            "authenticated": True,
                            "subject": session.subject,
                            "displayName": session.display_name or session.subject,
                            "workspaceId": session.workspace_id,
                            "workspaceRole": membership.role if membership else None,
                            "csrfToken": session.csrf_token,
                        },
                    )
                return True
            if method == "POST" and path.path == "/api/v2/auth/workspace":
                session = self._bff_session(
                    require_csrf=True, require_workspace=False
                )
                if session:
                    body = self._read_json_body()
                    selected = body.get("workspaceId")
                    try:
                        workspace_id = str(selected)
                        principal = asyncio.run(
                            _resolve_oidc_principal(
                                workspace_id, session.issuer, session.subject
                            )
                        )
                    except (TypeError, ValueError):
                        self._json(
                            HTTPStatus.BAD_REQUEST,
                            {
                                "code": "INVALID_WORKSPACE",
                                "message": "workspace selection is invalid",
                            },
                        )
                    except Exception:
                        self._json(
                            HTTPStatus.SERVICE_UNAVAILABLE,
                            {
                                "code": "AUTHORIZATION_UNAVAILABLE",
                                "message": (
                                    "workspace authorization unavailable"
                                ),
                            },
                        )
                    else:
                        if principal is None:
                            self._json(
                                HTTPStatus.FORBIDDEN,
                                {
                                    "code": "FORBIDDEN",
                                    "message": "workspace access denied",
                                },
                            )
                        else:
                            updated = _bff().select_workspace(
                                session, workspace_id
                            )
                            self._json(
                                HTTPStatus.OK,
                                {
                                    "workspaceId": updated.workspace_id,
                                    "csrfToken": updated.csrf_token,
                                },
                            )
                return True
            if method == "POST" and path.path == "/api/v2/auth/logout":
                session = self._bff_session(
                    require_csrf=True, require_workspace=False
                )
                if session:
                    manager = _bff()
                    logout_url = manager.logout(session.session_id)
                    wants_json = "application/json" in self.headers.get(
                        "Accept", ""
                    ).lower()
                    payload = (
                        json.dumps({"logoutUrl": logout_url}).encode("utf-8")
                        if wants_json else b""
                    )
                    self.send_response(
                        HTTPStatus.OK if wants_json else (
                            HTTPStatus.SEE_OTHER
                            if logout_url else HTTPStatus.NO_CONTENT
                        )
                    )
                    if wants_json:
                        self.send_header("Content-Type", "application/json")
                    elif logout_url:
                        self.send_header("Location", logout_url)
                    cookie = (
                        "nexus_session=; Path=/; Max-Age=0; HttpOnly; "
                        "SameSite=Lax"
                    )
                    if manager.config.cookie_secure:
                        cookie += "; Secure"
                    self.send_header("Set-Cookie", cookie)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    if payload:
                        self.wfile.write(payload)
                return True
        except AuthenticationError:
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {
                    "code": "UNAUTHENTICATED",
                    "message": "authentication failed",
                },
            )
            return True
        except Exception:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": "AUTHENTICATION_UNAVAILABLE",
                    "message": "authentication service unavailable",
                },
            )
            return True
        return False

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if self._auth_route("POST"):
            return
        if path.startswith("/api/") and (
            _cookie_value(self.headers.get("Cookie"), "nexus_session")
            or os.environ.get("NEXUS_OIDC_CLIENT_ID")
        ):
            if self._bff_session(require_csrf=True) is None:
                self._discard_rejected_request_body()
                return
        if path not in _WRITE_ROUTES:
            known_read_path = path in _READ_ROUTES
            self._json(
                HTTPStatus.METHOD_NOT_ALLOWED
                if known_read_path
                else HTTPStatus.NOT_FOUND,
                {
                    "code": (
                        "METHOD_NOT_ALLOWED"
                        if known_read_path
                        else "NOT_FOUND"
                    ),
                    "message": (
                        "method not allowed"
                        if known_read_path
                        else "endpoint not found"
                    ),
                },
            )
            return
        principal = self._authenticate(Permission.SETTINGS_WRITE)
        if principal is None:
            return

        if path == "/api/v2/control-plane/context":
            self._publish_context(principal)
            return

        if path == "/api/v2/control-plane/workspaces/from-template":
            self._create_workspace_from_template(principal)
            return

        if path == "/api/v2/control-plane/workspaces":
            self._create_workspace(principal)
            return

        if path == "/api/v2/control-plane/workspaces/restore":
            self._restore_workspace(principal)
            return

        if (
            path
            == "/api/v2/control-plane/workspaces/save"
        ):
            self._save_workspace(principal)
            return

    def _authenticate(
        self,
        permission: Permission,
    ) -> AuthenticatedPrincipal | None:
        try:
            identity = (
                cast(
                    ControlPlaneHTTPServer, self.server
                ).request_identity_verifier.verify_authorization_header(
                    self.headers.get("Authorization")
                )
            )
            if isinstance(identity, VerifiedExternalIdentity):
                selected_workspace = self.headers.get(
                    "X-Nexus-Workspace", ""
                ).strip()
                if not selected_workspace:
                    raise AuthenticationError(
                        "workspace selection is required"
                    )
                principal = asyncio.run(
                    _resolve_oidc_principal(
                        selected_workspace,
                        identity.issuer,
                        identity.subject,
                    )
                )
                if principal is None:
                    raise AuthenticationError(
                        "identity has no active workspace membership"
                    )
            else:
                principal = identity
        except AuthenticationError:
            self._discard_rejected_request_body()
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {
                    "code": "UNAUTHENTICATED",
                    "message": "authentication required",
                },
            )
            return None
        except AuthenticationUnavailable:
            self._discard_rejected_request_body()
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": "AUTHENTICATION_UNAVAILABLE",
                    "message": "authentication service unavailable",
                },
            )
            return None
        except RuntimeError:
            self._discard_rejected_request_body()
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": "AUTHENTICATION_UNAVAILABLE",
                    "message": "authentication service unavailable",
                },
            )
            return None
        try:
            granted = asyncio.run(_authorize_request(principal, permission))
        except Exception:
            self._discard_rejected_request_body()
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": "AUTHORIZATION_UNAVAILABLE",
                    "message": "authorization service unavailable",
                },
            )
            return None
        if not granted:
            self._discard_rejected_request_body()
            self._json(
                HTTPStatus.FORBIDDEN,
                {"code": "FORBIDDEN", "message": "permission denied"},
            )
            return None
        return principal

    def _discard_rejected_request_body(self) -> None:
        """Drain a bounded rejected body so the client can read the status."""
        raw_length = self.headers.get("content-length", "").strip()
        try:
            length = int(raw_length)
        except ValueError:
            return
        if length <= 0 or length > 1_000_000:
            return
        previous_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(1.0)
            self.rfile.read(length)
        except OSError:
            return
        finally:
            self.connection.settimeout(previous_timeout)

    def _publish_context(self, principal: AuthenticatedPrincipal) -> None:
        try:
            request = self._read_json_body()

        except (
            UnicodeDecodeError,
            ValueError,
            json.JSONDecodeError,
        ):
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": "INVALID_REQUEST",
                    "message": (
                        "invalid context request"
                    ),
                },
            )
            return

        try:
            deliveries = asyncio.run(
                _publish_context_payload(
                    request, principal
                )
            )

        except WorkspaceContextInvalid:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": "INVALID_CONTEXT_UPDATE",
                    "message": (
                        "context update is invalid"
                    ),
                },
            )
            return

        except WorkspaceContextNotFound:
            self._json(
                HTTPStatus.NOT_FOUND,
                {
                    "code": "WORKSPACE_NOT_FOUND",
                    "message": "workspace unavailable",
                },
            )
            return

        except WorkspaceContextStateError:
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "code": "WORKSPACE_STATE_CONFLICT",
                    "message": (
                        "active workspace layout "
                        "is unavailable"
                    ),
                },
            )
            return

        except (
            RuntimeError,
            ValueError,
        ):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": "CONTROL_PLANE_UNAVAILABLE",
                    "message": (
                        "context service unavailable"
                    ),
                },
            )
            return

        self._json(
            HTTPStatus.OK,
            {
                "deliveries": list(
                    deliveries
                )
            },
        )

    def _widget_availability(self, principal: AuthenticatedPrincipal) -> None:
        try:
            payload = asyncio.run(
                _load_widget_availability_payload(principal)
            )

        except (
            RuntimeError,
            ValueError,
        ):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "CONTROL_PLANE_UNAVAILABLE"
                    ),
                    "message": (
                        "widget availability "
                        "service unavailable"
                    ),
                },
            )
            return

        self._json(
            HTTPStatus.OK,
            payload,
        )

    def do_GET(self) -> None:
        path = urlsplit(self.path).path

        if self._auth_route("GET"):
            return
        if (
            path in _READ_ROUTES
            and (
                _cookie_value(self.headers.get("Cookie"), "nexus_session")
                or os.environ.get("NEXUS_OIDC_CLIENT_ID")
            )
            and self._bff_session() is None
        ):
            return

        if path == "/health":
            self._json(
                HTTPStatus.OK,
                {
                    "service": "nexus-v2-control-plane",
                    "status": "healthy",
                    "authority": "PRESENTATION_WRITE_ONLY",
                    "production_authority": False,
                },
            )
            return

        if path in _READ_ROUTES:
            principal = self._authenticate(Permission.WORKSPACE_READ)
            if principal is None:
                return
        elif path.startswith("/api/"):
            known_path = path in _WRITE_ROUTES
            self._json(
                (
                    HTTPStatus.METHOD_NOT_ALLOWED
                    if known_path
                    else HTTPStatus.NOT_FOUND
                ),
                {
                    "code": (
                        "METHOD_NOT_ALLOWED"
                        if known_path
                        else "NOT_FOUND"
                    ),
                    "message": (
                        "method not allowed"
                        if known_path
                        else "endpoint not found"
                    ),
                },
            )
            return
        else:
            self._static(path)
            return

        if path == "/api/v2/control-plane/workspace-templates":
            self._workspace_templates(principal)
            return
        if path == "/api/v2/control-plane/widget-availability":
            self._widget_availability(principal)
            return

        if path == "/api/v2/control-plane/overview":
            self._overview(principal)
            return
        if path == "/api/v2/control-plane/workspaces":
            self._workspaces(principal)
            return

    def _read_json_body(
        self,
    ) -> dict[str, Any]:
        raw_length = self.headers.get(
            "content-length",
            "",
        ).strip()

        if not raw_length:
            raise ValueError(
                "content-length is required"
            )

        length = int(raw_length)

        if length < 1 or length > 1_000_000:
            raise ValueError(
                "invalid request size"
            )

        raw = self.rfile.read(length)

        value = json.loads(
            raw.decode("utf-8")
        )

        if not isinstance(value, dict):
            raise ValueError(
                "JSON body must be an object"
            )

        return value

    def _workspace_templates(self, principal: AuthenticatedPrincipal) -> None:
        try:
            payload = asyncio.run(
                _workspace_templates_payload(principal)
            )

        except (
            WorkspaceTemplateCreateStateError,
            RuntimeError,
            ValueError,
        ):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "WORKSPACE_TEMPLATE_UNAVAILABLE"
                    ),
                    "message": (
                        "workspace template catalog "
                        "unavailable"
                    ),
                },
            )
            return

        self._json(
            HTTPStatus.OK,
            payload,
        )

    def _create_workspace_from_template(
        self,
        principal: AuthenticatedPrincipal,
    ) -> None:
        try:
            request = self._read_json_body()

        except (
            UnicodeDecodeError,
            ValueError,
            json.JSONDecodeError,
        ):
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": "INVALID_REQUEST",
                    "message": (
                        "invalid template workspace "
                        "create request"
                    ),
                },
            )
            return

        try:
            payload = asyncio.run(
                _create_workspace_from_template_payload(
                    request, principal
                )
            )

        except WorkspaceTemplateCreateInvalid:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": (
                        "INVALID_WORKSPACE_TEMPLATE_CREATE"
                    ),
                    "message": (
                        "template workspace create "
                        "request is invalid"
                    ),
                },
            )
            return

        except WorkspaceTemplateCreateNotFound:
            self._json(
                HTTPStatus.NOT_FOUND,
                {
                    "code": (
                        "WORKSPACE_TEMPLATE_NOT_FOUND"
                    ),
                    "message": (
                        "curated workspace template "
                        "unavailable"
                    ),
                },
            )
            return

        except WorkspaceTemplateCreateConflict:
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "code": (
                        "WORKSPACE_CREATE_CONFLICT"
                    ),
                    "message": (
                        "workspace identity conflict"
                    ),
                },
            )
            return

        except WorkspaceTemplateCreateStateError:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "WORKSPACE_TEMPLATE_STATE_UNAVAILABLE"
                    ),
                    "message": (
                        "workspace template state "
                        "unavailable"
                    ),
                },
            )
            return

        except (
            RuntimeError,
            ValueError,
        ):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "CONTROL_PLANE_UNAVAILABLE"
                    ),
                    "message": (
                        "template workspace creation "
                        "unavailable"
                    ),
                },
            )
            return

        self._json(
            HTTPStatus.CREATED,
            payload,
        )

    def _create_workspace(self, principal: AuthenticatedPrincipal) -> None:
        try:
            request = self._read_json_body()

        except (
            UnicodeDecodeError,
            ValueError,
            json.JSONDecodeError,
        ):
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": "INVALID_REQUEST",
                    "message": (
                        "invalid workspace "
                        "create request"
                    ),
                },
            )
            return

        try:
            payload = asyncio.run(
                _create_blank_workspace_payload(
                    request, principal
                )
            )

        except WorkspaceCreateInvalid:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": (
                        "INVALID_WORKSPACE_CREATE"
                    ),
                    "message": (
                        "workspace create "
                        "request is invalid"
                    ),
                },
            )
            return

        except WorkspaceCreateConflict:
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "code": (
                        "WORKSPACE_CREATE_CONFLICT"
                    ),
                    "message": (
                        "workspace identity conflict"
                    ),
                },
            )
            return

        except (RuntimeError, ValueError, SQLAlchemyError):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "CONTROL_PLANE_UNAVAILABLE"
                    ),
                    "message": (
                        "workspace creation "
                        "unavailable"
                    ),
                },
            )
            return

        self._json(
            HTTPStatus.CREATED,
            payload,
        )

    def _restore_workspace(self, principal: AuthenticatedPrincipal) -> None:
        try:
            request = self._read_json_body()

        except (
            UnicodeDecodeError,
            ValueError,
            json.JSONDecodeError,
        ):
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": "INVALID_REQUEST",
                    "message": (
                        "invalid workspace "
                        "restore request"
                    ),
                },
            )
            return

        try:
            payload = asyncio.run(
                _restore_workspace_payload(
                    request, principal
                )
            )

        except WorkspaceRestoreInvalid:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": (
                        "INVALID_WORKSPACE_RESTORE"
                    ),
                    "message": (
                        "workspace restore "
                        "request is invalid"
                    ),
                },
            )
            return

        except WorkspaceRestoreNotFound:
            self._json(
                HTTPStatus.NOT_FOUND,
                {
                    "code": (
                        "WORKSPACE_RESTORE_NOT_FOUND"
                    ),
                    "message": (
                        "workspace or restore "
                        "target unavailable"
                    ),
                },
            )
            return

        except WorkspaceRestoreConflict:
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "code": (
                        "WORKSPACE_VERSION_CONFLICT"
                    ),
                    "message": (
                        "workspace version changed"
                    ),
                },
            )
            return

        except WorkspaceRestoreStateError:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "WORKSPACE_STATE_UNAVAILABLE"
                    ),
                    "message": (
                        "workspace state unavailable"
                    ),
                },
            )
            return

        except (RuntimeError, ValueError, SQLAlchemyError):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "CONTROL_PLANE_UNAVAILABLE"
                    ),
                    "message": (
                        "workspace restore unavailable"
                    ),
                },
            )
            return

        self._json(
            HTTPStatus.OK,
            payload,
        )

    def _save_workspace(self, principal: AuthenticatedPrincipal) -> None:
        try:
            request = self._read_json_body()
        except (
            UnicodeDecodeError,
            ValueError,
            json.JSONDecodeError,
        ):
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": "INVALID_REQUEST",
                    "message": (
                        "invalid workspace save request"
                    ),
                },
            )
            return

        try:
            payload = asyncio.run(
                _save_workspace_payload(request, principal)
            )

        except WorkspaceSaveInvalid:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "code": (
                        "INVALID_WORKSPACE_LAYOUT"
                    ),
                    "message": (
                        "workspace layout is invalid"
                    ),
                },
            )
            return

        except WorkspaceSaveNotFound:
            self._json(
                HTTPStatus.NOT_FOUND,
                {
                    "code": "WORKSPACE_NOT_FOUND",
                    "message": (
                        "workspace unavailable"
                    ),
                },
            )
            return

        except WorkspaceSaveConflict:
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "code": (
                        "WORKSPACE_VERSION_CONFLICT"
                    ),
                    "message": (
                        "workspace version changed"
                    ),
                },
            )
            return

        except WorkspaceSaveStateError:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "WORKSPACE_STATE_UNAVAILABLE"
                    ),
                    "message": (
                        "workspace state unavailable"
                    ),
                },
            )
            return

        except (RuntimeError, ValueError, SQLAlchemyError):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": (
                        "CONTROL_PLANE_UNAVAILABLE"
                    ),
                    "message": (
                        "workspace persistence unavailable"
                    ),
                },
            )
            return

        self._json(
            HTTPStatus.OK,
            payload,
        )

    def _workspaces(self, principal: AuthenticatedPrincipal) -> None:
        try:
            payload = asyncio.run(_load_workspaces(principal))
        except PermissionError:
            self._json(
                HTTPStatus.FORBIDDEN,
                {"code": "FORBIDDEN", "message": "workspace access denied"},
            )
            return
        except (RuntimeError, ValueError, SQLAlchemyError):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": "CONTROL_PLANE_UNAVAILABLE",
                    "message": "workspace read model unavailable",
                },
            )
            return

        self._json(HTTPStatus.OK, payload)

    def _overview(self, principal: AuthenticatedPrincipal) -> None:
        try:
            payload = asyncio.run(_load_overview(principal))
        except PermissionError:
            self._json(
                HTTPStatus.FORBIDDEN,
                {"code": "FORBIDDEN", "message": "workspace access denied"},
            )
            return
        except (RuntimeError, ValueError, SQLAlchemyError):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "code": "CONTROL_PLANE_UNAVAILABLE",
                    "message": "read model unavailable",
                },
            )
            return
        self._json(HTTPStatus.OK, payload)

    def _static(self, path: str) -> None:
        relative = "index.html" if path in ("", "/") else path.lstrip("/")
        if relative not in _PUBLIC_STATIC_ASSETS:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"code": "NOT_FOUND", "message": "not found"},
            )
            return
        candidate = (WEB_ROOT / relative).resolve()
        try:
            candidate.relative_to(WEB_ROOT.resolve())
        except ValueError:
            self._json(
                HTTPStatus.NOT_FOUND,
                {"code": "NOT_FOUND", "message": "not found"},
            )
            return
        if not candidate.is_file():
            self._json(
                HTTPStatus.NOT_FOUND,
                {"code": "NOT_FOUND", "message": "not found"},
            )
            return
        payload = candidate.read_bytes()
        content_type = (
            mimetypes.guess_type(candidate.name)[0]
            or "application/octet-stream"
        )
        self.send_response(HTTPStatus.OK)
        self.send_header("content-type", content_type)
        self.send_header("cache-control", "no-store")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, status: HTTPStatus, value: object) -> None:
        payload = json.dumps(
            value,
            default=_json_default,
            sort_keys=True,
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("cache-control", "no-store")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> int:
    _required_env("NEXUS_V2_DATABASE_URL")
    verifier = _request_identity_verifier()
    host = os.environ.get("NEXUS_CONTROL_PLANE_HOST", DEFAULT_HOST)
    port = int(os.environ.get("NEXUS_CONTROL_PLANE_PORT", str(DEFAULT_PORT)))
    server = ControlPlaneHTTPServer(
        (host, port), ControlPlaneHandler, request_identity_verifier=verifier
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
