"""Exercise the active browser-session bridge and cookie request isolation."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading

import pytest

from apps.core.application.bff_auth import BffSession, OidcConfig
from packages.contracts.http_identity import AuthenticatedPrincipal
import scripts.control_plane_readonly_runtime as runtime


def test_browser_startup_session_refresh_and_csrf_use_the_same_reader():
    node = shutil.which("node")
    assert node
    harness = r"""
const fs = require('node:fs'), vm = require('node:vm');
const assert = require('node:assert/strict');
const calls = [], listeners = new Map();
let session = {authenticated:true,subject:'alice',workspaceId:'tenant-a',csrfToken:'csrf-a'};
const window = {
  fetch: async (input, options) => {
    const url = new URL(typeof input === 'string' ? input : input.url, 'https://app.example.test');
    calls.push({url,options});
    const body = url.pathname === '/api/v2/auth/session' ? session : {ok:true};
    return {ok:body!==null,status:body===null?401:200,json:async()=>body};
  },
  dispatchEvent: () => {},
};
const document = {readyState:'loading',addEventListener:(name,fn)=>listeners.set(name,fn)};
const context = vm.createContext({window,document,console,URL,Headers,Request,
  location:{href:'https://app.example.test/',origin:'https://app.example.test'},
  CustomEvent:class {constructor(name,options){this.type=name;this.detail=options.detail;}}});
vm.runInContext(fs.readFileSync('apps/web/compiled/auth.js','utf8'),context);
(async()=>{
  assert.equal(typeof window.nexusLoadSession,'function');
  assert.equal((await window.nexusSessionReady).subject,'alice');
  await window.fetch('/api/v2/control-plane/workspaces/save',{method:'POST'});
  assert.equal(calls.at(-1).options.headers.get('X-CSRF-Token'),'csrf-a');
  assert.equal(calls.at(-1).options.credentials,'same-origin');
  session={authenticated:true,subject:'bob',workspaceId:'tenant-b',csrfToken:'csrf-b'};
  assert.equal((await window.nexusLoadSession(true)).subject,'bob');
  await window.fetch('/api/v2/control-plane/workspaces/save',{method:'POST'});
  assert.equal(calls.at(-1).options.headers.get('X-CSRF-Token'),'csrf-b');
  await window.fetch('https://elsewhere.example.test/api/v2/save',{method:'POST'});
  assert.equal(calls.at(-1).options.headers,undefined);
  assert.equal(calls.at(-1).options.credentials,'same-origin');
  session=null;
  assert.equal(await window.nexusLoadSession(true),null);
  for(const call of calls){
    const headers=new Headers(call.options.headers);
    assert.equal(headers.get('Authorization'),null);
  }
  assert(listeners.has('DOMContentLoaded'));
  console.log('BROWSER_SESSION_BRIDGE=PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run(
        [node, "-e", harness], capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "BROWSER_SESSION_BRIDGE=PASS" in result.stdout


@pytest.mark.skipif(os.name != "posix", reason="POSIX file-mode guarantee")
def test_session_database_is_private_even_with_a_permissive_umask(tmp_path):
    from tests.test_bff_auth import _manager

    original = os.umask(0o022)
    try:
        manager = _manager(tmp_path)
        path = Path(manager.config.session_db)
        assert path.stat().st_mode & 0o777 == 0o600
        with manager._connect() as connection:
            connection.execute("INSERT INTO bff_transactions VALUES (?, ?, ?, ?, ?)",
                               ("state", "verifier", "nonce", "/", 4_102_444_800))
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(path) + suffix)
                if sidecar.exists():
                    assert sidecar.stat().st_mode & 0o077 == 0
        os.chmod(path, 0o644)
        manager._initialize_db()
        assert path.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(original)


def test_cookie_sessions_remain_independent_under_concurrent_http_requests(monkeypatch):
    class Manager:
        config = OidcConfig(
            issuer="https://identity.example.test", client_id="nexus",
            redirect_uri="https://app.example.test/auth/callback", session_db=":memory:",
        )

        def __init__(self):
            self.sessions = {
                "cookie-a": BffSession("cookie-a", "access-a", "refresh-a", "id-a",
                                       self.config.issuer, "alice", 4_102_444_800, "csrf-a", "tenant-a"),
                "cookie-b": BffSession("cookie-b", "access-b", "refresh-b", "id-b",
                                       self.config.issuer, "bob", 4_102_444_800, "csrf-b", "tenant-b"),
            }

        def get_session(self, sid):
            return self.sessions.get(sid)

        def logout(self, sid):
            self.sessions.pop(sid, None)
            return None

    class Verifier:
        def verify_authorization_header(self, authorization):
            return {"Bearer access-a": AuthenticatedPrincipal("tenant-a", 1),
                    "Bearer access-b": AuthenticatedPrincipal("tenant-b", 2)}[authorization]

    async def authorize(principal, _permission):
        return (principal.workspace_id, principal.user_id) in {("tenant-a", 1), ("tenant-b", 2)}

    async def overview(principal):
        return {"workspace": principal.workspace_id, "user": principal.user_id}

    manager = Manager()
    monkeypatch.setattr(runtime, "_bff", lambda: manager)
    monkeypatch.setattr(runtime, "_authorize_request", authorize)
    monkeypatch.setattr(runtime, "_load_overview", overview)
    server = runtime.ControlPlaneHTTPServer(
        ("127.0.0.1", 0), runtime.ControlPlaneHandler,
        request_identity_verifier=Verifier(),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(cookie, method="GET", path="/api/v2/control-plane/overview", extra=None):
        connection = HTTPConnection(*server.server_address, timeout=5)
        try:
            headers = {"Cookie": "nexus_session=" + cookie, **(extra or {})}
            connection.request(method, path, headers=headers)
            response = connection.getresponse()
            payload = response.read()
            return response.status, json.loads(payload) if payload else None
        finally:
            connection.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(request, ["cookie-a", "cookie-b"] * 4))
        for index, result in enumerate(results):
            assert result == (200, {"workspace": "tenant-a" if index % 2 == 0 else "tenant-b",
                                   "user": 1 if index % 2 == 0 else 2})
        # Browser-supplied headers cannot override the server-owned cookie
        # session. The proxy replaces them with the session's trusted values.
        assert request("cookie-a", extra={"X-Nexus-Workspace": "tenant-b"}) == (200, {"workspace": "tenant-a", "user": 1})
        assert request("cookie-a", extra={"Authorization": "Bearer access-b"}) == (200, {"workspace": "tenant-a", "user": 1})
        assert request("cookie-a", "POST", "/api/v2/auth/logout", {"X-CSRF-Token": "csrf-b"})[0] == 403
        assert request("cookie-a")[0] == 200
        assert request("cookie-a", "POST", "/api/v2/auth/logout", {"X-CSRF-Token": "csrf-a"})[0] == 204
        assert request("cookie-a")[0] == 401
        assert request("cookie-b") == (200, {"workspace": "tenant-b", "user": 2})
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
