import base64
import hashlib
import html
import json
import re
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

from workgate_control.control.http.app import build_http_app
from workgate_control.control.mcp.app import build_mcp, build_mcp_http_app
from workgate_control.control.state import ExecutorTrustRecord
from workgate_control.oauth.core.scopes import default_scope
from workgate_control.oauth.core.state import (
    OAuthState,
    oauth_state,
    use_oauth_state,
)
from workgate_control.oauth.protocol.token_codec import (
    issue_access_token,
    validate_bearer_token,
)
from workgate_control.ui.http.session import (
    has_valid_ui_csrf,
    has_valid_ui_origin,
    ui_request_origin,
    ui_session_claims,
)
from workgate_control.ui.session import (
    UI_CSRF_HEADER,
    UI_SESSION_BINDING_HEADER,
    UI_SESSION_BINDING_PROTOCOL_PREFIX,
    UI_SESSION_BINDING_STORAGE_KEY,
    UI_SESSION_ESTABLISHED_STORAGE_KEY,
    UI_SESSION_UNBOUNDED_SOURCE_TTL_S,
    canonical_ui_origin,
    is_valid_ui_origin,
    issue_ui_session,
    ui_csrf_cookie_name,
    ui_session_cookie_name,
    validate_ui_session,
)
from workgate_core.config.settings import Settings, clear_settings_cache
from workgate_core.tools.catalog import ToolCatalog
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.ids import new_executor_id

UI_SESSION_BINDING = "b" * 43


@pytest.fixture(autouse=True)
def _reset_human_ui_state(tmp_path):
    state = OAuthState(tmp_path / ".oauth-state")
    clear_settings_cache()
    try:
        with use_oauth_state(state):
            yield state
    finally:
        clear_settings_cache()


def _configure_ui(monkeypatch, tmp_path, *, auth_mode="none", **values):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("WORKGATE_AUTH_MODE", auth_mode)
    monkeypatch.setenv("WORKGATE_AGENT_BRIDGE_ENABLED", "false")
    for name, value in values.items():
        monkeypatch.setenv(f"WORKGATE_{name.upper()}", str(value).lower())
    clear_settings_cache()


def test_ui_path_normalization_and_reserved_paths():
    assert Settings(ui_path="/console/").ui_path == "/console"
    assert Settings(ui_path="//human//ui//").ui_path == "/human/ui"

    for value in (
        "ui",
        "/",
        "/../ui",
        "/api",
        "/api/custom",
        "/ui?x=1",
        '/ui"><script>',
        "/控制台",
    ):
        with pytest.raises(ValidationError):
            Settings(ui_path=value)


@pytest.mark.parametrize("auth_mode", ["none", "oauth"])
@pytest.mark.parametrize("ui_path", ["/ui", "/control"])
def test_human_ui_root_redirect(monkeypatch, tmp_path, auth_mode, ui_path):
    _configure_ui(monkeypatch, tmp_path, auth_mode=auth_mode, ui_path=ui_path)
    client = TestClient(build_http_app(), client=("203.0.113.10", 50000))

    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == f"{ui_path}/"
    assert "Workgate WebUI" in client.get("/").text


def test_human_ui_root_redirect_without_runtime(monkeypatch, tmp_path):
    _configure_ui(monkeypatch, tmp_path)
    client = TestClient(build_http_app(tool_catalog=ToolCatalog(())))

    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/ui/"


def test_human_ui_root_redirect_in_mcp_mode(monkeypatch, tmp_path):
    _configure_ui(monkeypatch, tmp_path, auth_mode="oauth")
    client = TestClient(build_mcp_http_app(build_mcp()))

    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/ui/"
    assert client.get("/mcp", follow_redirects=False).status_code == 401


def test_human_ui_shell_is_public_but_api_requires_oauth(monkeypatch, tmp_path):
    _configure_ui(monkeypatch, tmp_path, auth_mode="oauth")
    client = TestClient(build_http_app(), client=("203.0.113.10", 50000))

    index = client.get("/ui")
    assert index.status_code == 200
    assert 'class="app-shell"' in index.text
    assert "<title>Workgate WebUI</title>" in index.text
    assert 'class="app-header"' in index.text
    assert 'id="app-header-navigation"' in index.text
    assert 'id="nav-toggle"' not in index.text
    assert 'id="page-title"' in index.text
    assert 'id="page-location"' not in index.text
    assert 'data-view="console"' not in index.text
    assert (
        '<div id="app-header-navigation" class="header-react"></div>'
        in index.text
    )
    # The navigation is a React-owned component within the existing bundle.
    assert 'class="nav-item"' not in index.text
    assert 'data-app-view="overview"' in index.text
    assert 'id="dashboard-panel"' in index.text
    assert 'id="dashboard-executor"' in index.text
    # The four resource cards and sparklines are React-owned.
    assert (
        '<div class="dashboard-summary" aria-label="Resource usage"></div>'
        in index.text
    )
    assert 'id="dashboard-cpu-trend"' not in index.text
    assert 'id="dashboard-overview-lists"' in index.text
    assert 'id="dashboard-alerts"' not in index.text
    assert 'id="dashboard-activity"' not in index.text
    assert 'id="dashboard-health-root"' in index.text
    assert 'id="dashboard-state"' in index.text
    assert 'class="dashboard-audit-shortcut"' not in index.text
    assert 'id="executors-panel"' in index.text
    assert 'id="executor-list"' in index.text
    assert 'id="executor-inventory-summary"' in index.text
    assert 'class="executor-control-group"' not in index.text
    assert 'id="executor-detail-header-root"' in index.text
    assert 'id="executor-detail-overview-root"' in index.text
    assert 'id="executor-detail-name"' not in index.text
    assert 'id="audit-list"' in index.text
    assert 'id="session-audit-list"' in index.text
    assert "Loading Audit records…" not in index.text
    assert 'id="executor-pair-dialog"' in index.text
    assert 'id="executor-rename-dialog"' in index.text
    assert 'id="executor-revoke-dialog"' in index.text
    assert 'id="terminal-executor"' in index.text
    assert 'id="terminal-xterm"' in index.text
    assert 'id="terminal-keyboard"' in index.text
    assert 'data-terminal-key="ctrl-c"' in index.text

    assert "assets/xterm.css" in index.text
    assert "assets/xterm_bundle.js" in index.text
    assert "opentui" not in index.text.lower()
    assert 'data-view="console"' not in index.text
    assert client.get("/ui/assets/opentui_console.js").status_code == 404
    assert 'id="file-panel"' in index.text
    assert 'id="file-executor"' in index.text
    assert 'id="file-editor-form"' in index.text
    assert 'id="file-copy"' in index.text
    assert 'id="file-move"' in index.text
    assert 'id="file-rename"' in index.text
    assert "Migration status" not in index.text
    assert "WebUI foundation active" not in index.text
    assert "__WORKGATE_UI_PATH__" not in index.text
    assert "__WORKGATE_UI_ASSET_REV__" not in index.text
    asset_revision = re.search(r"assets/web\.js\?v=([0-9a-f]{16})", index.text)
    assert asset_revision is not None
    assert f"assetRevision&quot;:&quot;{asset_revision.group(1)}" in index.text
    assert index.headers["cache-control"] == "no-store"
    csp = index.headers["content-security-policy"]
    assert "script-src 'self' 'wasm-unsafe-eval'" in csp
    assert "'unsafe-eval'" not in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert "frame-ancestors 'none'" in csp
    assert client.get("/ui/callback?code=example").status_code == 200
    xterm_bundle = client.get("/ui/assets/xterm_bundle.js")
    assert xterm_bundle.status_code == 200
    assert xterm_bundle.headers["x-content-type-options"] == "nosniff"
    assert "WorkgateXterm" in xterm_bundle.text
    assert "createImageAddon" in xterm_bundle.text
    assert "WEB_IMAGE_ADDON_OPTIONS" in xterm_bundle.text
    assert "sourceMappingURL" not in xterm_bundle.text
    assert client.get("/ui/assets/xterm.css").status_code == 200
    web_css = client.get("/ui/assets/web.css")
    assert web_css.status_code == 200
    assert "scrollbar-width: thin" in web_css.text
    assert ".terminal-xterm .xterm-viewport" in web_css.text
    license_text = client.get("/ui/assets/xterm.LICENSE.txt")
    assert license_text.status_code == 200
    assert "Permission is hereby granted" in license_text.text
    assert "@xterm/xterm 5.5.0" in license_text.text
    assert "@xterm/addon-fit 0.10.0" in license_text.text
    assert "@xterm/addon-image 0.8.0" in license_text.text
    react_bundle = client.get("/ui/assets/react_files_bundle.js")
    assert react_bundle.status_code == 200
    assert react_bundle.headers["x-content-type-options"] == "nosniff"
    assert "WorkgateReactFiles" in react_bundle.text
    assert "sourceMappingURL" not in react_bundle.text
    react_css = client.get("/ui/assets/react_files_bundle.css")
    assert react_css.status_code == 200
    assert "cdn.svar.dev" not in react_css.text
    react_licenses = client.get("/ui/assets/react_files.LICENSE.txt")
    assert react_licenses.status_code == 200
    assert "@svar-ui/react-filemanager 2.6.0" in react_licenses.text
    assert "React 19.2.0" in react_licenses.text
    assert "WorkgateReactNavigation" in react_bundle.text
    assert "WorkgateReactDashboardResources" in react_bundle.text
    script = client.get("/ui/assets/web.js")
    assert script.status_code == 200
    assert script.headers["x-content-type-options"] == "nosniff"
    bound_ids = set(
        re.findall(r'document\.getElementById\("([^"]+)"\)', script.text)
    )
    html_ids = set(re.findall(r'\bid="([^"]+)"', index.text))
    # The mobile toggle now mounts inside the React header rather than static HTML.
    assert bound_ids <= html_ids | {"nav-toggle"}, sorted(bound_ids - html_ids)
    assert "await Promise.all([" in script.text
    assert 'import(assetUrl("dashboard.js"))' in script.text
    assert 'import(assetUrl("executors.js"))' in script.text
    assert 'import(assetUrl("audit_view.js"))' not in script.text
    assert 'import(assetUrl("audit.js"))' in script.text
    assert 'import(assetUrl("tasks.js"))' in script.text
    assert 'import(assetUrl("terminal.js"))' in script.text
    assert 'import(assetUrl("files.js"))' in script.text
    assert 'import(assetUrl("mobile_navigation.js"))' in script.text
    assert "?v=${assetRevision}" in script.text
    dashboard_script = client.get("/ui/assets/dashboard.js")
    assert dashboard_script.status_code == 200
    assert dashboard_script.headers["x-content-type-options"] == "nosniff"
    assert "export function createDashboardController" in dashboard_script.text
    executors_script = client.get("/ui/assets/executors.js")
    assert executors_script.status_code == 200
    assert executors_script.headers["x-content-type-options"] == "nosniff"
    assert "export function createExecutorsController" in executors_script.text
    assert "mountExecutorDetail" in script.text
    assert "detailView.renderDetails" in executors_script.text
    assert "detailView.renderControls" in executors_script.text
    assert "executorDetailRuntimeOwner" not in executors_script.text
    assert 'executorAction("reset")' in executors_script.text
    assert '"resume" : "drain"' in executors_script.text
    assert "WorkgateReactAuditDetails" in react_bundle.text
    assert "WorkgateReactTaskLists" in react_bundle.text
    assert "WorkgateReactTaskDetails" in react_bundle.text
    assert "WorkgateReactTaskPlan" in react_bundle.text
    assert "WorkgateReactSessionIntegrations" in react_bundle.text
    assert "WorkgateReactTerminalRail" in react_bundle.text
    assert "WorkgateReactFilesNavigation" in react_bundle.text
    assert "WorkgateReactFilesPreview" in react_bundle.text
    assert "WorkgateReactExecutorManagement" in react_bundle.text
    assert "WorkgateReactExecutorTopology" in react_bundle.text
    assert "WorkgateReactExecutorMcpEditor" in react_bundle.text
    assert "mountAuditDetails" in script.text
    assert "auditDetailViews" in script.text
    assert "mountAuditLists" in script.text
    assert "mountAuditLists" in client.get("/ui/assets/audit.js").text
    assert "mountAuditLists" in client.get("/ui/assets/tasks.js").text
    assert "mountFilesPreview" in script.text
    assert "mountExecutorManagement" in script.text
    assert "mountTopology" in script.text
    assert "mountExecutorMcpEditor" in script.text
    assert "mountTaskLists" in script.text
    assert "mountTaskLists" in client.get("/ui/assets/tasks.js").text
    assert "mountTaskDetails" in script.text
    assert "mountTaskDetails" in client.get("/ui/assets/tasks.js").text
    assert "mountTaskPlan" in script.text
    assert "mountSessionIntegrations" in script.text
    assert "mountTerminalRail" in script.text
    assert "mountFilesNavigation" in script.text
    assert "mountFilesNavigation" in client.get("/ui/assets/files.js").text
    assert (
        "fileBreadcrumbs.replaceChildren"
        not in client.get("/ui/assets/files.js").text
    )
    assert "mountTerminalRail" in client.get("/ui/assets/terminal.js").text
    assert (
        "terminalList.replaceChildren"
        not in client.get("/ui/assets/terminal.js").text
    )
    assert (
        "mountSessionIntegrations"
        in client.get("/ui/assets/session_integrations.js").text
    )
    assert (
        "replaceChildren"
        not in client.get("/ui/assets/session_integrations.js").text
    )
    assert "mountTaskPlan" in client.get("/ui/assets/tasks.js").text
    assert (
        "todoList.replaceChildren" not in client.get("/ui/assets/tasks.js").text
    )
    assert (
        "taskList.replaceChildren" not in client.get("/ui/assets/tasks.js").text
    )
    assert (
        "sessionList.replaceChildren"
        not in client.get("/ui/assets/tasks.js").text
    )
    audit_script = client.get("/ui/assets/audit.js")
    assert audit_script.status_code == 200
    assert audit_script.headers["x-content-type-options"] == "nosniff"
    assert "export function createAuditController" in audit_script.text
    tasks_script = client.get("/ui/assets/tasks.js")
    assert tasks_script.status_code == 200
    assert tasks_script.headers["x-content-type-options"] == "nosniff"
    assert "export function createTasksController" in tasks_script.text
    terminal_script = client.get("/ui/assets/terminal.js")
    assert terminal_script.status_code == 200
    assert terminal_script.headers["x-content-type-options"] == "nosniff"
    assert "export function createTerminalController" in terminal_script.text
    files_script = client.get("/ui/assets/files.js")
    assert files_script.status_code == 200
    assert files_script.headers["x-content-type-options"] == "nosniff"
    assert "export function createFilesController" in files_script.text
    mobile_script = client.get("/ui/assets/mobile_navigation.js")
    assert mobile_script.status_code == 200
    assert mobile_script.headers["x-content-type-options"] == "nosniff"
    assert "export function createMobileNavigation" in mobile_script.text
    assert 'code_challenge_method", "S256"' in script.text
    assert "crypto.subtle.digest" in script.text
    assert 'resource: String(oauth.resource || "")' in script.text
    assert "pending.redirectUri === callbackUrl()" in script.text
    assert "OAuth issuer verification failed" in script.text
    assert "function setActiveView" in script.text
    assert "history.pushState" in script.text
    assert "response.status === 401" in script.text
    assert (
        "response.status === 401 || response.status === 403" not in script.text
    )
    assert "payload.message || payload.detail" in script.text
    assert "controllerState.generation" in dashboard_script.text
    assert (
        "requestedExecutor !== controllerState.executorId"
        in dashboard_script.text
    )
    assert "refreshDashboardInBackground" in dashboard_script.text
    assert "request(dashboardQueryPath())" in dashboard_script.text
    assert (
        "renderResources(system, controllerState.history"
        in dashboard_script.text
    )
    # Dashboard and Executor details share the React resource renderer.
    assert "export function renderResourceCards" not in dashboard_script.text
    assert "mountDashboardResources" in executors_script.text
    assert "dashboardNumber" in dashboard_script.text
    assert "mountOverviewLists" in script.text
    assert "mountDashboardHealth" in script.text
    assert "mountExecutorInventory" in script.text
    assert (
        "inventoryView.renderList(entries, state.selectedId)"
        in executors_script.text
    )
    assert "executorList.querySelector" not in executors_script.text
    assert "healthView.renderSnapshot(payload)" in dashboard_script.text
    assert "dashboardHealthCard" not in dashboard_script.text
    assert "renderOverviewExecutors" in dashboard_script.text
    assert "renderOverviewTasks(tasks)" in dashboard_script.text
    assert "dashboardListItem" not in dashboard_script.text
    assert "renderSystemDetails(payload)" in dashboard_script.text
    assert "renderSystemDetails(null)" in dashboard_script.text
    assert "mountDashboardSystem" in script.text
    assert "setDashboardBar" not in dashboard_script.text
    assert 'request("/executors")' in executors_script.text
    assert (
        "request(`/pair?code=${encodeURIComponent(code)}`)"
        in executors_script.text
    )
    assert 'void pairDecision("approve")' in executors_script.text
    assert 'void pairDecision("deny")' in executors_script.text
    assert 'request("/executors/rename"' in executors_script.text
    assert 'request("/executors/revoke"' in executors_script.text
    assert "credential" not in executors_script.text.lower()
    assert "innerHTML" not in script.text
    assert "controllerState.terminalExecutorStates" in terminal_script.text
    assert (
        "requestedExecutor !== controllerState.terminalExecutorId"
        in terminal_script.text
    )
    assert (
        "new URL(`/stream/${encodeURIComponent(streamId)}`"
        in terminal_script.text
    )
    assert "/ws/terminals/" not in terminal_script.text
    assert "snapshot" not in terminal_script.text
    assert "workgate-stream-token.${token}" in terminal_script.text
    assert 'terminalAction("attach"' in terminal_script.text
    assert 'socket.binaryType = "arraybuffer"' in terminal_script.text
    assert "controllerState.terminalReady" in terminal_script.text
    assert "activateTerminalMode" in terminal_script.text
    assert "sendTerminalBytes" in terminal_script.text
    assert "offset += 65536" in terminal_script.text
    assert "registerOscHandler(8" in terminal_script.text
    assert "createImageAddon" in terminal_script.text
    assert terminal_script.text.index("loadAddon(api.createImageAddon())") < (
        terminal_script.text.index(
            "controllerState.terminalFitAddon = new api.FitAddon()"
        )
    )
    assert "allowNonHttpProtocols: false" in terminal_script.text
    assert (
        "controllerState.terminalSocketExecutorId === controllerState.terminalExecutorId"
        in terminal_script.text
    )
    assert "bridge_id" not in terminal_script.text
    assert "const terminalSpecialKeys = Object.freeze" in terminal_script.text
    assert "const terminalHistoryLimit = 100;" in terminal_script.text
    assert "navigateTerminalHistory" in terminal_script.text
    assert "controllerState.filePreviewGeneration" in files_script.text
    assert (
        "generation !== controllerState.filePreviewGeneration"
        in files_script.text
    )
    assert "controllerState.fileListGeneration" in files_script.text
    assert (
        "requestedExecutor !== controllerState.fileExecutorId"
        in files_script.text
    )
    assert 'fileQuery("/files/preview"' in files_script.text
    assert "executor_id: controllerState.fileExecutorId" in files_script.text
    assert "renderFileExecutors" in files_script.text
    assert "controllerState.fileMutations" in files_script.text
    assert 'stageFileClipboard("copy")' in files_script.text
    assert 'stageFileClipboard("move")' in files_script.text
    assert "fileAction(clipboard.mode" in files_script.text
    assert 'fileAction("rename"' in files_script.text
    assert 'request("/files/upload/start"' in files_script.text
    assert "request(`${endpoint}/chunk`" in files_script.text
    assert "request(`${endpoint}/finish`" in files_script.text
    assert "request(`${endpoint}/abort`" in files_script.text
    protected = client.get("/api/ui/bootstrap")
    assert protected.status_code == 401


def test_disabled_auth_ignores_stale_ui_session_cookie(monkeypatch, tmp_path):
    base_url = "https://workgate.example"
    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="oauth",
        base_url=base_url,
    )
    bearer = issue_access_token(
        client_id="stale-session-test",
        scope=default_scope(),
        resource=f"{base_url}/mcp",
    )
    session_token, _, _ = issue_ui_session(
        validate_bearer_token(bearer), UI_SESSION_BINDING
    )

    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="none",
        base_url=base_url,
    )
    client = TestClient(
        build_http_app(),
        base_url=base_url,
        client=("203.0.113.10", 50000),
    )
    response = client.get(
        "/api/ui/bootstrap",
        headers={
            "Cookie": f"{ui_session_cookie_name(base_url)}={session_token}",
            "Origin": base_url,
        },
    )

    assert response.status_code == 200
    assert response.json()["data"]["executor_targets"] == []


def test_direct_localhost_bypass_ignores_ui_session_cookies(
    monkeypatch, tmp_path
):
    base_url = "https://workgate.example"
    transport_url = "http://127.0.0.1:8765"
    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="oauth",
        mode="http",
        base_url=base_url,
        auth_bypass_localhost=True,
    )
    client = TestClient(
        build_http_app(),
        base_url=transport_url,
        client=("127.0.0.1", 50000),
    )
    cookie_name = ui_session_cookie_name(base_url)

    invalid = client.get(
        "/api/ui/bootstrap",
        headers={"Cookie": f"{cookie_name}=not-a-jwt"},
    )
    assert invalid.status_code == 200

    bearer = issue_access_token(
        client_id="localhost-bypass-test",
        scope="shell:read",
        resource=f"{base_url}/mcp",
    )
    session_token, _, _ = issue_ui_session(
        validate_bearer_token(bearer), UI_SESSION_BINDING
    )
    reduced_scope = client.get(
        "/api/ui/executors",
        headers={
            "Cookie": f"{cookie_name}={session_token}",
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert reduced_scope.status_code == 200

    proxied = TestClient(
        build_http_app(),
        base_url=base_url,
        client=("127.0.0.1", 50000),
    )
    assert (
        proxied.get(
            "/api/ui/bootstrap",
            headers={"Cookie": f"{cookie_name}=not-a-jwt"},
        ).status_code
        == 401
    )


@pytest.mark.parametrize(
    ("browser_origin", "transport_origin"),
    (
        (
            "https://workgate.example",
            "https://workgate.example",
        ),
        ("http://localhost:8765", "http://localhost:8765"),
        (
            "https://workgate.example",
            "http://workgate.example",
        ),
    ),
    ids=("issuer-origin", "loopback-ui-origin", "tls-terminating-proxy"),
)
def test_browser_oauth_pkce_flow_reaches_authenticated_ui(
    monkeypatch, tmp_path, browser_origin, transport_origin
):
    base_url = "https://workgate.example"
    admin_pin = "12345678"
    oauth_state().clients.clear()
    oauth_state().codes.clear()
    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="oauth",
        base_url=base_url,
        oauth_admin_pin=admin_pin,
    )
    client = TestClient(
        build_http_app(),
        base_url=transport_origin,
        client=("203.0.113.10", 50000),
    )

    index = client.get("/ui")
    match = re.search(r'data-workgate-config="([^"]+)"', index.text)
    assert match is not None
    runtime = json.loads(html.unescape(match.group(1)))
    assert runtime["oauth"] == {
        "issuer": base_url,
        "resource": f"{base_url}/mcp",
        "scope": (
            "shell:read shell:write shell:execute git:write "
            "file:share executor:use browser:use gui:use audit:read audit:full"
        ),
        "registrationEndpoint": "/oauth/register",
        "authorizationEndpoint": "/oauth/authorize",
        "tokenEndpoint": "/oauth/token",
        "sessionOAuthEndpoint": "/api/ui/session/oauth",
        "sessionTokenEndpoint": "/api/ui/session/token",
        "sessionLogoutEndpoint": "/api/ui/session/logout",
    }
    csrf_cookie_name = ui_csrf_cookie_name(browser_origin)
    session_cookie_name = ui_session_cookie_name(browser_origin)
    assert runtime["csrfCookieName"] == csrf_cookie_name
    assert runtime["csrfHeaderName"] == UI_CSRF_HEADER
    assert runtime["sessionBindingHeaderName"] == UI_SESSION_BINDING_HEADER
    assert (
        runtime["sessionBindingProtocolPrefix"]
        == UI_SESSION_BINDING_PROTOCOL_PREFIX
    )
    assert runtime["sessionBindingStorageKey"] == UI_SESSION_BINDING_STORAGE_KEY
    assert (
        runtime["sessionEstablishedStorageKey"]
        == UI_SESSION_ESTABLISHED_STORAGE_KEY
    )

    invalid_session = client.get(
        "/api/ui/bootstrap",
        headers={
            "Cookie": f"{session_cookie_name}=not-a-jwt",
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert invalid_session.status_code == 401
    assert invalid_session.json()["detail"] == "Invalid WebUI session"

    callback = f"{browser_origin}/ui/callback"
    registration = client.post(
        "/oauth/register",
        json={
            "client_name": "Workgate WebUI",
            "redirect_uris": [callback],
        },
    )
    assert registration.status_code == 201
    client_id = registration.json()["client_id"]

    verifier = "browser-pkce-verifier-" + "x" * 48
    challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    state = "browser-oauth-state"
    authorization = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": callback,
        "scope": runtime["oauth"]["scope"],
        "resource": runtime["oauth"]["resource"],
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    approval_page = client.get("/oauth/authorize", params=authorization)
    assert approval_page.status_code == 200
    assert ">Approve<" in approval_page.text

    approved = client.post(
        "/oauth/authorize",
        data={**authorization, "pin": admin_pin},
        follow_redirects=False,
    )
    assert approved.status_code == 302
    redirect = urlparse(approved.headers["location"])
    query = parse_qs(redirect.query)
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == callback
    assert query["state"] == [state]
    assert query["iss"] == [runtime["oauth"]["issuer"]]
    assert client.get(approved.headers["location"]).status_code == 200

    exchange = client.post(
        "/api/ui/session/oauth",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "client_id": client_id,
            "redirect_uri": callback,
            "resource": runtime["oauth"]["resource"],
            "code_verifier": verifier,
        },
        headers={
            "Origin": browser_origin,
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert exchange.status_code == 200
    assert exchange.json()["ok"] is True
    assert "access_token" not in exchange.text
    assert (
        exchange.json()["data"]["expires_in"]
        == UI_SESSION_UNBOUNDED_SOURCE_TTL_S
    )
    set_cookies = exchange.headers.get_list("set-cookie")
    session_cookie = next(
        value
        for value in set_cookies
        if value.startswith(f"{session_cookie_name}=")
    )
    csrf_cookie = next(
        value
        for value in set_cookies
        if value.startswith(f"{csrf_cookie_name}=")
    )
    assert "HttpOnly" in session_cookie
    assert "HttpOnly" not in csrf_cookie
    for value in (session_cookie, csrf_cookie):
        max_age_match = re.search(r"Max-Age=(\d+)", value)
        assert max_age_match is not None
        assert (
            UI_SESSION_UNBOUNDED_SOURCE_TTL_S - 10
            <= int(max_age_match.group(1))
            <= UI_SESSION_UNBOUNDED_SOURCE_TTL_S
        )
        assert "Path=/" in value
        assert "SameSite=strict" in value
        if browser_origin.startswith("https://"):
            assert "Secure" in value
        else:
            assert "Secure" not in value

    session_value = client.cookies.get(session_cookie_name)
    csrf_token = client.cookies.get(csrf_cookie_name)
    assert session_value
    assert csrf_token
    cookie_header = (
        f"{session_cookie_name}={session_value}; "
        f"{csrf_cookie_name}={csrf_token}"
    )

    bootstrap = client.get(
        "/api/ui/bootstrap",
        headers={
            "Cookie": cookie_header,
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert bootstrap.status_code == 200
    assert bootstrap.json()["data"]["executor_targets"] == []

    csrf_rejected = client.post(
        "/api/ui/terminals/start",
        json={},
        headers={
            "Cookie": cookie_header,
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert csrf_rejected.status_code == 403
    task_csrf_rejected = client.post(
        "/api/ui/tasks/block",
        json={"task_id": "task_abcdefghijklmnopqrstuv"},
        headers={
            "Cookie": cookie_header,
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert task_csrf_rejected.status_code == 403
    assert task_csrf_rejected.json()["detail"] == "WebUI CSRF validation failed"
    assert csrf_rejected.json()["detail"] == "WebUI CSRF validation failed"

    unrelated = client.post("/tools/list_persistent_shells", json={})
    assert unrelated.status_code == 401

    renewal_headers = {
        "Cookie": cookie_header,
        "Origin": browser_origin,
        UI_CSRF_HEADER: csrf_token,
        UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
    }
    assert (
        client.post(
            "/api/ui/session/renew",
            headers={**renewal_headers, "Origin": "https://wrong.invalid"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/ui/session/renew",
            headers={**renewal_headers, UI_CSRF_HEADER: "wrong"},
        ).status_code
        == 403
    )
    renewed = client.post("/api/ui/session/renew", headers=renewal_headers)
    assert renewed.status_code == 200
    assert renewed.json()["data"] == {"renewed": True}
    assert any(
        "Max-Age=" in header
        for header in renewed.headers.get_list("set-cookie")
    )
    # Both the old and newly signed cookie share a single revocable identity.
    new_session = client.cookies.get(session_cookie_name)
    assert new_session
    # A durable state read failure is not a successful revocation. Recovery
    # permits a real logout, which must invalidate both signed cookies.
    from workgate_control.ui.session_registry import WebAuthStore

    def inaccessible(self, identity):
        raise OSError("unavailable registry")

    with monkeypatch.context() as unavailable:
        unavailable.setattr(WebAuthStore, "session", inaccessible)
        failed_logout = client.post(
            "/api/ui/session/logout", headers=renewal_headers
        )
        assert failed_logout.status_code == 503
        assert not failed_logout.headers.get_list("set-cookie")
        assert (
            client.post(
                "/api/ui/session/renew", headers=renewal_headers
            ).status_code
            == 503
        )

    logout = client.post(
        "/api/ui/session/logout",
        headers={
            "Cookie": cookie_header,
            "Origin": browser_origin,
            UI_CSRF_HEADER: csrf_token,
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert logout.status_code == 200
    assert client.get("/api/ui/bootstrap").status_code == 401
    for token in (session_value, new_session):
        replay = client.get(
            "/api/ui/bootstrap",
            headers={
                "Cookie": f"{session_cookie_name}={token}",
                UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
            },
        )
        assert replay.status_code == 401
    assert (
        client.post(
            "/api/ui/session/renew", headers=renewal_headers
        ).status_code
        == 401
    )


def test_ui_session_token_is_cryptographically_isolated_from_oauth_bearer(
    monkeypatch, tmp_path
):
    base_url = "https://workgate.example"
    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="oauth",
        base_url=base_url,
    )
    bearer = issue_access_token(
        client_id="browser-test",
        scope=default_scope(),
        resource=f"{base_url}/mcp",
    )
    bearer_claims = validate_bearer_token(bearer)
    session_token, csrf_token, max_age = issue_ui_session(
        bearer_claims, UI_SESSION_BINDING
    )

    assert csrf_token
    assert max_age is not None and 3590 <= max_age <= 3600
    assert validate_ui_session(session_token, UI_SESSION_BINDING)[
        "client_id"
    ] == ("browser-test")
    with pytest.raises(jwt.InvalidTokenError):
        validate_ui_session(session_token, "w" * 43)
    with pytest.raises(jwt.PyJWTError):
        validate_bearer_token(session_token)
    with pytest.raises(jwt.PyJWTError):
        validate_ui_session(bearer, UI_SESSION_BINDING)

    browser_origin = "http://localhost:8765"
    origin_session, _, _ = issue_ui_session(
        bearer_claims,
        UI_SESSION_BINDING,
        browser_origin,
    )
    assert (
        validate_ui_session(
            origin_session,
            UI_SESSION_BINDING,
            browser_origin,
        )["client_id"]
        == "browser-test"
    )
    with pytest.raises(jwt.InvalidAudienceError):
        validate_ui_session(origin_session, UI_SESSION_BINDING, base_url)

    short_expiry = int(time.time()) + 90
    short_token, _, short_max_age = issue_ui_session(
        {**bearer_claims, "exp": short_expiry}, UI_SESSION_BINDING
    )
    assert short_max_age is not None and 1 <= short_max_age <= 90
    assert (
        validate_ui_session(short_token, UI_SESSION_BINDING)["exp"]
        == short_expiry
    )

    with pytest.raises(jwt.ExpiredSignatureError):
        issue_ui_session(
            {**bearer_claims, "exp": int(time.time()) - 1},
            UI_SESSION_BINDING,
        )


def test_ui_session_remains_persistent_for_unbounded_bearer(
    monkeypatch, tmp_path
):
    base_url = "https://workgate.example"
    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="oauth",
        base_url=base_url,
        oauth_access_token_ttl_s=0,
    )
    bearer = issue_access_token(
        client_id="unbounded-browser-test",
        scope=default_scope(),
        resource=f"{base_url}/mcp",
    )
    bearer_claims = validate_bearer_token(bearer)
    assert "exp" not in bearer_claims

    session_token, _, max_age = issue_ui_session(
        bearer_claims, UI_SESSION_BINDING
    )
    assert max_age == UI_SESSION_UNBOUNDED_SOURCE_TTL_S
    session_claims = validate_ui_session(session_token, UI_SESSION_BINDING)
    assert session_claims["exp"] - session_claims["iat"] == (
        UI_SESSION_UNBOUNDED_SOURCE_TTL_S
    )

    client = TestClient(
        build_http_app(),
        base_url=base_url,
        client=("203.0.113.10", 50000),
    )
    response = client.post(
        "/api/ui/session/token",
        headers={
            "Origin": base_url,
            "Authorization": f"Bearer {bearer}",
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert response.status_code == 200
    cookies = response.headers.get_list("set-cookie")
    assert len(cookies) == 2
    assert all(
        f"Max-Age={UI_SESSION_UNBOUNDED_SOURCE_TTL_S}" in cookie
        for cookie in cookies
    )


def test_ui_cookie_names_are_isolated_by_full_origin():
    first_origin = "https://workgate.example:8443"
    second_origin = "https://workgate.example:9443"

    assert ui_session_cookie_name(first_origin) != ui_session_cookie_name(
        second_origin
    )
    assert ui_csrf_cookie_name(first_origin) != ui_csrf_cookie_name(
        second_origin
    )
    assert ui_session_cookie_name(
        f"{first_origin}/ui"
    ) == ui_session_cookie_name(first_origin)
    assert ui_csrf_cookie_name(f"{first_origin}/ui") == ui_csrf_cookie_name(
        first_origin
    )


def test_ui_origins_use_browser_canonicalization(monkeypatch, tmp_path):
    configured = "HTTPS://Workgate.Example:443/ui"
    canonical = "https://workgate.example"
    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="oauth",
        base_url=configured,
    )

    assert canonical_ui_origin(configured) == canonical
    assert canonical_ui_origin("http://Example.COM:80") == "http://example.com"
    assert canonical_ui_origin("https://faß.de") == "https://xn--fa-hia.de"
    assert canonical_ui_origin("https://xn--fa-hia.de") == (
        "https://xn--fa-hia.de"
    )
    assert canonical_ui_origin("https://例え.テスト") == (
        "https://xn--r8jz45g.xn--zckzah"
    )
    assert canonical_ui_origin("http://127.1:8765") == ("http://127.0.0.1:8765")
    assert canonical_ui_origin("http://0x7f.1") == "http://127.0.0.1"
    assert canonical_ui_origin("http://0177.1") == "http://127.0.0.1"
    assert canonical_ui_origin("http://2130706433") == "http://127.0.0.1"
    with pytest.raises(ValueError):
        canonical_ui_origin("http://256.1.1.1")
    with pytest.raises(ValueError):
        canonical_ui_origin("http://1.2.3.4.5")
    assert canonical_ui_origin("https://[2001:0DB8::1]:443") == (
        "https://[2001:db8::1]"
    )
    assert is_valid_ui_origin(canonical)
    assert is_valid_ui_origin("https://WORKGATE.EXAMPLE:443")
    assert not is_valid_ui_origin("https://workgate.example:444")
    assert not is_valid_ui_origin("null")
    assert ui_session_cookie_name(configured) == ui_session_cookie_name(
        canonical
    )
    assert ui_csrf_cookie_name(configured) == ui_csrf_cookie_name(canonical)


def test_malformed_ui_host_cannot_establish_cookie_authentication(
    monkeypatch, tmp_path
):
    _configure_ui(monkeypatch, tmp_path, auth_mode="oauth")
    request = Request(
        {
            "type": "http",
            "scheme": "https",
            "method": "POST",
            "path": "/api/ui/session/logout",
            "headers": [
                (b"host", b"admin.example/attacker"),
                (b"origin", b"https://admin.example"),
            ],
            "query_string": b"",
        }
    )
    with pytest.raises(ValueError, match="Invalid WebUI request host"):
        ui_request_origin(request)
    assert not has_valid_ui_origin(request)
    with pytest.raises(
        jwt.InvalidTokenError, match="Invalid WebUI request origin"
    ):
        ui_session_claims(request)
    assert not has_valid_ui_csrf(request, {})


def test_ui_session_cookie_cannot_be_replayed_without_origin_binding(
    monkeypatch, tmp_path
):
    base_url = "https://workgate.example:8443"
    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="oauth",
        base_url=base_url,
    )
    bearer = issue_access_token(
        client_id="sibling-port-test",
        scope=default_scope(),
        resource=f"{base_url}/mcp",
    )
    session_token, _, _ = issue_ui_session(
        validate_bearer_token(bearer), UI_SESSION_BINDING
    )
    cookie = f"{ui_session_cookie_name(base_url)}={session_token}"
    client = TestClient(
        build_http_app(),
        base_url=base_url,
        client=("203.0.113.10", 50000),
    )

    stolen_cookie_headers = {"Cookie": cookie, "Origin": base_url}
    assert (
        client.get(
            "/api/ui/bootstrap", headers=stolen_cookie_headers
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/api/ui/bootstrap",
            headers={
                **stolen_cookie_headers,
                UI_SESSION_BINDING_HEADER: "w" * 43,
            },
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/api/ui/bootstrap",
            headers={
                **stolen_cookie_headers,
                UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
            },
        ).status_code
        == 200
    )


def test_existing_bearer_can_be_converted_without_exposing_it_to_storage(
    monkeypatch, tmp_path
):
    base_url = "https://workgate.example"
    _configure_ui(
        monkeypatch,
        tmp_path,
        auth_mode="oauth",
        base_url=base_url,
    )
    client = TestClient(
        build_http_app(),
        base_url=base_url,
        client=("203.0.113.10", 50000),
    )
    token = issue_access_token(
        client_id="manual-browser-test",
        scope=default_scope(),
        resource=f"{base_url}/mcp",
    )

    rejected = client.post(
        "/api/ui/session/token",
        headers={
            "Origin": "https://attacker.example",
            "Authorization": f"Bearer {token}",
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert rejected.status_code == 403

    missing_binding = client.post(
        "/api/ui/session/token",
        headers={"Origin": base_url, "Authorization": f"Bearer {token}"},
    )
    assert missing_binding.status_code == 400
    assert missing_binding.json()["detail"] == "Invalid WebUI session binding"

    converted = client.post(
        "/api/ui/session/token",
        headers={
            "Origin": base_url,
            "Authorization": f"Bearer {token}",
            UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING,
        },
    )
    assert converted.status_code == 200
    assert token not in converted.text
    assert "access_token" not in converted.text
    assert (
        client.get(
            "/api/ui/bootstrap",
            headers={UI_SESSION_BINDING_HEADER: UI_SESSION_BINDING},
        ).status_code
        == 200
    )
    assert client.get("/api/ui/bootstrap").status_code == 401
    assert (
        client.get(
            "/api/ui/bootstrap",
            headers={UI_SESSION_BINDING_HEADER: "w" * 43},
        ).status_code
        == 401
    )


def test_removed_native_ui_token_does_not_bypass_oauth(monkeypatch, tmp_path):
    _configure_ui(monkeypatch, tmp_path, auth_mode="oauth")
    headers = {"x-workgate-ui-token": "obsolete-credential-" * 5}
    loopback = TestClient(build_http_app(), client=("127.0.0.1", 50000))
    assert loopback.get("/api/ui/bootstrap", headers=headers).status_code == 401
    assert (
        loopback.post(
            "/tools/list_persistent_shells", headers=headers, json={}
        ).status_code
        == 401
    )
    remote = TestClient(build_http_app(), client=("203.0.113.10", 50000))
    assert remote.get("/api/ui/bootstrap", headers=headers).status_code == 401
    assert not (tmp_path / ".state" / "ui" / "local-token").exists()


def test_human_ui_custom_mount_and_bootstrap(monkeypatch, tmp_path):
    _configure_ui(monkeypatch, tmp_path, ui_path="/control")
    client = TestClient(build_http_app())

    assert client.get("/ui").status_code == 404
    index = client.get("/control")
    assert index.status_code == 200
    assert re.search(
        r'href="/control/assets/web\.css\?v=[0-9a-f]{16}"', index.text
    )
    assert re.search(
        r'src="/control/assets/syntax_highlight\.js\?v=[0-9a-f]{16}"',
        index.text,
    )
    match = re.search(r'data-workgate-config="([^"]+)"', index.text)
    assert match is not None
    runtime = json.loads(html.unescape(match.group(1)))
    assert runtime["oauth"] is None

    payload = client.get("/api/ui/bootstrap").json()["data"]
    assert payload["ui"] == {
        "path": "/control",
        "api_prefix": "/api/ui",
        "auth_mode": "none",
        "features": {
            "dashboard": True,
            "executors": True,
            "terminals": True,
            "files": True,
            "file_preview": True,
            "syntax_highlighting": True,
            "audit_image_preview": True,
            "file_editor": True,
            "file_upload": True,
            "file_mkdir": True,
            "file_clipboard": True,
            "file_copy": True,
            "file_move": True,
            "file_rename": True,
            "sessions": True,
            "todos": True,
            "audit": True,
            "hosted_chat": True,
        },
    }
    assert payload["executor_counts"] == {"online": 0, "offline": 0, "total": 0}
    assert payload["executor_targets"] == []


def test_human_ui_can_be_disabled(monkeypatch, tmp_path):
    _configure_ui(monkeypatch, tmp_path, ui_enabled=False)
    client = TestClient(build_http_app())

    assert client.get("/", follow_redirects=False).status_code == 404
    assert client.get("/ui").status_code == 404
    assert client.get("/api/ui/bootstrap").status_code == 404


def test_bootstrap_includes_trusted_offline_executor(monkeypatch, tmp_path):
    _configure_ui(monkeypatch, tmp_path)
    app = build_http_app()
    credential = new_executor_credential()
    executor_id = new_executor_id()
    with TestClient(app) as client:
        app.state.control_runtime.control_state.put_executor(
            ExecutorTrustRecord(
                executor_id=executor_id,
                name="executor-a",
                credential_verifier=executor_credential_verifier(credential),
                created_at=1,
            )
        )
        payload = client.get("/api/ui/bootstrap").json()["data"]

    assert payload["executor_counts"] == {"online": 0, "offline": 1, "total": 1}
    assert payload["executor_targets"] == [
        {
            "executor_id": executor_id,
            "name": "executor-a",
            "status": "offline",
            "default_workdir": "",
            "last_seen_at": None,
            "last_seen_age_s": None,
            "queue_depth": 0,
            "capabilities": [],
            "runtime": None,
        }
    ]


def test_webui_theme_assets_follow_strict_script_csp(monkeypatch, tmp_path):
    _configure_ui(monkeypatch, tmp_path)
    client = TestClient(build_http_app())
    response = client.get("/ui/")
    assert response.status_code == 200
    assert "script-src 'self'" in response.headers["content-security-policy"]
    html = response.text
    # Theme preferences are now React-owned; the synchronous theme bootstrap
    # still runs from the head before the first paint.
    assert 'id="appearance-mode"' not in html
    react = client.get("/ui/assets/react_files_bundle.js")
    assert react.status_code == 200
    assert "WorkgateTheme" in react.text
    assert html.index("/assets/theme.js") < html.index("/assets/web.css")
    theme = client.get("/ui/assets/theme.js")
    assert theme.status_code == 200
    assert "document.documentElement.dataset.theme = theme" in theme.text
    assert "localStorage.setItem(key, theme)" in theme.text
    assert "window.WorkgateTheme" in theme.text
    assert "workgate-theme-change" in theme.text
    css = client.get("/ui/assets/web.css")
    assert css.status_code == 200
    assert ':root[data-theme="dark"] { color-scheme: dark; }' in css.text
    assert "light-dark(" in css.text
