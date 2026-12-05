"""Real Chromium contracts for React navigation and configuration views."""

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


def test_react_primary_navigation_preserves_routing_and_mobile_menu(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page

    header = page.locator("#app-header-navigation")
    expect(header.locator(".brand-block")).to_have_count(1)
    expect(header.locator("#nav-toggle")).to_have_count(1)
    expect(page.locator(".app-global-status #appearance-mode")).to_be_visible()
    nav = header.locator("#app-navigation")
    expect(nav).to_have_attribute("aria-label", "Primary navigation")
    items = nav.locator(".nav-item[data-view]")
    expect(items).to_have_count(6)
    assert page.evaluate(
        "typeof window.WorkgateReactNavigation?.mount === 'function'"
    )
    assert page.evaluate(
        "typeof window.WorkgateReactFiles?.mount === 'function'"
    )
    expect(nav.locator('[aria-current="page"]')).to_have_count(1)

    harness.navigate("files")
    expect(page).to_have_url(f"{harness.base_url}/ui#files")
    harness.navigate("audit")
    expect(nav.locator('[data-view="audit"]')).to_have_attribute(
        "aria-current", "page"
    )
    page.go_back(wait_until="domcontentloaded")
    expect(page.locator("#page-title")).to_have_text("Files")
    expect(nav.locator('[data-view="files"]')).to_have_attribute(
        "aria-current", "page"
    )
    page.go_forward(wait_until="domcontentloaded")
    expect(page.locator("#page-title")).to_have_text("Audit")

    # All page shortcuts use the same existing WorkGate route handler.
    page.locator(".brand-block").click()
    expect(page.locator("#page-title")).to_have_text("Overview")
    page.get_by_role("button", name="Manage executors →").click()
    expect(page.locator("#page-title")).to_have_text("Executors")

    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    menu = page.locator("#nav-toggle")
    expect(menu).to_be_visible()
    expect(nav).to_be_hidden()
    menu.click()
    expect(menu).to_have_attribute("aria-expanded", "true")
    expect(nav).to_be_visible()
    nav.locator('[data-view="tasks"]').click()
    expect(page.locator("#page-title")).to_have_text("Tasks")
    expect(menu).to_have_attribute("aria-expanded", "false")
    expect(nav).to_be_hidden()
    expect(nav.locator('[aria-current="page"]')).to_have_count(1)

    menu.click()
    page.keyboard.press("Escape")
    expect(nav).to_be_hidden()
    expect(menu).to_be_focused()

    menu.click()
    page.mouse.click(5, 610)
    expect(nav).to_be_hidden()
    harness.assert_clean_browser()


def test_react_header_status_theme_and_sign_out(
    browser_harness: BrowserHarness,
) -> None:
    """React header consumes existing session state and the pre-paint theme owner."""
    harness = browser_harness
    harness.login()
    page = harness.page

    status = page.locator("#app-header-navigation .app-global-status")
    expect(status).to_have_count(1)
    expect(page.locator("#connection-state")).to_have_text("Connected")
    expect(page.locator("#auth-mode")).to_have_text("oauth")
    expect(page.locator("#version")).not_to_have_text("—")
    expect(page.locator("#sign-out")).to_be_visible()
    assert page.evaluate("typeof window.WorkgateTheme?.set") == "function"

    page.locator("#appearance-mode").select_option("light")
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#appearance-mode")).to_have_value("light")
    expect(page.locator("#connection-state")).to_have_text("Connected")

    page.locator("#sign-out").click()
    expect(page.locator("#auth-panel")).to_be_visible()
    expect(page.locator("#connection-state")).to_have_text("Signed out")
    expect(page.locator("#sign-out")).to_be_hidden()
    harness.assert_clean_browser()


def test_react_configuration_real_and_staged(
    browser_harness: BrowserHarness,
) -> None:
    h = browser_harness
    h.login()
    h.wait_executor_online()
    page = h.page
    h.navigate("executors")
    page.locator('[data-executor-subtab="config"]').click()
    body = page.locator("#executor-config-body")
    expect(body.locator(".executor-config-row").first).to_be_visible()
    assert page.evaluate(
        "typeof window.WorkgateReactConfiguration?.mount === 'function'"
    )
    # Changing views must immediately clear potentially sensitive values.
    page.locator('[data-executor-subtab="overview"]').click()
    expect(body).to_be_empty()

    page.evaluate("""() => {
      const host = document.createElement('div');
      host.id = 'react-config-contract';
      document.getElementById('app-main').append(host);
      window.__configView = window.WorkgateReactConfiguration.mount(host);
      window.__configSaved = null;
      window.__configXss = 0;
      window.__configModel = {
        generation: 1, state: 'ready', data: {
          status: 'running', editable: true, config_path: '/tmp/safe.json',
          fields: [
            {name: 'max_jobs', section: 'Safety', description: 'Concurrent job limit', type: 'int', file_present: false,
              default_value: 10, effective_value: 11},
            {name: '<img src=x onerror="window.__configXss=1">', section: 'Safety',
              type: 'str', file_present: true, file_value: '<script>bad</script>',
              default_value: 'safe', effective_value: 'safe'},
            {name: 'enabled', section: 'General', type: 'bool', file_present: true,
              file_value: true, default_value: true, effective_value: true, source: 'env'}
          ]
        },
        events: {
          retry: () => {},
          save: async changes => {window.__configSaved = changes;},
          apply: async () => false
        }
      };
      window.__configView.render(window.__configModel);
    }""")
    root = page.locator("#react-config-contract")
    expect(root.locator(".executor-config-row")).to_have_count(3)
    expect(root.locator(".executor-config-section")).to_have_count(2)
    assert root.locator("img, script").count() == 0
    assert page.evaluate("window.__configXss") == 0
    row = root.locator(".executor-config-row").filter(
        has=page.locator('.executor-config-name:text-is("max_jobs")')
    )
    expect(row).to_be_visible()
    root.locator(".executor-config-section").first.locator("summary").click()
    expect(row).to_be_hidden()
    search = root.get_by_role("searchbox", name="Search settings")
    search.fill("CONCURRENT limit")
    expect(row).to_be_visible()
    expect(root.locator(".executor-config-row:visible")).to_have_count(1)
    search.fill("no such setting")
    expect(root).to_contain_text("No matching settings")
    search.fill("")
    expect(row).to_be_hidden()
    expect(
        root.locator(".executor-config-source").filter(has_text="env")
    ).to_be_visible()
    # Filtering expands matching sections and restores the user's choice.
    non_default = (
        root.locator(".executor-config-filter")
        .filter(has_text="Non-default")
        .locator("input")
    )
    non_default.check()
    expect(row).to_be_visible()
    non_default.uncheck()
    expect(row).to_be_hidden()
    root.locator(".executor-config-section").first.locator("summary").click()
    expect(row).to_be_visible()
    row.get_by_role("button", name="Edit").click()
    editor = row.locator("input.executor-config-input")
    expect(editor).to_be_focused()
    editor.fill("1.5")
    row.get_by_role("button", name="Set", exact=True).click()
    expect(root).to_contain_text("Invalid value")
    editor.fill("32")
    row.get_by_role("button", name="Set", exact=True).click()
    expect(row).to_have_class("executor-config-row executor-config-changed")
    expect(
        root.locator(".executor-config-filter").filter(has_text="Only changed")
    ).to_contain_text("Only changed (1)")
    changed_only = (
        root.locator(".executor-config-filter")
        .filter(has_text="Only changed")
        .locator("input")
    )
    changed_only.check()
    expect(root.locator(".executor-config-row:visible")).to_have_count(1)
    search.fill("enabled")
    expect(root).to_contain_text("No matching settings")
    search.fill("max jobs")
    expect(row).to_be_visible()
    search.fill("")
    changed_only.uncheck()
    root.get_by_role("button", name="Save changes").click()
    expect(root.locator(".executor-config-actions").first).to_contain_text(
        "Save changes"
    )
    expect(
        page.locator("#react-config-contract .executor-config-transition").first
    ).to_contain_text("32")
    assert page.evaluate("window.__configSaved") == {
        "max_jobs": {"op": "set", "value": 32}
    }
    page.evaluate("window.__configView.render({generation: 2, state: 'blank'})")
    expect(root).to_be_empty()
    page.evaluate(
        "window.__configView.render({generation: 3, state: 'offline', message: 'Executor offline'})"
    )
    expect(root).to_contain_text("Executor offline")
    expect(root.get_by_role("button", name="Retry")).to_have_count(0)
    page.evaluate("""() => window.__configView.render({generation: 3, state: 'offline',
      message: 'Executor offline', events: {retry: () => window.__configRetried = true}})""")
    root.get_by_role("button", name="Retry").click()
    assert page.evaluate("window.__configRetried") is True
    page.evaluate("window.__configView.render({generation: 4, state: 'blank'})")
    expect(root).to_be_empty()
    h.assert_clean_browser()
