"""Real Chromium contracts for React executor inventory, detail, management, and MCP editor."""

import os

import pytest
from playwright.sync_api import expect

from tests.e2e.browser.harness import BrowserHarness

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.skipif(
        os.environ.get("WORKGATE_BROWSER_E2E") != "1", reason="Chromium E2E"
    ),
]


def test_react_executor_inventory_navigation_and_snapshot(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    page.goto(f"{harness.base_url}/ui#executors")
    expect(page.locator("#executor-list .executor-row")).to_have_count(2)
    expect(
        page.locator("#executor-inventory-summary #executor-total")
    ).to_have_text("1")
    expect(
        page.locator("#executor-inventory-summary #executor-online")
    ).to_have_text("1")
    assert page.evaluate(
        "typeof window.WorkgateReactExecutorInventory?.mount === 'function'"
    )
    control = page.locator('#executor-list [data-selection="__control__"]')
    machine = page.locator(
        f'#executor-list [data-selection="{harness.executor_id}"]'
    )
    expect(control).to_have_attribute("aria-pressed", "true")
    machine.click()
    expect(machine).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#executor-detail-id")).to_have_text(
        harness.executor_id
    )
    control.click()
    expect(control).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#executor-detail-name")).to_have_text("Control")

    # Render independent mixed snapshots, preserving keys/focus during updates.
    page.evaluate("""() => {
      const list = document.createElement('nav');
      list.id = 'fleet-contract';
      list.className = 'executor-list';
      const summary = document.createElement('div');
      summary.id = 'fleet-contract-summary';
      summary.className = 'inventory-summary';
      document.getElementById('app-main').append(summary, list);
      window.__fleetActions = [];
      window.__fleetView = window.WorkgateReactExecutorInventory.mount(
        list, summary, id => window.__fleetActions.push(id)
      );
      window.__fleetRows = [
        {key:'__control__',name:'Control',label:'Control plane',status:'available'},
        {key:'ex-online',name:'alpha',label:'v6.0',status:'online',resources:'CPU 20% · MEM 30%'},
        {key:'ex-drain',name:'beta',label:'v5.0',status:'draining'},
        {key:'ex-off',name:'gamma',label:'Executor',status:'offline'},
        {key:'ex-revoked',name:'delta',label:'Executor',status:'revoked'},
      ];
      window.__fleetView.renderList(window.__fleetRows, '__control__');
      window.__fleetView.renderSummary(4, 1, 1);
    }""")
    list = page.locator("#fleet-contract")
    summary = page.locator("#fleet-contract-summary")
    expect(list.locator(".executor-control-group .executor-row")).to_have_count(
        1
    )
    expect(list.locator(".executor-peer-rows .executor-row")).to_have_count(4)
    expect(
        list.locator('[data-selection="ex-drain"] .executor-band-state')
    ).to_have_attribute("data-status", "draining")
    expect(
        list.locator('[data-selection="ex-revoked"] .executor-band-state')
    ).to_have_attribute("data-status", "revoked")
    expect(
        list.locator('[data-selection="ex-online"] .executor-band-resources')
    ).to_have_text("CPU 20% · MEM 30%")
    expect(summary.locator("#executor-total")).to_have_text("4")
    expect(summary.locator("#executor-online")).to_have_text("1")
    expect(summary.locator("#executor-revoked")).to_have_text("1")
    expect(summary.locator("#executor-revoked-summary")).to_be_visible()
    online = list.locator('[data-selection="ex-online"]')
    online.focus()
    expect(online).to_be_focused()
    page.evaluate("""() => {
      window.__savedFleet = document.activeElement;
      window.__fleetChanges = 0;
      new MutationObserver(records => {
        for (const record of records) window.__fleetChanges +=
          record.type === 'attributes' ? 1 : record.addedNodes.length + record.removedNodes.length;
      }).observe(document.getElementById('fleet-contract'), {
        subtree: true, attributes: true, childList: true
      });
      window.__fleetView.renderList([...window.__fleetRows], '__control__');
    }""")
    page.wait_for_timeout(100)
    assert page.evaluate("window.__fleetChanges") == 0
    assert online.evaluate("el => el === window.__savedFleet")
    expect(online).to_be_focused()
    page.evaluate("""() => {
      window.__fleetRows[1] = {
        ...window.__fleetRows[1], name:'renamed-in-poll', status:'draining', resources:''
      };
      window.__fleetView.renderList(window.__fleetRows, '__control__');
    }""")
    expect(online.locator(".executor-band-name")).to_have_text(
        "renamed-in-poll"
    )
    expect(online.locator(".executor-band-state")).to_have_attribute(
        "data-status", "draining"
    )
    expect(online.locator(".executor-band-resources")).to_be_empty()
    assert online.evaluate("el => el === window.__savedFleet")
    expect(online).to_be_focused()
    online.click()
    assert page.evaluate("window.__fleetActions") == ["ex-online"]
    page.evaluate("""() => {
      window.__fleetView.renderList([window.__fleetRows[0]], '__control__');
      window.__fleetView.renderSummary(0, 0, 0);
    }""")
    expect(list.locator(".executor-peer-group")).to_be_hidden()
    expect(list.locator(".executor-row")).to_have_count(1)
    expect(summary.locator("#executor-total")).to_have_text("0")
    expect(summary.locator("#executor-revoked-summary")).to_be_hidden()
    page.evaluate("""() => window.__fleetView.renderSummary(null,null,null)""")
    expect(summary.locator("#executor-total")).to_have_text("—")
    expect(summary.locator("#executor-online")).to_have_text("—")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_react_executor_detail_actions_and_updates(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    page.goto(f"{harness.base_url}/ui#executors")
    assert page.evaluate(
        "typeof window.WorkgateReactExecutorDetail?.mount === 'function'"
    )
    expect(page.locator("#executor-detail-name")).to_have_text("Control")
    expect(page.locator("#executor-control-overview")).to_be_visible()
    expect(page.locator("#executor-detail-grid")).to_be_hidden()
    expect(page.locator(".executor-detail-actions")).to_be_hidden()
    expect(page.locator("#executor-control-online")).to_have_text("1")

    page.locator(
        f'#executor-list [data-selection="{harness.executor_id}"]'
    ).click()
    expect(page.locator("#executor-detail-id")).to_have_text(
        harness.executor_id
    )
    expect(page.locator("#executor-control-overview")).to_be_hidden()
    expect(page.locator("#executor-detail-grid")).to_be_visible()
    expect(page.locator("#executor-rename-open")).to_be_enabled()
    expect(page.locator("#executor-drain")).to_have_text("Drain")
    page.locator("#executor-rename-open").click()
    expect(page.locator("#executor-rename-dialog")).to_be_visible()
    expect(page.locator("#executor-rename-name")).to_be_focused()
    page.locator("#executor-rename-dialog [aria-label='Close']").click()
    page.locator("#executor-revoke-open").click()
    expect(page.locator("#executor-revoke-dialog")).to_be_visible()
    page.locator("#executor-revoke-dialog [aria-label='Close']").click()
    page.locator('[data-executor-subtab="mcp"]').click()
    expect(page.locator('[data-executor-subtab="mcp"]')).to_have_attribute(
        "aria-selected", "true"
    )
    page.locator('[data-executor-subtab="overview"]').click()
    expect(page.locator("#executor-detail-grid")).to_be_visible()

    # Independent React view exercises denied/offline/draining and no DOM churn.
    page.evaluate("""() => {
      const header = document.createElement('div');
      header.id = 'executor-detail-test-header';
      const overview = document.createElement('div');
      overview.id = 'executor-detail-test-overview';
      document.getElementById('app-main').append(header, overview);
      window.__detailActions = [];
      window.__detailTest = window.WorkgateReactExecutorDetail.mount(
        header, overview, action => window.__detailActions.push(action)
      );
      window.__detailData = {
        control:false, available:true, stale:false, onlineCount:2,
        executor: {
          executor_id:'test-executor',name:'Sample Executor',online:true,
          runtime:{workgate_version:'6.0',ownership:'user',platform:'linux'},
          session_admission:true,active_sessions:3,queued_commands:1,
          offered_commands:2,command_limit:5,capabilities:['shell','gui']
        }
      };
      window.__detailTest.renderDetails(window.__detailData);
      window.__detailTest.renderControls(false);
    }""")
    header = page.locator("#executor-detail-test-header")
    overview = page.locator("#executor-detail-test-overview")
    expect(header.locator("#executor-detail-name")).to_have_text(
        "Sample Executor"
    )
    expect(header.locator("#executor-detail-status")).to_have_text("online")
    expect(overview.locator("#executor-detail-version")).to_have_text("6.0")
    expect(overview.locator("#executor-detail-runtime-owner")).to_have_text(
        "user"
    )
    expect(overview.locator("#executor-detail-admission")).to_have_text(
        "Eligible"
    )
    expect(overview.locator("#executor-detail-sessions")).to_have_text("3")
    expect(overview.locator("#executor-detail-commands")).to_have_text(
        "1 queued, 2 offered (limit 5)"
    )
    for action in ("reset", "drain", "rename", "revoke"):
        header.locator(
            f"#executor-{action if action != 'rename' and action != 'revoke' else action + '-open'}"
        ).click()
    assert page.evaluate("window.__detailActions") == [
        "reset",
        "drain",
        "rename",
        "revoke",
    ]

    # Exactly the same snapshots must keep the focused action DOM untouched.
    rename = header.locator("#executor-rename-open")
    rename.focus()
    expect(rename).to_be_focused()
    page.evaluate("""() => {
      window.__focusedDetailAction = document.activeElement;
      window.__detailMutations = 0;
      new MutationObserver(records => {
        for (const record of records) {
          window.__detailMutations += record.type === 'attributes' ? 1 :
            record.addedNodes.length + record.removedNodes.length;
        }
      }).observe(document.getElementById('executor-detail-test-header'), {
        subtree:true, attributes:true, childList:true
      });
      window.__detailTest.renderDetails({...window.__detailData});
      window.__detailTest.renderControls(false);
    }""")
    page.wait_for_timeout(120)
    assert page.evaluate("window.__detailMutations") == 0
    assert rename.evaluate("el => el === window.__focusedDetailAction")
    expect(rename).to_be_focused()

    page.evaluate("""() => {
      window.__detailTest.renderDetails({
        ...window.__detailData,
        executor: {...window.__detailData.executor, draining:true, online:false,
          session_admission:false, session_admission_reasons:['offline']}
      });
    }""")
    expect(header.locator("#executor-detail-status")).to_have_text("draining")
    expect(header.locator("#executor-drain")).to_have_text("Resume")
    expect(overview.locator("#executor-detail-admission")).to_have_text(
        "offline"
    )
    page.evaluate("""() => window.__detailTest.renderControls(true)""")
    expect(header.locator("#executor-rename-open")).to_be_disabled()
    page.evaluate("""() => {
      window.__detailTest.renderDetails({
        control:true,available:false,stale:true,onlineCount:0,executor:null
      });
    }""")
    expect(header.locator("#executor-detail-name")).to_have_text("Control")
    expect(header.locator(".executor-detail-actions")).to_be_hidden()
    expect(overview.locator("#executor-detail-grid")).to_be_hidden()
    expect(overview.locator("#executor-control-connection")).to_have_text(
        "Stale"
    )
    expect(overview.locator("#executor-control-online")).to_have_text("0")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_executor_management_real_and_keyed_browser(
    browser_harness: BrowserHarness,
) -> None:
    h = browser_harness
    h.login()
    h.wait_executor_online()
    page = h.page
    h.navigate("executors")
    page.locator('[data-executor-subtab="mcp"]').click()
    actual_mcp = page.locator("#executor-mcp-body")
    expect(actual_mcp.locator(".executor-manage-group")).to_have_count(1)
    expect(actual_mcp).to_contain_text("Control")
    assert page.evaluate(
        "typeof window.WorkgateReactExecutorManagement?.mount === 'function'"
    )
    page.locator(f'#executor-list [data-selection="{h.executor_id}"]').click()
    page.locator('[data-executor-subtab="mcp"]').click()
    expect(actual_mcp.locator(".executor-manage-group h4")).to_have_text(
        ["Executor", "Control"]
    )
    page.locator('[data-executor-subtab="skills"]').click()
    expect(
        page.locator("#executor-skills-body .executor-manage-group h4")
    ).to_have_text(["Executor", "User Global", "Control"])

    # Synthetic models isolate reconciliation, authorization and XSS from
    # whatever MCP/Skills happen to be installed in the test environment.
    page.evaluate("""() => {
      const parent = document.getElementById('app-main');
      const mcp = document.createElement('div'); mcp.id = 'management-mcp-contract';
      const skills = document.createElement('div'); skills.id = 'management-skills-contract';
      parent.append(mcp, skills);
      window.__mgmtView = window.WorkgateReactExecutorManagement.mount(mcp, skills);
      window.__mgmtXss = 0;
      window.__mgmtCalls = [];
      window.__mgmtModel = {
        scope: 'executor-1',
        mcp: [
          {key: 'executor-mcp', title: 'Executor', rows: [
            {title: 'same', detail: 'stdio', status: 'Enabled',
              manage: () => window.__mgmtCalls.push('first')},
            {title: '<img src=x onerror="window.__mgmtXss=1">', status: 'Disabled'},
          ]},
          {key: 'control-mcp', title: 'Control', rows: [
            {title: 'same', detail: 'http', status: 'Overridden',
              authMode: 'secret', authState: 'required'},
            {title: 'service', status: 'Enabled', authMode: 'oauth',
              authState: 'authorized'},
          ]},
        ],
        skills: [
          {key: 'executor-skill', title: 'Executor', rows: [{title: 'Offline', notice: 'warning'}]},
          {key: 'user-global-skill', title: 'User Global', rows: [{title: 'global', status: 'Effective'}]},
          {key: 'control-skill', title: 'Control', rows: [{title: 'Access denied', notice: 'error'}]},
        ],
      };
      window.__mgmtView.render(window.__mgmtModel);
    }""")
    mcp = page.locator("#management-mcp-contract")
    skills = page.locator("#management-skills-contract")
    expect(mcp.locator(".executor-manage-group h4")).to_have_text(
        ["Executor", "Control"]
    )
    expect(
        mcp.locator('.executor-manage-row[data-state="overridden"]')
    ).to_contain_text("Secret required")
    expect(
        mcp.locator('.executor-manage-row[data-auth="authorized"]')
    ).to_contain_text("✓ Authorized")
    expect(
        skills.locator('.executor-notice[data-tone="warning"]')
    ).to_have_text("Offline")
    expect(skills.locator('[role="alert"]')).to_have_text("Access denied")
    expect(
        skills.locator('.executor-manage-pill[data-enabled="true"]')
    ).to_have_text("Effective")
    assert mcp.locator("img, script").count() == 0
    assert page.evaluate("window.__mgmtXss") == 0
    first = mcp.locator('[data-source-key="executor-mcp"]')
    button = first.get_by_role("button", name="Manage")
    button.focus()
    expect(button).to_be_focused()
    page.evaluate("""() => {
      window.__mgmtNode = document.querySelector('#management-mcp-contract [data-source-key="executor-mcp"]');
      window.__mgmtButton = window.__mgmtNode.querySelector('button');
      window.__mgmtModel.mcp[0].rows[0] = {
        title: 'same', detail: 'stdio', status: 'Disabled',
        manage: () => window.__mgmtCalls.push('updated')
      };
      window.__mgmtView.render(window.__mgmtModel);
    }""")
    expect(button).to_be_focused()
    assert page.evaluate(
        "window.__mgmtNode === document.querySelector('#management-mcp-contract [data-source-key=\"executor-mcp\"]')"
    )
    assert page.evaluate("window.__mgmtButton === document.activeElement")
    # Inserting a new row ahead of the focused MCP preserves its identity.
    page.evaluate("""() => {
      window.__mgmtModel.mcp[0].rows.unshift({title: 'earlier', status: 'Enabled'});
      window.__mgmtView.render(window.__mgmtModel);
    }""")
    assert page.evaluate("window.__mgmtButton === document.activeElement")
    expect(button).to_be_focused()
    expect(
        first.locator('.executor-manage-row[data-state="disabled"]')
    ).to_have_count(2)
    button.click()
    assert page.evaluate("window.__mgmtCalls") == ["updated"]
    page.evaluate("""() => {
      window.__mgmtModel.mcp.reverse();
      window.__mgmtView.render(window.__mgmtModel);
    }""")
    expect(mcp.locator(".executor-manage-group h4")).to_have_text(
        ["Control", "Executor"]
    )
    assert page.evaluate(
        "window.__mgmtNode === document.querySelector('#management-mcp-contract [data-source-key=\"executor-mcp\"]')"
    )
    # Revoking a source's management permission removes its existing action.
    page.evaluate("""() => {
      const executor = window.__mgmtModel.mcp.find(group => group.key === 'executor-mcp');
      executor.rows = executor.rows.map(row => row.title === 'same'
        ? {...row, manage: undefined} : row);
      window.__mgmtView.render(window.__mgmtModel);
    }""")
    expect(mcp.get_by_role("button", name="Manage")).to_have_count(0)
    # Selecting another Executor invalidates the old row identity and callbacks.
    page.evaluate("""() => {
      window.__mgmtModel = {...window.__mgmtModel, scope:'executor-2', mcp:[
        {key:'executor-mcp', title:'Executor', rows:[
          {title:'same', status:'Enabled'},
        ]},
      ]};
      window.__mgmtView.render(window.__mgmtModel);
    }""")
    assert not page.evaluate(
        "window.__mgmtNode === document.querySelector('#management-mcp-contract [data-source-key=\"executor-mcp\"]')"
    )
    expect(mcp.get_by_role("button", name="Manage")).to_have_count(0)
    h.assert_clean_browser()


def test_react_mcp_editor_real_auth_and_discovery(
    browser_harness: BrowserHarness,
) -> None:
    h = browser_harness
    h.login()
    h.wait_executor_online()
    page = h.page
    h.navigate("executors")
    page.locator('[data-executor-subtab="mcp"]').click()
    page.locator("#executor-mcp-add").click()
    page.locator("#executor-integration-owner").select_option("control")
    page.locator("#executor-integration-name").fill("react-secret-editor")
    page.locator("#executor-integration-url").fill("https://example.org/mcp")
    page.locator("#executor-integration-save").click()
    expect(page.locator("#executor-integration-dialog")).not_to_be_visible()
    row = page.locator("#executor-mcp-body .executor-manage-row").filter(
        has_text="react-secret-editor"
    )
    expect(row).to_be_visible()
    row.get_by_role("button", name="Manage").click()
    expect(page.locator("#executor-mcp-secret-list")).to_contain_text(
        "No private secrets saved for this MCP."
    )
    page.locator("#executor-mcp-secret-details summary").click()
    page.locator("#executor-mcp-secret-name").fill("test_key")
    page.locator("#executor-mcp-secret-value").fill(
        "PRIVATE_VALUE_NEVER_DISPLAY"
    )
    page.locator("#executor-mcp-secret-set").click()
    expect(page.locator("#executor-integration-status")).to_contain_text(
        "stored"
    )
    secret = page.locator("#executor-mcp-secret-list .executor-auth-secret-row")
    expect(secret).to_have_count(1)
    expect(secret.locator("code")).to_have_text("test_key")
    expect(secret).to_contain_text("Value hidden")
    assert "PRIVATE_VALUE_NEVER_DISPLAY" not in secret.inner_text()
    expect(secret.get_by_role("button", name="Remove")).to_be_enabled()
    page.locator("#executor-mcp-advanced-settings > summary").click()
    page.locator("#executor-integration-test").click()
    expect(page.locator("#executor-integration-test-result")).to_contain_text(
        "MCP unavailable", timeout=20000
    )
    expect(secret.get_by_role("button", name="Remove")).to_be_enabled()
    page.once("dialog", lambda dialog: dialog.accept())
    secret.get_by_role("button", name="Remove").click()
    expect(page.locator("#executor-integration-status")).to_contain_text(
        "removed"
    )
    expect(page.locator("#executor-mcp-secret-list")).to_contain_text(
        "No private secrets saved for this MCP."
    )
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#executor-integration-delete").click()
    expect(page.locator("#executor-mcp-body")).not_to_contain_text(
        "react-secret-editor"
    )
    h.assert_clean_browser()


def test_react_mcp_editor_keyed_escape_and_busy_contract(
    browser_harness: BrowserHarness,
) -> None:
    h = browser_harness
    h.login()
    page = h.page
    assert page.evaluate(
        "typeof window.WorkgateReactExecutorMcpEditor?.mount === 'function'"
    )
    page.evaluate("""() => {
      const parent = document.getElementById('app-main');
      const a = document.createElement('div'); a.id = 'mcp-secret-contract';
      const b = document.createElement('div'); b.id = 'mcp-test-contract'; b.className = 'muted';
      parent.append(a,b);
      window.__mcpDeletes = [];
      window.__mcpView = window.WorkgateReactExecutorMcpEditor.mount(
        a, b, key => window.__mcpDeletes.push(key));
      window.__mcpView.renderSecrets(['alpha','<img src=x onerror=alert(1)>'],false);
      window.__mcpView.renderTest('2 tools discovered (none called)','success',[
        {name:'<script>bad</script>',description:'literal <b>bold</b>'},
        {name:'tool2',description:'good'}
      ]);
    }""")
    secrets = page.locator("#mcp-secret-contract")
    results = page.locator("#mcp-test-contract")
    expect(secrets.locator(".executor-auth-secret-row")).to_have_count(2)
    assert secrets.locator("img,script").count() == 0
    expect(results.locator("div")).to_have_count(2)
    assert results.locator("script,b").count() == 0
    expect(results).to_have_attribute("data-tone", "success")
    button = secrets.locator(".executor-auth-secret-row").first.get_by_role(
        "button"
    )
    button.focus()
    page.evaluate("""() => {
      window.__mcpButton = document.querySelector('#mcp-secret-contract button');
      window.__mcpView.renderSecrets(['alpha','changed'],false);
    }""")
    expect(button).to_be_focused()
    assert page.evaluate("document.activeElement === window.__mcpButton")
    page.evaluate("window.__mcpView.renderSecrets(['alpha','changed'],true)")
    expect(button).to_be_disabled()
    page.evaluate("window.__mcpView.renderSecrets(['alpha','changed'],false)")
    button.click()
    assert page.evaluate("window.__mcpDeletes") == ["alpha"]
    page.evaluate("window.__mcpView.renderSecrets([],false)")
    expect(secrets).to_contain_text("No private secrets saved")
    page.evaluate("window.__mcpView.renderTest('Cannot connect','error')")
    expect(results).to_have_attribute("role", "alert")
    expect(results).to_have_attribute("data-tone", "error")
    page.evaluate("window.__mcpView.renderTest('')")
    expect(results).to_be_empty()
    assert results.get_attribute("data-tone") is None
    h.assert_clean_browser()
