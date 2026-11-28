"""Exercise the local Keycloak authorization-code flow through the BFF."""
from __future__ import annotations

from html.parser import HTMLParser
from http.cookies import SimpleCookie
import json
import os
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlencode, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPCookieProcessor,
    Request,
    build_opener,
)


class LoginFormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.action = ""
        self.inputs: dict[str, str] = {}
        self.in_login_form = False

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        attributes = dict(attrs)
        if tag == "form" and attributes.get("id") == "kc-form-login":
            self.in_login_form = True
            self.action = attributes.get("action", "") or ""
        if tag == "input" and self.in_login_form:
            name = attributes.get("name")
            if name:
                self.inputs[name] = attributes.get("value", "") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.in_login_form = False


LAST_HTTP: dict[str, object] = {}
HTTP_HISTORY: list[dict[str, object]] = []
_HTTP_HISTORY_LIMIT = 24


_SAFE_OAUTH_ERRORS = frozenset({
    "access_denied", "interaction_required", "invalid_request",
    "invalid_scope", "login_required", "server_error",
    "temporarily_unavailable", "unauthorized_client",
    "unsupported_response_type",
})
_SAFE_REQUIRED_ACTIONS = frozenset({
    "CONFIGURE_TOTP", "UPDATE_PASSWORD", "UPDATE_PROFILE",
    "VERIFY_EMAIL", "VERIFY_PROFILE",
})


class LocalKeycloakSecureCookiePolicy(DefaultCookiePolicy):
    """Allow Secure cookies over HTTP only for the isolated local realm."""

    def return_ok_secure(self, cookie, request) -> bool:
        parsed = urlsplit(request.get_full_url())
        try:
            allowed_loopback = (
                parsed.scheme == "http"
                and parsed.hostname == "127.0.0.1"
                and parsed.port == 18090
                and parsed.path.startswith("/realms/nexus-local/")
            )
        except ValueError:
            allowed_loopback = False
        if allowed_loopback:
            return True
        return super().return_ok_secure(cookie, request)


class SafeRedirectHandler(HTTPRedirectHandler):
    """Record redirect hops without query strings or response content."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source = urlsplit(req.full_url)
        target = urlsplit(newurl)
        hop: dict[str, object] = {
            "status": code,
            "from_host": source.netloc,
            "from_path": source.path,
            "to_host": target.netloc,
            "to_path": target.path,
        }
        oauth_error = parse_qs(target.query).get("error", [""])[0]
        if oauth_error in _SAFE_OAUTH_ERRORS:
            hop["oauth_error"] = oauth_error
        action = parse_qs(target.query).get("kc_action", [""])[0]
        if action in _SAFE_REQUIRED_ACTIONS:
            hop["required_action"] = action
        hops = LAST_HTTP.setdefault("redirects", [])
        if isinstance(hops, list):
            hops.append(hop)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_response(self, req, response):
        trace = LAST_HTTP.setdefault("response_cookie_metadata", [])
        if isinstance(trace, list):
            trace.append({
                "status": response.status,
                "host": urlsplit(req.full_url).netloc,
                "path": urlsplit(req.full_url).path,
                "set_cookies": _set_cookie_metadata(response.headers),
            })
        # HTTPRedirectHandler has no http_response implementation. Returning
        # the response lets HTTPErrorProcessor and http_error_302 process it
        # in the normal opener chain.
        return response


class SafeCookieProcessor(HTTPCookieProcessor):
    def http_request(self, req):
        result = super().http_request(req)
        trace = LAST_HTTP.setdefault("sent_cookie_metadata", [])
        if isinstance(trace, list):
            trace.append({
                "host": urlsplit(req.full_url).netloc,
                "path": urlsplit(req.full_url).path,
                "cookie_names": _cookie_names(req.get_header("Cookie", "")),
            })
        return result


def _cookie_names(header: str) -> list[str]:
    """Return cookie names only; never retain or report cookie values."""
    parsed = SimpleCookie()
    try:
        parsed.load(header)
    except Exception:
        return []
    return sorted(parsed.keys())


def _set_cookie_metadata(headers) -> list[dict[str, object]]:
    cookies: list[dict[str, object]] = []
    get_all = getattr(headers, "get_all", None)
    raw_values = (
        get_all("Set-Cookie", [])
        if get_all
        else headers.get("Set-Cookie", [])
    )
    if isinstance(raw_values, str):
        raw_values = [raw_values]
    for raw in raw_values:
        parsed = SimpleCookie()
        try:
            parsed.load(raw)
        except Exception:
            continue
        for name, morsel in parsed.items():
            cookies.append({
                "name": name,
                "secure": bool(morsel["secure"]),
                "httponly": bool(morsel["httponly"]),
                "samesite": morsel["samesite"] or None,
                "path": morsel["path"] or None,
                "domain": morsel["domain"] or None,
            })
    return cookies


class E2ECheckFailure(RuntimeError):
    def __init__(self, label: str, observed_http_status: int | None = None):
        self.label = label
        self.observed_http_status = observed_http_status
        super().__init__(f"E2E check failed: {label}")


def request(opener, url: str, *, method: str = "GET", data=None, headers=None):
    LAST_HTTP.clear()
    parsed = urlsplit(url)
    LAST_HTTP.update({
        "method": method,
        "host": parsed.netloc,
        "scheme": parsed.scheme,
        "path": parsed.path,
        "redirects": [],
        "sent_cookie_metadata": [],
        "response_cookie_metadata": [],
    })
    req = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=15) as response:
            LAST_HTTP["status"] = response.status
            LAST_HTTP["set_cookies"] = _set_cookie_metadata(response.headers)
            final = urlsplit(response.geturl())
            LAST_HTTP["final_host"] = final.netloc
            LAST_HTTP["final_path"] = final.path
            _record_http()
            return response.status, response.read(), response.headers
    except HTTPError as response:
        LAST_HTTP["status"] = response.code
        LAST_HTTP["set_cookies"] = _set_cookie_metadata(response.headers)
        final = urlsplit(response.geturl())
        LAST_HTTP["final_host"] = final.netloc
        LAST_HTTP["final_path"] = final.path
        _record_http()
        return response.code, response.read(), response.headers


def _record_http() -> None:
    HTTP_HISTORY.append(dict(LAST_HTTP))
    if len(HTTP_HISTORY) > _HTTP_HISTORY_LIMIT:
        del HTTP_HISTORY[:-_HTTP_HISTORY_LIMIT]


def _login_reached_bff_callback(base_url: str) -> bool:
    base = urlsplit(base_url)
    redirects = LAST_HTTP.get("redirects", [])
    return isinstance(redirects, list) and any(
        isinstance(hop, dict)
        and hop.get("to_host") == base.netloc
        and hop.get("to_path") == "/auth/callback"
        for hop in redirects
    )


def require(
    condition: bool, label: str, *, observed_http_status: int | None = None
) -> None:
    if not condition:
        raise E2ECheckFailure(label, observed_http_status)
    print(json.dumps({"check": label, "status": "PASS"}), flush=True)


def main() -> int:
    HTTP_HISTORY.clear()
    base = os.environ["NEXUS_F04_BASE_URL"].rstrip("/")
    username = os.environ["NEXUS_F04_TEST_USERNAME"]
    password = os.environ["NEXUS_F04_TEST_PASSWORD"]
    cookie_jar = CookieJar(policy=LocalKeycloakSecureCookiePolicy())
    opener = build_opener(
        SafeCookieProcessor(cookie_jar), SafeRedirectHandler()
    )

    status, body, _headers = request(opener, base + "/auth/login")
    require(status == 200, "Keycloak login page", observed_http_status=status)
    LAST_HTTP["cookie_jar_names"] = sorted(
        cookie.name for cookie in cookie_jar
    )
    form = LoginFormParser()
    form.feed(body.decode("utf-8", errors="replace"))
    require(
        bool(form.action), "Keycloak login form", observed_http_status=status
    )
    require(
        form.action.startswith("http"),
        "Keycloak form origin",
        observed_http_status=status,
    )
    form_url = urljoin(base + "/", form.action)
    form_parts = urlsplit(form_url)
    base_parts = urlsplit(base)
    LAST_HTTP["login_form_target"] = {
        "scheme": form_parts.scheme,
        "host": form_parts.netloc,
        "path": form_parts.path,
        "same_origin_as_base": (form_parts.scheme, form_parts.netloc)
        == (base_parts.scheme, base_parts.netloc),
        "cookie_jar_names": sorted(cookie.name for cookie in cookie_jar),
    }
    form.inputs["username"] = username
    form.inputs["password"] = password
    status, _body, response_headers = request(
        opener,
        form_url,
        method="POST",
        data=urlencode(form.inputs).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    # A final 200 may be a Keycloak required-action page. Require proof that
    # Keycloak redirected to the BFF callback before treating login as done.
    require(
        status == 200 and _login_reached_bff_callback(base),
        "Keycloak login reaches BFF OIDC callback",
        observed_http_status=status,
    )

    status, body, _headers = request(opener, base + "/api/v2/auth/session")
    require(status == 200, "BFF session status")
    session = json.loads(body)
    require(session.get("authenticated") is True, "authenticated session")
    require("csrfToken" in session, "CSRF token issued")
    oauth_token_fields = {
        "access_token", "refresh_token", "id_token", "token_type",
    }
    require(
        not oauth_token_fields.intersection(
            key.lower() for key in session
        ),
        "OAuth tokens are not exposed to browser session API",
    )

    workspace = "f04-local-workspace"
    payload = json.dumps({"workspaceId": workspace}).encode()
    status, _body, _headers = request(
        opener,
        base + "/api/v2/auth/workspace",
        method="POST",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    require(status == 403, "CSRF rejection without header")
    status, body, _headers = request(
        opener,
        base + "/api/v2/auth/workspace",
        method="POST",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "X-CSRF-Token": session["csrfToken"],
        },
    )
    require(status == 200, "tenant binding and membership workspace selection")
    status, profile_body, _headers = request(opener, base + "/api/v2/auth/session")
    require(status == 200, "authenticated profile is readable")
    profile = json.loads(profile_body)
    require(
        profile.get("workspaceId") == workspace
        and profile.get("workspaceRole") == "ADMIN"
        and isinstance(profile.get("displayName"), str)
        and bool(profile["displayName"].strip()),
        "authenticated profile reflects active workspace membership",
    )
    session = json.loads(body)
    csrf = session["csrfToken"]

    for route in (
        "/api/v2/control-plane/overview",
        "/api/v2/control-plane/workspaces",
        "/api/v2/control-plane/workspace-templates",
        "/api/v2/control-plane/widget-availability",
    ):
        status, _body, _headers = request(opener, base + route)
        require(status == 200, f"authenticated GET {route}")

    post_routes: tuple[tuple[str, dict[str, str]], ...] = (
        ("/api/v2/control-plane/workspaces", {"name": "E2E"}),
        ("/api/v2/control-plane/workspaces/from-template", {}),
        ("/api/v2/control-plane/workspaces/restore", {}),
        ("/api/v2/control-plane/workspaces/save", {}),
        ("/api/v2/control-plane/context", {}),
    )
    for route, value in post_routes:
        status, response_body, _headers = request(
            opener,
            base + route,
            method="POST",
            data=json.dumps(value).encode(),
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
            },
        )
        if status != 400:
            try:
                error_code = json.loads(response_body).get("code")
            except (ValueError, TypeError, AttributeError):
                error_code = None
            allowed = {
                "AUTHENTICATION_UNAVAILABLE",
                "AUTHORIZATION_UNAVAILABLE",
                "WORKSPACE_TEMPLATE_STATE_UNAVAILABLE",
                "CONTROL_PLANE_UNAVAILABLE",
                "INVALID_REQUEST",
                "INVALID_WORKSPACE_TEMPLATE_CREATE",
                "UNAUTHENTICATED",
                "FORBIDDEN",
            }
            print(json.dumps({
                "route": route,
                "http_status": status,
                "api_code": (
                    error_code if error_code in allowed
                    else "UNRECOGNIZED"
                ),
            }), flush=True)
        require(
            status == 400,
            f"authenticated POST {route} rejects invalid synthetic payload",
        )

    status, body, _headers = request(
        opener,
        base + "/api/v2/control-plane/workspaces",
        method="POST",
        data=json.dumps(
            {"name": "F-04 E2E Created", "locale": "ru", "theme": "dark"}
        ).encode(),
        headers={
            "Content-Type": "application/json",
            "X-CSRF-Token": csrf,
        },
    )
    created = json.loads(body) if status == 201 else {}
    require(
        status == 201 and str(created.get("id", "")).startswith("ws-"),
        "authenticated POST creates synthetic workspace",
    )
    created_id = created["id"]

    status, body, _headers = request(
        opener, base + "/api/v2/control-plane/workspace-templates"
    )
    templates = json.loads(body) if status == 200 else []
    command_template = next(
        (item for item in templates if item.get("key") == "command-center"),
        None,
    )
    require(
        command_template is not None,
        "curated command-center template is available",
        observed_http_status=status,
    )
    assert command_template is not None

    csrf_headers = {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf,
    }
    status, body, _headers = request(
        opener,
        base + "/api/v2/control-plane/workspaces/from-template",
        method="POST",
        data=json.dumps(
            {
                "name": "F-04 Template E2E",
                "locale": "ru",
                "theme": "dark",
                "templateKey": command_template["key"],
                "templateVersion": command_template["version"],
            }
        ).encode(),
        headers=csrf_headers,
    )
    templated = json.loads(body) if status == 201 else {}
    require(
        status == 201 and templated.get("activeLayoutVersion") == 1,
        "authenticated POST creates workspace from curated template",
        observed_http_status=status,
    )

    widget = {
        "id": "positions-f04-e2e",
        "key": "portfolio.positions",
        "widgetVersion": 1,
        "column": 0,
        "row": 0,
        "width": 4,
        "height": 3,
        "contextGroup": "market",
        "settingsJson": "{}",
    }
    status, body, _headers = request(
        opener,
        base + "/api/v2/control-plane/workspaces/save",
        method="POST",
        data=json.dumps(
            {"workspaceId": created_id, "baseVersion": 1, "widgets": [widget]}
        ).encode(),
        headers=csrf_headers,
    )
    saved = json.loads(body) if status == 200 else {}
    require(
        status == 200 and saved.get("activeLayoutVersion") == 2,
        "authenticated POST saves workspace layout",
        observed_http_status=status,
    )

    status, body, _headers = request(
        opener,
        base + "/api/v2/control-plane/context",
        method="POST",
        data=json.dumps(
            {
                "workspaceId": created_id,
                "contextGroup": "market",
                "key": "instrument_id",
                "value": "BTC-PERP",
                "sequence": 1,
            }
        ).encode(),
        headers=csrf_headers,
    )
    context = json.loads(body) if status == 200 else {}
    require(
        status == 200
        and len(context.get("deliveries", [])) == 1
        and context["deliveries"][0].get("value") == "BTC-PERP",
        "authenticated POST publishes tenant-scoped workspace context",
        observed_http_status=status,
    )

    status, body, _headers = request(
        opener,
        base + "/api/v2/control-plane/workspaces/restore",
        method="POST",
        data=json.dumps(
            {
                "workspaceId": created_id,
                "baseVersion": 2,
                "targetVersion": 1,
            }
        ).encode(),
        headers=csrf_headers,
    )
    restored = json.loads(body) if status == 200 else {}
    require(
        status == 200 and restored.get("activeLayoutVersion") == 3,
        "authenticated POST restores prior workspace layout",
        observed_http_status=status,
    )

    status, _body, _headers = request(
        opener,
        base + "/api/v2/auth/logout",
        method="POST",
        data=b"{}",
        headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
    )
    require(status in (200, 204), "logout and session revocation")
    status, _body, _headers = request(opener, base + "/api/v2/auth/session")
    require(status == 401, "session invalid after logout")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except E2ECheckFailure as exc:
        print(json.dumps({
            "status": "FAIL",
            "error": "E2ECheckFailure",
            "failed_check": exc.label,
            "observed_http_status": exc.observed_http_status,
            "last_http": LAST_HTTP.copy(),
            "http_history": HTTP_HISTORY.copy(),
        }), flush=True)
        raise SystemExit(1) from None
    except (KeyError, URLError) as exc:
        print(json.dumps({
            "status": "FAIL",
            "error": type(exc).__name__,
            "last_http": LAST_HTTP.copy(),
            "http_history": HTTP_HISTORY.copy(),
        }), flush=True)
        raise SystemExit(1) from exc
    except Exception as exc:
        # Do not emit arbitrary exception text: errors can contain callback
        # query strings or authorization codes. Keep safe request metadata.
        print(json.dumps({
            "status": "FAIL",
            "error": type(exc).__name__,
            "last_http": LAST_HTTP.copy(),
            "http_history": HTTP_HISTORY.copy(),
        }), flush=True)
        raise SystemExit(1) from None
