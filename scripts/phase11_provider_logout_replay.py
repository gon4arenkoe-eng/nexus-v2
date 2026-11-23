"""Real-provider browser HTTP acceptance, restricted to the local F-04 realm."""

from __future__ import annotations

from html.parser import HTMLParser
from http.cookiejar import CookieJar
import json
import os
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from scripts.phase11_f04_oidc_e2e import (
    E2ECheckFailure,
    LocalKeycloakSecureCookiePolicy,
    LoginFormParser,
    SafeCookieProcessor,
    SafeRedirectHandler,
    _login_reached_bff_callback,
    request,
    require,
)
from scripts.phase11_provider_fixture import BASE, ISSUER, OTHER_WORKSPACE


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LogoutFormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action = ""
        self.inputs = {}
        self.active = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form":
            self.active = True
            self.action = values.get("action", "")
        if tag == "input" and self.active and values.get("name"):
            self.inputs[values["name"]] = values.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.active = False


def _provider_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme == "http" and parsed.netloc == "127.0.0.1:18090"
            and parsed.path.startswith("/realms/nexus-local/"))


def login(username: str, password: str):
    jar = CookieJar(policy=LocalKeycloakSecureCookiePolicy())
    opener = build_opener(SafeCookieProcessor(jar), SafeRedirectHandler())
    status, body, _ = request(opener, BASE + "/auth/login")
    require(status == 200, "provider login page")
    form = LoginFormParser()
    form.feed(body.decode())
    require(bool(form.action) and _provider_url(form.action), "provider login target")
    form.inputs.update(username=username, password=password)
    status, _, _ = request(
        opener, form.action, method="POST",
        data=urlencode(form.inputs).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    require(status == 200 and _login_reached_bff_callback(BASE),
            "real OIDC callback completes")
    status, body, _ = request(opener, BASE + "/api/v2/auth/session")
    data = json.loads(body)
    require(status == 200 and data.get("authenticated") is True,
            "real authenticated cookie session")
    require(not {"access_token", "refresh_token", "id_token"}.intersection(data),
            "browser session excludes OAuth tokens")
    return opener, jar, data


def select(opener, session, workspace):
    return request(
        opener, BASE + "/api/v2/auth/workspace", method="POST",
        data=json.dumps({"workspaceId": workspace}).encode(),
        headers={"Content-Type": "application/json",
                 "X-CSRF-Token": session["csrfToken"]},
    )


def provider_logout(opener, jar, session):
    status, body, headers = request(
        opener, BASE + "/api/v2/auth/logout", method="POST", data=b"{}",
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "X-CSRF-Token": session["csrfToken"]},
    )
    require(status == 200 and not headers.get("Location"),
            "browser receives logout navigation without fetch redirect")
    destination = json.loads(body)["logoutUrl"]
    require(_provider_url(destination), "logout targets the bounded real provider")
    query = parse_qs(urlsplit(destination).query)
    require(set(query) == {"client_id", "post_logout_redirect_uri"},
            "logout navigation excludes OAuth tokens")
    require(query["client_id"] == ["nexus-control-plane"]
            and query["post_logout_redirect_uri"] == [BASE + "/"],
            "logout client and return URI match")
    status, _, _ = request(opener, BASE + "/api/v2/auth/session")
    require(status == 401, "local session revoked before provider navigation")
    status, body, _ = request(opener, destination)
    require(status == 200, "real provider logout page")
    form = LogoutFormParser()
    form.feed(body.decode())
    form_url = urljoin(ISSUER + "/", form.action)
    require(_provider_url(form_url) and "session_code" in form.inputs,
            "real provider confirmation form")
    status, _, _ = request(
        opener, form_url, method="POST", data=urlencode(form.inputs).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    require(status == 200, "real provider logout confirmation completes")
    # A silent authorization request must now require a new login. Looking
    # only at the application's deleted cookie would miss a surviving SSO.
    probe = build_opener(SafeCookieProcessor(jar), NoRedirect())
    auth_query = urlencode({
        "client_id": "nexus-control-plane", "response_type": "code",
        "redirect_uri": BASE + "/auth/callback", "scope": "openid",
        "prompt": "none", "state": "logout-acceptance",
        "code_challenge_method": "S256", "code_challenge": "A" * 43,
    })
    status, _, headers = request(
        probe, ISSUER + "/protocol/openid-connect/auth?" + auth_query,
    )
    target = urlsplit(headers.get("Location", ""))
    require(status in (302, 303) and target.netloc == "127.0.0.1:18082"
            and parse_qs(target.query).get("error") == ["login_required"],
            "provider SSO ended: silent login is rejected")


def main() -> int:
    if os.environ.get("NEXUS_F04_BASE_URL") != BASE:
        raise ValueError("Provider acceptance is restricted to local F-04 services")
    password = os.environ["NEXUS_F04_TEST_PASSWORD"]
    other_password = os.environ["NEXUS_F04_OTHER_PASSWORD"]
    first, first_jar, first_session = login("nexus-e2e-user", password)
    # Logout must work before selecting any workspace.
    require(first_session.get("workspaceId") is None, "no workspace selected")
    provider_logout(first, first_jar, first_session)
    first, first_jar, first_session = login("nexus-e2e-user", password)
    other, other_jar, other_session = login("nexus-e2e-other", other_password)
    require(first_session["subject"] != other_session["subject"],
            "two real provider identities stay distinct")
    require(select(first, first_session, OTHER_WORKSPACE)[0] == 403,
            "first user cannot select the other tenant")
    require(select(other, other_session, "f04-local-workspace")[0] == 403,
            "other user cannot select the first tenant")
    require(select(first, first_session, "f04-local-workspace")[0] == 200,
            "first user's own tenant accepted")
    require(select(other, other_session, OTHER_WORKSPACE)[0] == 200,
            "other user's own tenant accepted")
    status, _, _ = request(
        first, BASE + "/api/v2/auth/logout", method="POST", data=b"{}",
        headers={"Content-Type": "application/json",
                 "X-CSRF-Token": other_session["csrfToken"]},
    )
    require(status == 403, "foreign CSRF token cannot revoke a session")
    for opener in (first, other):
        status, _, _ = request(opener, BASE + "/api/v2/control-plane/overview")
        require(status == 200, "authenticated overview after tenant selection")
    provider_logout(first, first_jar, first_session)
    status, body, _ = request(other, BASE + "/api/v2/auth/session")
    require(status == 200 and json.loads(body)["subject"] == other_session["subject"],
            "other user's session survives independent logout")
    provider_logout(other, other_jar, other_session)
    print("REAL_KEYCLOAK_SESSION_ACCEPTANCE=PASS", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except E2ECheckFailure as exc:
        print(json.dumps({"status": "FAIL", "check": exc.label,
                          "http_status": exc.observed_http_status}), flush=True)
        raise SystemExit(1) from None
    except Exception as exc:
        print(json.dumps({"status": "FAIL", "error": type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
