"""Real Chromium contracts for React dashboard, health, resources, system, and overview lists."""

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


def test_react_dashboard_health_and_status(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    harness.navigate("overview")

    assert page.evaluate(
        "typeof window.WorkgateReactDashboardHealth?.mount === 'function'"
    )
    expect(page.locator(".dashboard-health-banner")).to_have_attribute(
        "data-health", "healthy"
    )
    expect(page.locator("#executor-target-online")).to_have_text("1")
    expect(page.locator("#dashboard-state")).to_contain_text("Updated")
    page.get_by_role("button", name="Open Audit records").click()
    expect(page.locator("#page-title")).to_have_text("Audit")
    harness.navigate("overview")

    # A failed authenticated telemetry poll updates React and later recovers.
    def failed_telemetry(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"ok":false,"message":"Synthetic telemetry outage"}',
        )

    page.route("**/api/ui/dashboard?*", failed_telemetry)
    expect(page.locator("#dashboard-health")).to_have_text(
        "unavailable", timeout=12_000
    )
    expect(page.locator("#dashboard-health-detail")).to_contain_text(
        "could not be loaded"
    )
    page.unroute_all(behavior="wait")
    expect(page.locator("#dashboard-health")).to_have_text(
        "All systems operational", timeout=12_000
    )

    # Synthetic snapshots exercise React rendering without changing backend state.
    page.evaluate("""() => {
      const host = document.createElement('div');
      host.id = 'health-contract-test';
      const status = document.createElement('span');
      status.id = 'health-contract-status';
      document.getElementById('app-main').append(host, status);
      window.__healthActions = [];
      window.__healthTest = window.WorkgateReactDashboardHealth.mount(
        host, status, () => window.__healthActions.push('audit')
      );
    }""")
    root = page.locator("#health-contract-test")
    status = page.locator("#health-contract-status")
    expect(root.locator(".dashboard-health-banner")).to_have_attribute(
        "data-health", "unknown"
    )
    expect(root.locator("#executor-target-total")).to_have_text("—")
    expect(status).to_have_text("Not loaded")

    page.evaluate("""() => {
      window.__healthTest.renderTargets([
        {status:'online'}, {status:'offline'}, {status:'online'}
      ]);
      window.__healthTest.renderSnapshot({
        health:'healthy', alerts:[], audit_total_24h:0, audit_failed_24h:0
      });
      window.__healthTest.renderStatus('Updated 12:34');
    }""")
    expect(root.locator("#executor-target-total")).to_have_text("3")
    expect(root.locator("#executor-target-online")).to_have_text("2")
    expect(root.locator("#dashboard-health")).to_have_text(
        "All systems operational"
    )
    expect(root.locator("#dashboard-health-detail")).to_have_text(
        "No active alerts."
    )
    expect(root.locator("#dashboard-audit-total")).to_have_text("0")
    expect(root.locator("#dashboard-audit-detail")).to_have_text(
        "0 failed in 24h"
    )
    expect(status).to_have_text("Updated 12:34")

    audit = root.get_by_role("button", name="Open Audit records")
    audit.focus()
    expect(audit).to_be_focused()
    page.evaluate("""() => {
      window.__focusedHealthAudit = document.activeElement;
      window.__healthTest.renderSnapshot({
        health:'critical', alerts:[{}, {}], audit_total_24h:13,
        audit_failed_24h:2
      });
    }""")
    expect(root.locator(".dashboard-health-banner")).to_have_attribute(
        "data-health", "critical"
    )
    expect(
        root.locator(".dashboard-status-circle .dashboard-health-warning")
    ).to_be_visible()
    expect(root.locator("#dashboard-health")).to_have_text(
        "Critical issue detected"
    )
    expect(root.locator("#dashboard-health-detail")).to_have_text(
        "2 active alerts."
    )
    expect(root.locator("#dashboard-audit-total")).to_have_text("13")
    expect(root.locator("#dashboard-audit-detail")).to_have_text(
        "2 failed in 24h"
    )
    assert audit.evaluate("el => el === window.__focusedHealthAudit")
    expect(audit).to_be_focused()
    audit.click()
    assert page.evaluate("window.__healthActions") == ["audit"]

    page.evaluate("""() => {
      window.__healthTest.renderError('node-1');
      window.__healthTest.renderStatus('Telemetry request failed');
    }""")
    expect(root.locator(".dashboard-health-banner")).to_have_attribute(
        "data-health", "critical"
    )
    expect(root.locator("#dashboard-health-card")).to_have_class(
        "dashboard-card dashboard-health-card dashboard-health-attention"
    )
    expect(root.locator("#dashboard-health")).to_have_text("unavailable")
    expect(root.locator("#dashboard-health-detail")).to_have_text(
        "Telemetry for node-1 could not be loaded"
    )
    expect(status).to_have_text("Telemetry request failed")
    page.evaluate("""() => {
      window.__healthTest.renderSnapshot({health:'attention', alerts:[{}]});
      window.__healthTest.reset();
      window.__healthTest.renderTargets(null);
    }""")
    expect(root.locator(".dashboard-health-banner")).to_have_attribute(
        "data-health", "unknown"
    )
    expect(root.locator("#dashboard-health")).to_have_text("—")
    expect(root.locator("#dashboard-audit-total")).to_have_text("—")
    expect(root.locator("#executor-target-online")).to_have_text("—")

    page.evaluate("""() => window.__healthTest.renderSnapshot({
      health:'attention', alerts:[{}], audit_total_24h:1
    })""")
    expect(root.locator(".dashboard-health-banner")).to_have_attribute(
        "data-health", "attention"
    )
    expect(root.locator("#dashboard-health")).to_have_text("Attention needed")

    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_react_dashboard_resources_format_and_reset(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    harness.navigate("overview")

    assert page.evaluate(
        "typeof window.WorkgateReactDashboardResources?.mount === 'function'"
    )
    expect(
        page.locator(
            "#dashboard-panel .dashboard-summary .dashboard-metric-card"
        )
    ).to_have_count(4)
    expect(
        page.locator(
            "#dashboard-panel .dashboard-summary [data-resource='network']"
        )
    ).to_be_visible()

    # Executor details used to clone Dashboard's HTML template. Ensure the
    # shared React renderer still displays those metrics after the migration.
    harness.navigate("executors")
    row = page.locator(
        f'#executor-list .executor-row[data-selection="{harness.executor_id}"]'
    )
    expect(row).to_be_visible()
    row.click()
    metrics = page.locator("#executor-overview-metrics")
    expect(metrics.locator(".dashboard-metric-card")).to_have_count(
        4, timeout=12_000
    )
    expect(metrics.locator("#executor-cpu")).not_to_have_text("—")
    expect(metrics.locator(".dashboard-live")).to_have_count(0)
    expect(page.locator("#dashboard-cpu")).to_have_count(1)
    harness.navigate("overview")

    # Use a separate React root to test synthetic data deterministically. The
    # WorkGate Dashboard's real authenticated polling keeps its own sole root.
    page.evaluate("""() => {
      const host = document.createElement('div');
      host.id = 'resource-contract-test';
      host.className = 'dashboard-summary';
      document.querySelector('#app-main').append(host);
      window.__resourceTestView = window.WorkgateReactDashboardResources.mount(host);
      window.__resourceTestView.render({
        cpu_percent: 42.5, cpu_count: 8, load_1m: 1.25,
        memory_percent: 62.5, memory_used_bytes: 1048576,
        memory_total_bytes: 4194304,
        disk_percent: 25, disk_used_bytes: 536870912,
        disk_total_bytes: 1073741824,
        network_rx_bps: 1024, network_tx_bps: 3072
      }, [
        {cpu: 0, memory: 20, disk: null},
        {cpu: 50, memory: 60, disk: 25}
      ], 'Live');
    }""")
    root = page.locator("#resource-contract-test")
    expect(root.locator(".dashboard-metric-card")).to_have_count(4)
    expect(root.locator("#dashboard-cpu")).to_have_text("42.5%")
    expect(root.locator("#dashboard-memory")).to_have_text("62.5%")
    expect(root.locator("#dashboard-disk")).to_have_text("25.0%")
    expect(root.locator("#dashboard-cpu-foot-load")).to_have_text("Load 1.25")
    expect(root.locator("#dashboard-cpu-foot-cores")).to_have_text("8 cores")
    expect(root.locator("#dashboard-memory-foot-used")).to_have_text(
        "1.00 MiB used"
    )
    expect(root.locator("#dashboard-network-down")).to_have_text("1.00 KiB")
    expect(root.locator("#dashboard-network-up")).to_have_text("3.00 KiB")
    expect(root.locator("#dashboard-network")).to_have_text("4.00 KiB/s")
    expect(root.locator("#dashboard-cpu-trend polyline")).to_have_count(1)
    expect(root.locator("#dashboard-memory-trend polyline")).to_have_count(1)
    expect(root.locator("#dashboard-disk-trend polyline")).to_have_count(0)
    assert (
        root.locator("#dashboard-network-rx-bar").evaluate(
            "el => el.style.width"
        )
        == "25%"
    )
    assert (
        root.locator("#dashboard-network-tx-bar").evaluate(
            "el => el.style.width"
        )
        == "75%"
    )

    page.evaluate("""() => window.__resourceTestView.render({
      cpu_percent: 0, network_rx_bps: 0, network_tx_bps: 0
    }, [], 'Unavailable')""")
    expect(root.locator("#dashboard-cpu")).to_have_text("0.0%")
    expect(root.locator("#dashboard-memory")).to_have_text("—")
    expect(root.locator("#dashboard-network-down")).to_have_text("0 B")
    expect(root.locator("#dashboard-cpu-trend polyline")).to_have_count(0)
    expect(root.locator(".dashboard-live").first).to_have_text("Unavailable")
    assert (
        root.locator("#dashboard-network-rx-bar").evaluate(
            "el => el.style.width"
        )
        == "0%"
    )

    page.set_viewport_size({"width": 390, "height": 844})
    expect(root.locator(".dashboard-metric-card")).to_have_count(4)
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_react_dashboard_system_details(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    harness.navigate("overview")

    assert page.evaluate(
        "typeof window.WorkgateReactDashboardSystem?.mount === 'function'"
    )
    disclosure = page.locator(".dashboard-system-disclosure")
    expect(disclosure).not_to_have_attribute("open", "")
    disclosure.locator("summary").click()
    expect(disclosure).to_have_attribute("open", "")
    root = page.locator("#dashboard-system-root")
    expect(root.locator("#dashboard-platform")).not_to_have_text("—")
    expect(root.locator("#dashboard-python")).not_to_have_text("—")

    def synthetic_dashboard(route):
        response = route.fetch()
        payload = response.json()
        data = payload["data"]
        data["generated_at"] = None
        data["version"] = {
            "platform": "SyntheticOS",
            "python": "3.14",
            "commit": "a" * 40,
            "branch": "test-branch",
            "build_date": "2026-11-23T08:00:00+00:00",
        }
        data["system"].update(
            cpu_percent=0.0,
            memory_percent=None,
            disk_percent=150.0,
            cpu_count=16,
            load_1m=1.234,
            uptime_s=3661,
            memory_used_bytes=1024,
            memory_total_bytes=None,
            disk_used_bytes=1048576,
            disk_total_bytes=4194304,
            network_rx_bps=None,
            network_tx_bps=0.0,
        )
        route.fulfill(response=response, json=payload)

    page.route("**/api/ui/dashboard?*", synthetic_dashboard)
    page.reload()
    expect(page.locator("#dashboard-state")).to_contain_text("Updated")
    disclosure = page.locator(".dashboard-system-disclosure")
    expect(disclosure).not_to_have_attribute("open", "")
    disclosure.locator("summary").click()
    root = page.locator("#dashboard-system-root")
    expect(root.locator("#dashboard-generated")).to_have_text(
        "Unknown sample time"
    )
    expect(root.locator("#dashboard-platform")).to_have_text("SyntheticOS")
    expect(root.locator("#dashboard-python")).to_have_text("3.14")
    expect(root.locator("#dashboard-commit")).to_have_text("a" * 40)
    expect(root.locator("#dashboard-branch")).to_have_text("test-branch")
    expect(root.locator("#dashboard-build-date")).to_have_text(
        "2026-11-23T08:00:00+00:00"
    )
    expect(root.locator("#dashboard-cpu-value")).to_have_text("0.0%")
    expect(root.locator("#dashboard-memory-value")).to_have_text("—")
    expect(root.locator("#dashboard-disk-value")).to_have_text("150.0%")
    assert (
        root.locator("#dashboard-cpu-bar").get_attribute("style")
        == "width: 0%;"
    )
    assert (
        root.locator("#dashboard-disk-bar").get_attribute("style")
        == "width: 100%;"
    )
    expect(root.locator("#dashboard-memory-bar").locator("..")).to_have_class(
        "dashboard-resource-track dashboard-resource-missing"
    )
    expect(root.locator("#dashboard-load")).to_have_text("1.23")
    expect(root.locator("#dashboard-uptime")).to_have_text("1h 1m")
    expect(root.locator("#dashboard-memory-used")).to_have_text("—")
    expect(root.locator("#dashboard-disk-used")).to_have_text(
        "1.00 MiB / 4.00 MiB"
    )
    expect(root.locator("#dashboard-network-rx")).to_have_text("—")
    expect(root.locator("#dashboard-network-tx")).to_have_text("0 B/s")

    # Inventory polling clears details when the active Executor is offline.
    def offline_inventory(route):
        response = route.fetch()
        payload = response.json()
        for item in payload.get("data", {}).get("executors", []):
            if item.get("executor_id") == harness.executor_id:
                item["online"] = False
        route.fulfill(response=response, json=payload)

    page.route("**/api/ui/executors", offline_inventory)
    expect(page.locator("#executor-target-online")).to_have_text(
        "0", timeout=12_000
    )
    expect(root.locator("#dashboard-python")).to_have_text("—")
    expect(root.locator("#dashboard-commit")).to_have_count(0)
    expect(root.locator("#dashboard-branch")).to_have_count(0)
    expect(root.locator("#dashboard-build-date")).to_have_count(0)
    expect(root.locator("#dashboard-generated")).to_have_text("—")
    expect(disclosure).to_have_attribute("open", "")
    page.unroute_all(behavior="wait")
    expect(page.locator("#executor-target-online")).to_have_text(
        "1", timeout=12_000
    )
    expect(root.locator("#dashboard-python")).not_to_have_text("—")

    page.set_viewport_size({"width": 390, "height": 844})
    expect(disclosure).to_have_attribute("open", "")
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    page.locator("#appearance-mode").select_option("light")
    light = root.locator("#dashboard-platform").evaluate(
        "el => getComputedStyle(el).color"
    )
    page.locator("#appearance-mode").select_option("dark")
    assert (
        root.locator("#dashboard-platform").evaluate(
            "el => getComputedStyle(el).color"
        )
        != light
    )
    harness.assert_clean_browser()


def test_react_overview_lists_preserve_actions_and_focus(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    harness.navigate("overview")

    assert page.evaluate(
        "typeof window.WorkgateReactOverviewLists?.mount === 'function'"
    )
    expect(
        page.locator("#dashboard-overview-lists .dashboard-section")
    ).to_have_count(3)
    selected = page.locator(
        f'#dashboard-machine-list [data-executor-id="{harness.executor_id}"]'
    )
    expect(selected).to_have_attribute("aria-current", "true")
    selected.click()
    expect(page.locator("#page-title")).to_have_text("Overview")
    page.get_by_role("button", name="Manage executors →").click()
    expect(page.locator("#page-title")).to_have_text("Executors")
    harness.navigate("overview")
    page.get_by_role("button", name="View audit →").click()
    expect(page.locator("#page-title")).to_have_text("Audit")
    harness.navigate("overview")
    page.get_by_role("button", name="View all →").click()
    expect(page.locator("#page-title")).to_have_text("Tasks")
    harness.navigate("overview")

    # Exercise rendered data and callbacks independently of live poll timing.
    page.evaluate("""() => {
      const host = document.createElement('div');
      host.id = 'overview-list-contract';
      host.className = 'dashboard-executors-row';
      document.getElementById('app-main').append(host);
      window.__overviewActions = [];
      window.__overviewTest = window.WorkgateReactOverviewLists.mount(host, {
        navigate: view => window.__overviewActions.push(['navigate', view]),
        selectExecutor: id => window.__overviewActions.push(['executor', id]),
        openTask: id => window.__overviewActions.push(['task', id]),
      });
      window.__overviewTest.renderExecutors([
        {executor_id:'node-a',name:'alpha',status:'online',runtime:{workgate_version:'5.0.0'}},
        {executor_id:'node-b',name:'beta',status:'offline'},
      ], 'node-a', false);
      window.__overviewTest.renderAlerts([
        {severity:'critical',title:'Sample warning',detail:'Needs review',node:'node-a'},
        {severity:'info',title:'Success',detail:'Healthy',node:'node-b'},
      ], 'No active alerts.');
      window.__overviewTest.renderTasks([
        {task_id:'task-one',objective:'Focus remains',status:'running'},
        {task_id:'task-done',objective:'Hidden',status:'completed'},
        {task_id:'task-two',objective:'Second',status:'queued'},
      ]);
    }""")
    root = page.locator("#overview-list-contract")
    expect(root.locator("#dashboard-machine-list button")).to_have_count(2)
    expect(root.get_by_role("button", name="Select alpha")).to_have_attribute(
        "aria-current", "true"
    )
    expect(root.get_by_role("button", name="Select beta")).to_be_disabled()
    expect(
        root.locator("#dashboard-alerts .dashboard-list-item")
    ).to_have_count(2)
    expect(
        root.locator(".dashboard-list-critical .dashboard-event-icon")
    ).to_have_text("!")
    expect(
        root.locator("#dashboard-task-list .dashboard-task-row")
    ).to_have_count(2)
    row = root.locator('[data-task-id="task-one"]')
    row.focus()
    expect(row).to_be_focused()
    page.evaluate("""() => {
      window.__focusedOverviewTask = document.activeElement;
      window.__overviewTest.renderSelection('node-b', false);
      window.__overviewTest.renderAlerts([], 'Alerts for node-b are not loaded.');
    }""")
    expect(root.get_by_role("button", name="Select beta")).to_have_attribute(
        "aria-current", "true"
    )
    expect(root.locator("#dashboard-alerts .empty-state")).to_have_text(
        "Alerts for node-b are not loaded."
    )
    assert row.evaluate("element => element === window.__focusedOverviewTask")
    expect(row).to_be_focused()
    row.click()
    expect(
        root.locator("#dashboard-task-list .dashboard-task-row")
    ).to_have_count(2)
    page.evaluate("""() => window.__overviewTest.renderExecutors([
      {executor_id:'node-a',name:'alpha',status:'online'},
      {executor_id:'node-b',name:'beta',status:'online'}
    ], 'node-a', false)""")
    root.get_by_role("button", name="Select beta").click()
    assert page.evaluate("window.__overviewActions") == [
        ["task", "task-one"],
        ["executor", "node-b"],
    ]
    page.evaluate("""() => {
      window.__overviewTest.renderTasks([]);
      window.__overviewTest.renderExecutors([], '', false);
    }""")
    expect(root.locator("#dashboard-task-list .empty-state")).to_have_text(
        "No active tasks."
    )
    expect(root.locator("#dashboard-machine-list .empty-state")).to_have_text(
        "No executors paired."
    )
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()
