(() => {
  "use strict";

  const nativeFetch = window.fetch.bind(window);
  let sessionPromise;
  let csrfToken = "";
  const safeMethods = new Set(["GET", "HEAD", "OPTIONS"]);

  function loadSession(force = false) {
    if (force || !sessionPromise) {
      sessionPromise = nativeFetch("/api/v2/auth/session", {
        credentials: "same-origin",
        cache: "no-store",
      }).then(async (response) => {
        if (!response.ok) return null;
        const session = await response.json();
        csrfToken = typeof session.csrfToken === "string" ? session.csrfToken : "";
        return session;
      }).catch(() => null);
    }
    return sessionPromise;
  }

  window.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    const method = (init.method || (input instanceof Request ? input.method : "GET")).toUpperCase();
    const options = { ...init, credentials: "same-origin" };
    if (url.origin === location.origin && url.pathname.startsWith("/api/v2/")
      && !safeMethods.has(method) && url.pathname !== "/api/v2/auth/session") {
      await loadSession();
      const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
      if (csrfToken) headers.set("X-CSRF-Token", csrfToken);
      options.headers = headers;
    }
    const response = await nativeFetch(input, options);
    if (url.pathname !== "/api/v2/auth/session" && [401, 403, 503].includes(response.status)) {
      window.dispatchEvent(new CustomEvent("nexus-auth-error", { detail: response.status }));
    }
    return response;
  };

  function mountControls() {
    if (document.getElementById("nexus-auth-controls")) return;
    const bar = document.createElement("aside");
    bar.id = "nexus-auth-controls";
    Object.assign(bar.style, {
      position: "fixed", zIndex: "10000", right: "12px", bottom: "12px",
      display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap",
      maxWidth: "min(700px, calc(100vw - 24px))", padding: "10px 12px",
      border: "1px solid #65708a", borderRadius: "8px", background: "#151b27",
      color: "#fff", font: "13px sans-serif",
    });
    const status = document.createElement("span");
    status.id = "nexus-auth-status";
    const login = document.createElement("button");
    login.textContent = "Войти";
    login.addEventListener("click", () => { location.assign("/auth/login"); });
    const workspace = document.createElement("input");
    workspace.id = "nexus-workspace-id";
    workspace.placeholder = "Workspace ID";
    workspace.autocomplete = "off";
    workspace.maxLength = 128;
    workspace.setAttribute("aria-label", "Workspace ID");
    const select = document.createElement("button");
    select.textContent = "Выбрать workspace";
    select.addEventListener("click", async () => {
      status.textContent = "Проверка доступа…";
      const response = await window.fetch("/api/v2/auth/workspace", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ workspaceId: workspace.value.trim() }),
      });
      if (response.ok) {
        status.textContent = "Workspace выбран";
        location.reload();
      } else {
        status.textContent = response.status === 403
          ? "Нет доступа к workspace" : "Workspace недоступен";
      }
    });
    const logout = document.createElement("button");
    logout.textContent = "Выйти";
    logout.addEventListener("click", async () => {
      try {
        const response = await window.fetch("/api/v2/auth/logout", {
          method: "POST", headers: { Accept: "application/json" },
        });
        if (!response.ok) throw new Error("logout rejected");
        const result = await response.json();
        const target = new URL(result.logoutUrl || "/", location.origin);
        if (!["http:", "https:"].includes(target.protocol)) {
          throw new Error("invalid logout destination");
        }
        location.assign(target.href);
      } catch {
        status.textContent = "Выход не выполнен: повторите попытку";
      }
    });
    bar.append(status, login, workspace, select, logout);
    document.body.append(bar);
    window.addEventListener("nexus-auth-error", (event) => {
      const code = event.detail;
      status.textContent = code === 401 ? "Сеанс завершён: войдите снова"
        : code === 403 ? "Доступ запрещён" : "Сервис авторизации недоступен";
    });
    loadSession(true).then((session) => {
      login.hidden = Boolean(session);
      workspace.hidden = !session;
      select.hidden = !session;
      logout.hidden = !session;
      status.textContent = session
        ? (session.workspaceId ? `Workspace: ${session.workspaceId}` : "Выберите workspace")
        : "Не выполнен вход";
      if (session?.workspaceId) workspace.value = session.workspaceId;
    });
  }

  // The panel uses the same session reader as these controls so startup,
  // account changes and polling share the server-owned session identity.
  window.nexusLoadSession = loadSession;
  window.nexusSessionReady = loadSession();

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountControls, { once: true });
  } else {
    mountControls();
  }
})();
