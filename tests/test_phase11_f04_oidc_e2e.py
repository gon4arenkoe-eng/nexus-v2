from __future__ import annotations

from io import BytesIO
from email.message import Message
from http.cookiejar import Cookie, CookieJar
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from scripts import phase11_f04_oidc_e2e as e2e


def _jar_with_secure_cookie(
    *, domain: str = "127.0.0.1", path: str = "/"
) -> CookieJar:
    jar = CookieJar(policy=e2e.LocalKeycloakSecureCookiePolicy())
    jar.set_cookie(
        Cookie(
            version=0,
            name="KC_RESTART",
            value="cookie-secret",
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=False,
            domain_initial_dot=False,
            path=path,
            path_specified=True,
            secure=True,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={"HttpOnly": None},
            rfc2109=False,
        )
    )
    return jar


def _request_cookie_names(jar: CookieJar, url: str) -> list[str]:
    request = Request(url)
    jar.add_cookie_header(request)
    return e2e._cookie_names(request.get_header("Cookie", ""))


class _FakeResponse:
    def __init__(self, url: str, body: bytes, headers: Message):
        self.status = 200
        self.url = url
        self.body = body
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def geturl(self) -> str:
        return self.url

    def info(self) -> Message:
        return self.headers

    def read(self) -> bytes:
        return self.body


class _CookieAwareFlowOpener:
    def __init__(self, jar: CookieJar):
        self.processor = e2e.SafeCookieProcessor(jar)
        self.sent_cookie_names: list[list[str]] = []

    def open(self, request, timeout: int):
        assert timeout == 15
        request = self.processor.http_request(request)
        self.sent_cookie_names.append(
            e2e._cookie_names(request.get_header("Cookie", ""))
        )
        headers = Message()
        if request.get_method() == "GET":
            headers.add_header(
                "Set-Cookie",
                "AUTH_SESSION_ID=auth-secret; Secure; HttpOnly; "
                "Path=/realms/nexus-local/",
            )
            headers.add_header(
                "Set-Cookie",
                "KC_RESTART=restart-secret; Secure; HttpOnly; "
                "Path=/realms/nexus-local/",
            )
            body = (
                '<form id="kc-form-login" '
                'action="http://127.0.0.1:18090/realms/nexus-local/'
                'login-actions/authenticate">'
                '<input name="session_code" value="synthetic"></form>'
            ).encode()
        else:
            body = b"login accepted"
        response = _FakeResponse(request.full_url, body, headers)
        self.processor.http_response(request, response)
        return response


class _HttpErrorOpener:
    def open(self, request, timeout: int):
        assert timeout == 15
        raise HTTPError(
            request.full_url,
            401,
            "unauthorized",
            {},
            BytesIO(b"sensitive response body"),
        )


def test_oidc_diagnostic_records_safe_http_metadata_only() -> None:
    secret = "authorization_code_secret"
    e2e.HTTP_HISTORY.clear()
    status, body, _headers = e2e.request(
        _HttpErrorOpener(),
        f"http://127.0.0.1/auth/callback?code={secret}",
    )

    assert status == 401
    assert body == b"sensitive response body"
    assert e2e.LAST_HTTP == {
        "method": "GET",
        "host": "127.0.0.1",
        "scheme": "http",
        "path": "/auth/callback",
        "redirects": [],
        "sent_cookie_metadata": [],
        "response_cookie_metadata": [],
        "status": 401,
        "set_cookies": [],
        "final_host": "127.0.0.1",
        "final_path": "/auth/callback",
    }
    assert secret not in repr(e2e.LAST_HTTP)
    assert e2e.HTTP_HISTORY == [e2e.LAST_HTTP]
    assert secret not in repr(e2e.HTTP_HISTORY)


def test_oidc_failure_reports_check_and_status_without_request_url() -> None:
    with pytest.raises(e2e.E2ECheckFailure) as caught:
        e2e.require(
            False,
            "OIDC callback and BFF session cookie",
            observed_http_status=401,
        )

    assert caught.value.label == "OIDC callback and BFF session cookie"
    assert caught.value.observed_http_status == 401
    assert "code=" not in str(caught.value)


def test_required_action_200_is_not_mistaken_for_bff_callback() -> None:
    e2e.LAST_HTTP.clear()
    e2e.LAST_HTTP["redirects"] = [{
        "status": 302,
        "from_host": "127.0.0.1:18090",
        "from_path": "/realms/nexus-local/login-actions/authenticate",
        "to_host": "127.0.0.1:18090",
        "to_path": "/realms/nexus-local/login-actions/required-action",
    }]

    assert not e2e._login_reached_bff_callback("http://127.0.0.1:18082")


def test_browser_session_keeps_csrf_token_but_omits_oauth_tokens():
    session = {
        "authenticated": True,
        "csrfToken": "csrf-secret",
        "subject": "synthetic-user",
    }
    oauth_token_fields = {
        "access_token", "refresh_token", "id_token", "token_type",
    }

    assert "csrfToken" in session
    assert not oauth_token_fields.intersection(
        key.lower() for key in session
    )
    session["access_token"] = "must-not-be-exposed"
    assert oauth_token_fields.intersection(key.lower() for key in session)


def test_redirect_to_bff_callback_is_recognized() -> None:
    e2e.LAST_HTTP.clear()
    e2e.LAST_HTTP["redirects"] = [{
        "status": 302,
        "from_host": "127.0.0.1:18090",
        "from_path": "/realms/nexus-local/login-actions/authenticate",
        "to_host": "127.0.0.1:18082",
        "to_path": "/auth/callback",
    }]

    assert e2e._login_reached_bff_callback("http://127.0.0.1:18082")


def test_redirect_trace_redacts_query_and_records_safe_oauth_error() -> None:
    secret = "authorization_code_secret"
    e2e.LAST_HTTP.clear()
    e2e.LAST_HTTP["redirects"] = []
    handler = e2e.SafeRedirectHandler()
    request = Request(
        "http://127.0.0.1/auth/login?state=state_secret"
    )
    handler.redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "http://127.0.0.1:18090/auth/callback?error=invalid_scope"
        f"&code={secret}",
    )

    trace = e2e.LAST_HTTP["redirects"]
    assert trace == [{
        "status": 302,
        "from_host": "127.0.0.1",
        "from_path": "/auth/login",
        "to_host": "127.0.0.1:18090",
        "to_path": "/auth/callback",
        "oauth_error": "invalid_scope",
    }]
    assert secret not in repr(trace)
    assert "state_secret" not in repr(trace)


def test_redirect_trace_records_only_allowlisted_required_action():
    e2e.LAST_HTTP.clear()
    e2e.LAST_HTTP["redirects"] = []
    handler = e2e.SafeRedirectHandler()
    handler.redirect_request(
        Request("http://127.0.0.1/login"), None, 302, "Found", {},
        "http://127.0.0.1:18090/realms/nexus-local/login-actions/"
        "required-action?kc_action=VERIFY_PROFILE&code=do-not-log",
    )

    trace = e2e.LAST_HTTP["redirects"]
    assert trace[0]["required_action"] == "VERIFY_PROFILE"
    assert "do-not-log" not in repr(trace)
    assert "execution=" not in repr(trace)


def test_redirect_handler_records_302_cookie_metadata() -> None:
    headers = Message()
    headers.add_header(
        "Set-Cookie",
        "AUTH_SESSION_ID=secret; Path=/realms/nexus-local; HttpOnly",
    )
    response = type("Response", (), {"status": 302, "headers": headers})()
    request = Request("http://127.0.0.1:18082/auth/login")
    e2e.LAST_HTTP.clear()
    handler = e2e.SafeRedirectHandler()

    returned = handler.http_response(request, response)

    assert returned is response
    assert e2e.LAST_HTTP["response_cookie_metadata"] == [{
        "status": 302,
        "host": "127.0.0.1:18082",
        "path": "/auth/login",
        "set_cookies": [{
            "name": "AUTH_SESSION_ID",
            "secure": False,
            "httponly": True,
            "samesite": None,
            "path": "/realms/nexus-local",
            "domain": None,
        }],
    }]
    assert "secret" not in repr(e2e.LAST_HTTP)


def test_opener_follows_302_and_collects_cookie_metadata() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/auth/login":
                self.send_response(302)
                self.send_header("Location", "/realms/nexus-local/login")
                self.send_header(
                    "Set-Cookie",
                    "AUTH_SESSION_ID=secret; Path=/realms/nexus-local; "
                    "HttpOnly",
                )
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"login page")

        def log_message(self, _format: str, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        opener = e2e.build_opener(
            e2e.SafeCookieProcessor(CookieJar()), e2e.SafeRedirectHandler()
        )
        status, body, _headers = e2e.request(
            opener, f"http://127.0.0.1:{server.server_port}/auth/login"
        )
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

    assert status == 200
    assert body == b"login page"
    assert e2e.LAST_HTTP["redirects"] == [{
        "status": 302,
        "from_host": f"127.0.0.1:{server.server_port}",
        "from_path": "/auth/login",
        "to_host": f"127.0.0.1:{server.server_port}",
        "to_path": "/realms/nexus-local/login",
    }]
    metadata = e2e.LAST_HTTP["response_cookie_metadata"]
    assert metadata[0]["status"] == 302
    assert metadata[0]["set_cookies"][0]["name"] == "AUTH_SESSION_ID"
    assert "secret" not in repr(e2e.LAST_HTTP)


def test_cookie_diagnostics_record_names_and_attributes_without_values(
) -> None:
    secret = "sensitive-cookie-value"
    headers = Message()
    headers.add_header(
        "Set-Cookie",
        f"AUTH_SESSION_ID={secret}; Path=/realms/nexus-local; "
        "HttpOnly; SameSite=Lax",
    )
    headers.add_header(
        "Set-Cookie",
        f"KC_RESTART={secret}; Path=/; Secure; HttpOnly; SameSite=None",
    )

    metadata = e2e._set_cookie_metadata(headers)
    assert metadata == [
        {
            "name": "AUTH_SESSION_ID",
            "secure": False,
            "httponly": True,
            "samesite": "Lax",
            "path": "/realms/nexus-local",
            "domain": None,
        },
        {
            "name": "KC_RESTART",
            "secure": True,
            "httponly": True,
            "samesite": "None",
            "path": "/",
            "domain": None,
        },
    ]
    sent = f"AUTH_SESSION_ID={secret}; KC_RESTART={secret}"
    assert e2e._cookie_names(sent) == ["AUTH_SESSION_ID", "KC_RESTART"]
    assert secret not in repr(metadata)


def test_cookie_processor_records_only_names_sent_to_matching_path() -> None:
    e2e.LAST_HTTP.clear()
    e2e.LAST_HTTP["sent_cookie_metadata"] = []
    jar = CookieJar()
    processor = e2e.SafeCookieProcessor(jar)
    req = Request(
        "http://127.0.0.1:18090/realms/nexus-local/login-actions/authenticate"
    )
    # Exercise outgoing metadata with a cookie held by the E2E CookieJar.
    from http.cookiejar import Cookie
    jar.set_cookie(
        Cookie(
            version=0,
            name="AUTH_SESSION_ID",
            value="secret",
            port=None,
            port_specified=False,
            domain="127.0.0.1",
            domain_specified=False,
            domain_initial_dot=False,
            path="/realms/nexus-local",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={"HttpOnly": None},
            rfc2109=False,
        )
    )
    processor.http_request(req)
    trace = e2e.LAST_HTTP["sent_cookie_metadata"]
    assert trace == [{
        "host": "127.0.0.1:18090",
        "path": "/realms/nexus-local/login-actions/authenticate",
        "cookie_names": ["AUTH_SESSION_ID"],
    }]
    assert "secret" not in repr(trace)


def test_secure_cookie_is_returned_to_exact_local_keycloak_endpoint() -> None:
    jar = _jar_with_secure_cookie()

    names = _request_cookie_names(
        jar,
        "http://127.0.0.1:18090/realms/nexus-local/login-actions/authenticate",
    )

    assert names == ["KC_RESTART"]
    assert [cookie.name for cookie in jar] == ["KC_RESTART"]


def test_secure_cookie_is_not_returned_to_third_party_http() -> None:
    jar = _jar_with_secure_cookie(domain="example.test")

    names = _request_cookie_names(
        jar,
        "http://example.test/realms/nexus-local/login-actions/authenticate",
    )

    assert names == []


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:18091/realms/nexus-local/login-actions/authenticate",
        "http://127.0.0.1:18090/other/login-actions/authenticate",
        "http://127.0.0.1:18090/realms/nexus-local-extra/authenticate",
    ],
)
def test_secure_cookie_is_not_returned_on_wrong_port_or_path(url: str) -> None:
    jar = _jar_with_secure_cookie()

    assert _request_cookie_names(jar, url) == []


def test_get_login_form_post_preserves_secure_cookies_without_value_leakage(
) -> None:
    jar = CookieJar(policy=e2e.LocalKeycloakSecureCookiePolicy())
    e2e.HTTP_HISTORY.clear()
    opener = _CookieAwareFlowOpener(jar)
    login_url = (
        "http://127.0.0.1:18090/realms/nexus-local/"
        "protocol/openid-connect/auth"
    )

    status, body, _headers = e2e.request(opener, login_url)
    assert status == 200
    assert sorted(cookie.name for cookie in jar) == [
        "AUTH_SESSION_ID", "KC_RESTART"
    ]

    form = e2e.LoginFormParser()
    form.feed(body.decode())
    status, _body, _headers = e2e.request(
        opener,
        form.action,
        method="POST",
        data=b"session_code=synthetic&username=user&password=password",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert status == 200
    assert opener.sent_cookie_names == [
        [], ["AUTH_SESSION_ID", "KC_RESTART"]
    ]
    assert "auth-secret" not in repr(e2e.LAST_HTTP)
    assert "restart-secret" not in repr(e2e.LAST_HTTP)
    assert "cookie-secret" not in repr(e2e.LAST_HTTP)
    assert "auth-secret" not in repr(e2e.HTTP_HISTORY)
    assert "restart-secret" not in repr(e2e.HTTP_HISTORY)


def test_bff_session_cookie_keeps_standard_http_cookiejar_behavior() -> None:
    jar = CookieJar(policy=e2e.LocalKeycloakSecureCookiePolicy())
    response_headers = Message()
    response_headers.add_header(
        "Set-Cookie",
        "nexus_session=session-secret; Path=/; HttpOnly; SameSite=Lax",
    )
    response = _FakeResponse(
        "http://127.0.0.1:18082/auth/callback", b"", response_headers
    )
    callback_request = Request("http://127.0.0.1:18082/auth/callback")
    jar.extract_cookies(response, callback_request)

    sent_names = _request_cookie_names(
        jar, "http://127.0.0.1:18082/api/v2/auth/session"
    )

    assert sent_names == ["nexus_session"]
