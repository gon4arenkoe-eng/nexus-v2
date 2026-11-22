from __future__ import annotations

import pytest
import jwt

from apps.core.application.http_identity import authorize_principal
from apps.core.application.request_identity_verifier import (
    PyJWTRequestIdentityVerifier,
)
from packages.contracts.http_identity import AuthenticatedPrincipal
from packages.contracts.http_identity import (
    AuthenticationError,
    AuthenticationUnavailable,
)
from packages.contracts.security import (
    Permission,
    WorkspaceMembership,
    WorkspaceRole,
)

_TEST_SIGNING_KEY = (
    "test-only-signing-key-for-pyjwt-verification-no-production-use-1234567890"
)
_INVALID_SIGNING_KEY = (
    "invalid-test-signing-key-for-pyjwt-verification-1234567890"
)


def test_principal_requires_valid_identity() -> None:
    with pytest.raises(ValueError):
        AuthenticatedPrincipal(workspace_id="", user_id=1)

    with pytest.raises(ValueError):
        AuthenticatedPrincipal(workspace_id="ws-a", user_id=0)


def test_missing_membership_is_denied() -> None:
    decision = authorize_principal(
        principal=AuthenticatedPrincipal("ws-a", 7),
        membership=None,
        permission=Permission.WORKSPACE_READ,
    )

    assert decision.granted is False


def test_cross_user_membership_is_denied() -> None:
    decision = authorize_principal(
        principal=AuthenticatedPrincipal("ws-a", 7),
        membership=WorkspaceMembership(
            workspace_id="ws-a",
            user_id=8,
            role=WorkspaceRole.OWNER,
        ),
        permission=Permission.WORKSPACE_READ,
    )

    assert decision.granted is False
    assert decision.reason == "principal membership mismatch"


def test_cross_workspace_membership_is_denied() -> None:
    decision = authorize_principal(
        principal=AuthenticatedPrincipal("ws-a", 7),
        membership=WorkspaceMembership(
            workspace_id="ws-b",
            user_id=7,
            role=WorkspaceRole.OWNER,
        ),
        permission=Permission.WORKSPACE_READ,
    )

    assert decision.granted is False


def test_viewer_can_read_but_cannot_write_settings() -> None:
    principal = AuthenticatedPrincipal("ws-a", 7)
    membership = WorkspaceMembership(
        workspace_id="ws-a",
        user_id=7,
        role=WorkspaceRole.VIEWER,
    )

    assert authorize_principal(
        principal=principal,
        membership=membership,
        permission=Permission.WORKSPACE_READ,
    ).granted is True

    assert authorize_principal(
        principal=principal,
        membership=membership,
        permission=Permission.SETTINGS_WRITE,
    ).granted is False


def test_admin_can_write_settings() -> None:
    principal = AuthenticatedPrincipal("ws-a", 7)
    membership = WorkspaceMembership(
        workspace_id="ws-a",
        user_id=7,
        role=WorkspaceRole.ADMIN,
    )

    assert authorize_principal(
        principal=principal,
        membership=membership,
        permission=Permission.SETTINGS_WRITE,
    ).granted is True


def _verifier(**overrides: object) -> PyJWTRequestIdentityVerifier:
    config: dict[str, object] = {
        "verification_key": _TEST_SIGNING_KEY,
        "algorithms": ("HS256",),
        "issuer": "https://identity.example.test",
        "audience": "nexus-control-plane",
    }
    config.update(overrides)
    return PyJWTRequestIdentityVerifier(**config)  # type: ignore[arg-type]


_MISSING_CLAIM = object()


def _token(**claims: object) -> str:
    payload: dict[str, object] = {
        "workspace_id": "ws-a",
        "user_id": 7,
        "iss": "https://identity.example.test",
        "aud": "nexus-control-plane",
        "exp": 4_102_444_800,
    }
    for name, value in claims.items():
        if value is _MISSING_CLAIM:
            payload.pop(name, None)
        else:
            payload[name] = value
    return jwt.encode(payload, _TEST_SIGNING_KEY, algorithm="HS256")


def test_pyjwt_verifier_returns_identity_from_valid_bearer_token() -> None:
    principal = _verifier().verify_authorization_header(f"Bearer {_token()}")

    assert principal == AuthenticatedPrincipal("ws-a", 7)


def test_pyjwt_verifier_configuration_is_immutable() -> None:
    verifier = _verifier()

    with pytest.raises(AttributeError, match="immutable"):
        verifier._issuer = "https://attacker.example.test"


@pytest.mark.parametrize(
    "authorization", [None, "", "   ", "Basic abc", "Bearer", "Bearer a b"]
)
def test_pyjwt_verifier_rejects_missing_or_malformed_authorization(
    authorization: str | None,
) -> None:
    with pytest.raises(AuthenticationError):
        _verifier().verify_authorization_header(authorization)


def test_pyjwt_verifier_rejects_bad_signature_and_algorithm() -> None:
    with pytest.raises(AuthenticationError):
        _verifier().verify_authorization_header(
            "Bearer "
            + jwt.encode(
                {"exp": 4_102_444_800}, _INVALID_SIGNING_KEY, algorithm="HS256"
            )
        )

    token_with_other_algorithm = jwt.encode(
        {"exp": 4_102_444_800}, _TEST_SIGNING_KEY, algorithm="HS384"
    )
    with pytest.raises(AuthenticationError):
        _verifier().verify_authorization_header(
            f"Bearer {token_with_other_algorithm}"
        )


def test_pyjwt_verifier_does_not_trust_token_algorithm_or_allow_none() -> None:
    # A correctly signed token cannot widen the configured HS256-only list.
    token_with_other_algorithm = jwt.encode(
        {"exp": 4_102_444_800}, _TEST_SIGNING_KEY, algorithm="HS384"
    )
    with pytest.raises(AuthenticationError):
        _verifier().verify_authorization_header(
            f"Bearer {token_with_other_algorithm}"
        )

    unsigned_token = jwt.encode(
        {"exp": 4_102_444_800}, key="", algorithm="none"
    )
    with pytest.raises(AuthenticationError):
        _verifier().verify_authorization_header(f"Bearer {unsigned_token}")


def test_pyjwt_verifier_rejects_malformed_jwt() -> None:
    with pytest.raises(AuthenticationError):
        _verifier().verify_authorization_header("Bearer not.a.valid.jwt")


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": 1},
        {"nbf": 4_102_444_800},
        {"iss": "https://wrong.example.test"},
        {"aud": "other-service"},
        {"workspace_id": "", "user_id": 7},
        {"workspace_id": "   ", "user_id": 7},
        {"user_id": _MISSING_CLAIM},
        {"workspace_id": _MISSING_CLAIM},
        {"workspace_id": "ws-a", "user_id": "7"},
        {"workspace_id": "ws-a", "user_id": True},
        {"workspace_id": "ws-a", "user_id": 0},
        {"workspace_id": "ws-a", "user_id": -1},
    ],
)
def test_pyjwt_verifier_rejects_invalid_registered_or_identity_claims(
    claims: dict[str, object],
) -> None:
    with pytest.raises(AuthenticationError):
        _verifier().verify_authorization_header(f"Bearer {_token(**claims)}")


def test_pyjwt_verifier_requires_expiration_claim() -> None:
    token = jwt.encode(
        {
            "workspace_id": "ws-a",
            "user_id": 7,
            "iss": "https://identity.example.test",
            "aud": "nexus-control-plane",
        },
        _TEST_SIGNING_KEY,
        algorithm="HS256",
    )

    with pytest.raises(AuthenticationError):
        _verifier().verify_authorization_header(f"Bearer {token}")


@pytest.mark.parametrize(
    "config",
    [
        {"verification_key": None},
        {"algorithms": ()},
        {"algorithms": ("none",)},
        {"algorithms": ("HS256", "HS256")},
        {"issuer": " "},
        {"audience": ()},
    ],
)
def test_pyjwt_verifier_rejects_unavailable_or_invalid_configuration(
    config: dict[str, object],
) -> None:
    with pytest.raises(AuthenticationUnavailable):
        _verifier(**config)


@pytest.mark.parametrize(
    "algorithms",
    [
        ("HS256", "RS256"),
        ("RS256", "HS256"),
        ("UNKNOWN",),
        ("HS256", "UNKNOWN"),
    ],
)
def test_pyjwt_verifier_rejects_unsupported_or_mixed_algorithms_at_init(
    algorithms: tuple[str, ...],
) -> None:
    with pytest.raises(AuthenticationUnavailable) as error:
        _verifier(algorithms=algorithms)

    assert type(error.value) is AuthenticationUnavailable


def test_pyjwt_verifier_keeps_valid_hs256_verification_unchanged() -> None:
    verifier = _verifier(algorithms=("HS256",))

    assert verifier.verify_authorization_header(f"Bearer {_token()}") == (
        AuthenticatedPrincipal("ws-a", 7)
    )


@pytest.mark.parametrize(
    "algorithms,verification_key",
    [
        (("HS256", "RS256"), _TEST_SIGNING_KEY),
        (("RS256", "HS256"), _TEST_SIGNING_KEY),
        (("UNKNOWN",), _TEST_SIGNING_KEY),
        (("HS256", "UNKNOWN"), _TEST_SIGNING_KEY),
        (("RS256",), _TEST_SIGNING_KEY),
    ],
)
def test_invalid_pyjwt_configuration_never_becomes_authentication_error(
    algorithms: tuple[str, ...], verification_key: str,
) -> None:
    with pytest.raises(AuthenticationUnavailable) as error:
        _verifier(algorithms=algorithms, verification_key=verification_key)

    assert type(error.value) is AuthenticationUnavailable


@pytest.fixture
def http_jwt_config(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        PublicFormat,
    )

    private_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
    )
    public_bytes = private_key.public_key().public_bytes(
        Encoding.PEM,
        PublicFormat.SubjectPublicKeyInfo,
    )
    key_path = tmp_path / "jwt-public.pem"
    key_path.write_bytes(public_bytes)
    monkeypatch.setenv(
        "NEXUS_CONTROL_PLANE_JWT_PUBLIC_KEY_FILE",
        str(key_path),
    )
    monkeypatch.setenv(
        "NEXUS_CONTROL_PLANE_JWT_ISSUER",
        "https://identity.example.test",
    )
    monkeypatch.setenv(
        "NEXUS_CONTROL_PLANE_JWT_AUDIENCE",
        "nexus-control-plane",
    )
    return private_key


def _http_call(monkeypatch, method, path, *, authorization=None, body=None):
    import threading
    from http.client import HTTPConnection
    import scripts.control_plane_readonly_runtime as runtime

    server = runtime.ControlPlaneHTTPServer(
        ("127.0.0.1", 0), runtime.ControlPlaneHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = HTTPConnection(*server.server_address, timeout=2)
        headers = {}
        if authorization is not None:
            headers["Authorization"] = authorization
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_http_control_plane_requires_bearer_on_every_protected_route(
    monkeypatch, http_jwt_config
):
    import threading
    from http.client import HTTPConnection
    import scripts.control_plane_readonly_runtime as runtime

    async def denied(*args):
        return False

    monkeypatch.setattr(runtime, "_authorize_request", denied)
    routes = [
        ("GET", "/api/v2/control-plane/overview"),
        ("GET", "/api/v2/control-plane/workspaces"),
        ("GET", "/api/v2/control-plane/workspace-templates"),
        ("GET", "/api/v2/control-plane/widget-availability"),
        ("POST", "/api/v2/control-plane/workspaces"),
        ("POST", "/api/v2/control-plane/workspaces/from-template"),
        ("POST", "/api/v2/control-plane/workspaces/restore"),
        ("POST", "/api/v2/control-plane/workspaces/save"),
        ("POST", "/api/v2/control-plane/context"),
    ]
    server = runtime.ControlPlaneHTTPServer(
        ("127.0.0.1", 0), runtime.ControlPlaneHandler
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = HTTPConnection(*server.server_address, timeout=5)
    try:
        for method, path in routes:
            connection.request(
                method,
                path,
                body="{}" if method == "POST" else None,
            )
            response = connection.getresponse()
            response.read()
            assert response.status == 401, (method, path)
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_http_jwt_rs256_authorizes_viewer_and_denies_write(
    monkeypatch,
    http_jwt_config,
):
    import scripts.control_plane_readonly_runtime as runtime

    async def role_check(principal, permission):
        return permission is Permission.WORKSPACE_READ
    monkeypatch.setattr(runtime, "_authorize_request", role_check)
    token = jwt.encode({
        "workspace_id": "ws-a", "user_id": 7,
        "iss": "https://identity.example.test", "aud": "nexus-control-plane",
        "exp": 4102444800,
    }, http_jwt_config, algorithm="RS256")
    authorization = f"Bearer {token}"
    read_status, _ = _http_call(
        monkeypatch,
        "GET",
        "/api/v2/control-plane/workspace-templates",
        authorization=authorization,
    )
    write_status, _ = _http_call(
        monkeypatch,
        "POST",
        "/api/v2/control-plane/workspaces",
        authorization=authorization,
        body="{}",
    )
    assert read_status == 200
    assert write_status == 403


def test_http_server_reuses_startup_verifier_and_isolates_request_principals(
    monkeypatch,
    http_jwt_config,
):
    import threading
    from http.client import HTTPConnection

    import scripts.control_plane_readonly_runtime as runtime
    from packages.contracts.security import Permission

    key_loads = 0
    original_loader = runtime.load_pem_public_key

    def counted_key_loader(key):
        nonlocal key_loads
        key_loads += 1
        return original_loader(key)

    principals = []
    principals_lock = threading.Lock()

    async def record_principal(principal, permission):
        assert permission is Permission.WORKSPACE_READ
        with principals_lock:
            principals.append(principal)
        return True

    monkeypatch.setattr(runtime, "load_pem_public_key", counted_key_loader)
    monkeypatch.setattr(runtime, "_authorize_request", record_principal)
    server = runtime.ControlPlaneHTTPServer(
        ("127.0.0.1", 0), runtime.ControlPlaneHandler
    )
    verifier = server.request_identity_verifier
    assert key_loads == 1
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    tokens = [
        jwt.encode(
            {
                "workspace_id": f"ws-{user_id}",
                "user_id": user_id,
                "iss": "https://identity.example.test",
                "aud": "nexus-control-plane",
                "exp": 4102444800,
            },
            http_jwt_config,
            algorithm="RS256",
        )
        for user_id in (7, 8)
    ]

    def request(authorization=None):
        connection = HTTPConnection(*server.server_address, timeout=3)
        headers = (
            {"Authorization": authorization}
            if authorization is not None
            else {}
        )
        connection.request(
            "GET", "/api/v2/control-plane/workspace-templates", headers=headers
        )
        response = connection.getresponse()
        response.read()
        connection.close()
        return response.status

    try:
        assert request() == 401
        assert key_loads == 1
        statuses = []
        request_threads = [
            threading.Thread(
                target=lambda token=token: statuses.append(
                    request(f"Bearer {token}")
                )
            )
            for token in tokens
        ]
        for request_thread in request_threads:
            request_thread.start()
        for request_thread in request_threads:
            request_thread.join(timeout=4)
        assert statuses == [200, 200]
        assert key_loads == 1
        assert server.request_identity_verifier is verifier
        assert {(item.workspace_id, item.user_id) for item in principals} == {
            ("ws-7", 7),
            ("ws-8", 8),
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_http_auth_configuration_missing_fails_closed_and_ignores_env(
    monkeypatch,
):
    monkeypatch.delenv(
        "NEXUS_CONTROL_PLANE_JWT_PUBLIC_KEY_FILE",
        raising=False,
    )
    monkeypatch.delenv("NEXUS_CONTROL_PLANE_JWT_ISSUER", raising=False)
    monkeypatch.delenv("NEXUS_CONTROL_PLANE_JWT_AUDIENCE", raising=False)
    monkeypatch.setenv("NEXUS_CONTROL_PLANE_WORKSPACE_ID", "ws-a")
    monkeypatch.setenv("NEXUS_CONTROL_PLANE_USER_ID", "7")
    with pytest.raises(RuntimeError):
        _http_call(
            monkeypatch,
            "GET",
            "/api/v2/control-plane/overview",
            authorization="Bearer any",
        )


def test_health_static_unknown_routes_and_wrong_methods_are_safe(
    monkeypatch, http_jwt_config
):
    health, payload = _http_call(monkeypatch, "GET", "/health")
    assert health == 200
    assert b"user_id" not in payload
    assert b"workspace_id" not in payload
    unknown, _ = _http_call(
        monkeypatch, "GET", "/api/v2/control-plane/unknown"
    )
    wrong_method, _ = _http_call(
        monkeypatch, "GET", "/api/v2/control-plane/workspaces/save"
    )
    assert unknown == 404
    assert wrong_method == 405


def test_http_body_and_query_cannot_replace_jwt_identity(
    monkeypatch,
    http_jwt_config,
):
    import scripts.control_plane_readonly_runtime as runtime
    from packages.contracts.http_identity import AuthenticatedPrincipal

    async def allow_admin(principal, permission):
        assert principal == AuthenticatedPrincipal("ws-a", 7)
        return True

    async def capture_payload(payload, principal):
        assert principal == AuthenticatedPrincipal("ws-a", 7)
        assert payload["workspace_id"] == "ws-b"
        assert payload["user_id"] == 8
        return {"id": "created"}

    monkeypatch.setattr(runtime, "_authorize_request", allow_admin)
    monkeypatch.setattr(
        runtime, "_create_blank_workspace_payload", capture_payload
    )
    token = jwt.encode({
        "workspace_id": "ws-a", "user_id": 7,
        "iss": "https://identity.example.test", "aud": "nexus-control-plane",
        "exp": 4102444800,
    }, http_jwt_config, algorithm="RS256")
    status, _ = _http_call(
        monkeypatch, "POST",
        "/api/v2/control-plane/workspaces?workspace_id=ws-b&user_id=8",
        authorization=f"Bearer {token}",
        body='{"workspace_id":"ws-b","user_id":8}',
    )
    assert status == 201


@pytest.mark.parametrize("claims", [
    {"exp": 1},
    {"iss": "https://wrong.example.test"},
    {"aud": "wrong-audience"},
])
def test_http_invalid_jwt_claims_are_401(monkeypatch, http_jwt_config, claims):
    import scripts.control_plane_readonly_runtime as runtime

    async def allow(*args):
        return True
    monkeypatch.setattr(runtime, "_authorize_request", allow)
    payload = {
        "workspace_id": "ws-a", "user_id": 7,
        "iss": "https://identity.example.test", "aud": "nexus-control-plane",
        "exp": 4102444800,
    }
    payload.update(claims)
    token = jwt.encode(payload, http_jwt_config, algorithm="RS256")
    status, _ = _http_call(
        monkeypatch, "GET", "/api/v2/control-plane/overview",
        authorization=f"Bearer {token}",
    )
    assert status == 401


def test_http_authorization_repository_failure_returns_503(
    monkeypatch,
    http_jwt_config,
):
    import scripts.control_plane_readonly_runtime as runtime

    async def failed_backing_service(principal, permission):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(runtime, "_authorize_request", failed_backing_service)
    token = jwt.encode(
        {
            "workspace_id": "ws-a",
            "user_id": 7,
            "iss": "https://identity.example.test",
            "aud": "nexus-control-plane",
            "exp": 4102444800,
        },
        http_jwt_config,
        algorithm="RS256",
    )
    status, _ = _http_call(
        monkeypatch,
        "GET",
        "/api/v2/control-plane/overview",
        authorization=f"Bearer {token}",
    )
    assert status == 503


def test_http_static_root_has_no_user_identity_fields(
    monkeypatch, http_jwt_config
):
    status, payload = _http_call(monkeypatch, "GET", "/")
    assert status == 200
    assert b"workspace_id" not in payload
    assert b"user_id" not in payload
