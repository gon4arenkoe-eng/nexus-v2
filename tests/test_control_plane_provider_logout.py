"""The active logout button must leave the application for provider logout."""

from http.client import HTTPConnection
import json
import shutil
import subprocess

import pytest

from tests.test_bff_http_integration import FakeOidcManager, _start


@pytest.mark.parametrize("fails", [False, True])
def test_active_logout_button_navigates_only_after_success(fails):
    node = shutil.which("node")
    assert node
    harness = r"""
const fs = require('node:fs'), vm = require('node:vm');
const assert = require('node:assert/strict');
const fail = process.argv[1] === 'true';
const controls = [], navigations = [], calls = [], ready = new Map();
function element(tag) {
  const listeners = new Map();
  const item = {tag,style:{},hidden:false,textContent:'',
    setAttribute:()=>{},append:(...items)=>controls.push(...items),
    addEventListener:(name,fn)=>listeners.set(name,fn),listeners};
  return item;
}
const session = {authenticated:true,subject:'alice',
  workspaceId:'tenant-a',csrfToken:'csrf-a'};
const provider = 'https://identity.example.test/realms/nexus/protocol/openid-connect/logout?client_id=nexus&post_logout_redirect_uri=https%3A%2F%2Fapp.example.test%2F';
const window = {
  fetch: async (input, options={}) => {
    calls.push({input,options});
    if (input === '/api/v2/auth/session')
      return {ok:true,status:200,json:async()=>session};
    if (fail) throw new TypeError('synthetic network failure');
    return {ok:true,status:200,json:async()=>({logoutUrl:provider})};
  },dispatchEvent:()=>{},addEventListener:()=>{}
};
const document = {readyState:'loading',getElementById:()=>null,
  createElement:element,body:{append:()=>{}},
  addEventListener:(name,fn)=>ready.set(name,fn)};
const location = {href:'https://app.example.test/',origin:'https://app.example.test',
  assign:url=>navigations.push(url)};
vm.runInContext(fs.readFileSync('apps/web/compiled/auth.js','utf8'),
  vm.createContext({window,document,location,URL,Headers,Request,
    CustomEvent:class {},console}));
(async()=>{
  ready.get('DOMContentLoaded')();
  await window.nexusLoadSession();
  const logout = controls.find(item=>item.textContent==='Выйти');
  assert(logout);
  await logout.listeners.get('click')();
  if (fail) {
    assert.deepEqual(navigations,[]);
    assert(controls.find(item=>item.id==='nexus-auth-status')
      .textContent.includes('Выход не выполнен'));
  } else {
    assert.deepEqual(navigations,[provider]);
    const headers = new Headers(calls.at(-1).options.headers);
    assert.equal(headers.get('Accept'),'application/json');
    assert.equal(headers.get('X-CSRF-Token'),'csrf-a');
    assert.equal(calls.at(-1).options.credentials,'same-origin');
    assert.equal(headers.get('Authorization'),null);
  }
  console.log('PROVIDER_LOGOUT_BUTTON=PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run(
        [node, "-e", harness, str(fails).lower()],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("csrf", [None, "wrong", "session-csrf"])
def test_json_logout_returns_provider_destination_and_revokes_session(monkeypatch, csrf):
    manager = FakeOidcManager()
    manager.active = True
    server, thread = _start(monkeypatch, manager)
    connection = HTTPConnection(*server.server_address, timeout=5)
    try:
        headers = {
            "Accept": "application/json", "Content-Type": "application/json",
            "Cookie": "nexus_session=" + manager.session.session_id,
        }
        if csrf:
            headers["X-CSRF-Token"] = csrf
        connection.request("POST", "/api/v2/auth/logout", body=b"{}", headers=headers)
        response = connection.getresponse()
        body = response.read()
        if csrf != "session-csrf":
            assert response.status == 403
            assert manager.get_session(manager.session.session_id) is not None
            assert response.getheader("Location") is None
            return
        assert response.status == 200
        assert response.getheader("Content-Type") == "application/json"
        assert response.getheader("Cache-Control") == "no-store"
        assert response.getheader("Location") is None
        assert "Max-Age=0" in response.getheader("Set-Cookie")
        assert "HttpOnly" in response.getheader("Set-Cookie")
        assert "Secure" in response.getheader("Set-Cookie")
        assert json.loads(body) == {
            "logoutUrl": "https://identity.example.test/logout",
        }
        assert b"server-only" not in body
        assert manager.get_session(manager.session.session_id) is None
    finally:
        connection.close()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_legacy_logout_does_not_require_a_selected_workspace(monkeypatch):
    from tests.test_bff_http_integration import _call

    manager = FakeOidcManager()
    manager.active = True
    server, thread = _start(monkeypatch, manager)
    try:
        status, body, headers = _call(
            server, "POST", "/api/v2/auth/logout", body={},
            cookie="nexus_session=" + manager.session.session_id,
            csrf=manager.session.csrf_token,
        )
        assert status == 303 and body == b""
        assert dict(headers)["Location"] == "https://identity.example.test/logout"
        assert manager.get_session(manager.session.session_id) is None
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
