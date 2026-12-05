"""Real Chromium contracts for React audit lists and details."""

import os
import time
from urllib.parse import parse_qs, urlparse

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


def test_react_audit_lists_navigation_and_stable_dom(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    page = harness.page
    assert page.evaluate(
        "typeof window.WorkgateReactAuditLists?.mount === 'function'"
    )

    # Keep real authenticated Audit controller / navigation, but add deterministic
    # entries so empty development databases do not affect this UI contract.
    now = time.time()
    entries = [
        {
            "id": "react-audit-a",
            "tool": "write_file",
            "operation": "files",
            "event": "call",
            "status": "completed",
            "ts": now,
            "duration_ms": 43,
            "session": "session-one",
        },
        {
            "id": "react-audit-b",
            "tool": "shell_exec",
            "operation": "shell",
            "event": "call",
            "ok": False,
            "ts": now - 20,
            "session": "session-two",
        },
    ]

    def with_records(route):
        if parse_qs(urlparse(route.request.url).query).get("scope") != [
            "global"
        ]:
            route.continue_()
            return
        response = route.fetch()
        payload = response.json()
        payload["data"]["entries"] = [dict(item) for item in entries]
        payload["data"]["total_matched"] = len(entries)
        route.fulfill(response=response, json=payload)

    def with_detail(route):
        params = parse_qs(urlparse(route.request.url).query)
        record = next(
            (
                item
                for item in entries
                if item["id"] == params.get("id", [""])[0]
            ),
            None,
        )
        if record is None:
            route.continue_()
            return
        route.fulfill(
            status=200,
            json={
                "ok": True,
                "data": {
                    "entry": {
                        **record,
                        "input": {"path": "sample.txt"},
                        "output": {"ok": True},
                    }
                },
            },
        )

    page.route("**/api/ui/audit?*", with_records)
    page.route("**/api/ui/audit/detail?*", with_detail)
    harness.navigate("audit")
    records = page.locator("#audit-list .audit-entry")
    expect(records).to_have_count(2)
    expect(records.first).to_have_attribute("data-audit-id", "react-audit-a")
    expect(records.first.locator(".audit-entry-title")).to_have_text(
        "write_file"
    )
    expect(records.first.locator(".audit-entry-meta")).to_contain_text(
        "completed"
    )
    expect(records.first.locator(".audit-entry-meta")).to_contain_text("43 ms")
    expect(records.nth(1).locator(".audit-entry-meta")).to_have_class(
        "audit-entry-meta audit-entry-status-failed"
    )
    expect(page.locator("#audit-previous")).to_be_disabled()
    expect(page.locator("#audit-next")).to_be_enabled()
    page.locator("#audit-next").click()
    expect(records.nth(1)).to_have_attribute("aria-current", "true")
    expect(page.locator("#audit-detail-title")).to_have_text("shell_exec")
    page.locator("#audit-previous").click()
    expect(records.first).to_have_attribute("aria-current", "true")
    records.first.focus()
    expect(records.first).to_be_focused()
    page.locator("#audit-list").press("ArrowDown")
    expect(records.nth(1)).to_have_attribute("aria-current", "true")
    page.locator("#audit-list").press("ArrowUp")
    expect(records.first).to_have_attribute("aria-current", "true")

    # React reconciliation must preserve buttons and list scroll on equal
    # authenticated refreshes, with no unnecessary attribute/child mutation.
    records.first.focus()
    page.evaluate("""() => {
      window.__firstAuditRow = document.querySelector('#audit-list .audit-entry');
      window.__auditChanges = 0;
      new MutationObserver(records => {
        for (const record of records) window.__auditChanges +=
          record.type === 'attributes' ? 1 : record.addedNodes.length + record.removedNodes.length;
      }).observe(document.getElementById('audit-list'), {
        subtree: true, attributes: true, childList: true
      });
    }""")
    with page.expect_response(
        lambda response: (
            "/api/ui/audit?" in response.url and "scope=global" in response.url
        )
    ):
        page.evaluate("() => document.getElementById('audit-refresh').click()")
    expect(page.locator("#audit-state")).to_contain_text("records loaded")
    page.wait_for_timeout(100)
    assert page.evaluate("window.__auditChanges") == 0
    assert records.first.evaluate("el => el === window.__firstAuditRow")
    expect(records.first).to_be_focused()

    # The same React component mounts independently for session Audit: moving
    # from global to session/reset must never reuse another scope's rows.
    page.evaluate("""() => {
      for (const scope of ['g', 's']) {
        const host = document.createElement('nav');
        host.className = 'audit-list';
        host.id = `audit-${scope}-contract`;
        document.getElementById('app-main').append(host);
        window[`__auditActions_${scope}`] = [];
        window[`__auditView_${scope}`] = window.WorkgateReactAuditLists.mount(
          host, id => window[`__auditActions_${scope}`].push(id)
        );
      }
      window.__syntheticRecords = [
        { id: 'one', tool: 'read_file', event: 'call', operation: 'files', ts: 123456, status: 'success' },
        { id: 'two', event: 'task_started', operation: 'agent', ts: 123457, status: 'unexpected' },
      ];
      window.__auditView_g.render(window.__syntheticRecords, 'one', 'No records');
      window.__auditView_s.render(window.__syntheticRecords, 'two', 'No session records');
    }""")
    global_list = page.locator("#audit-g-contract")
    session_list = page.locator("#audit-s-contract")
    expect(global_list.locator(".audit-entry")).to_have_count(2)
    expect(session_list.locator(".audit-entry")).to_have_count(2)
    expect(global_list.locator('[data-audit-id="one"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(session_list.locator('[data-audit-id="two"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(
        session_list.locator('[data-audit-id="two"] .audit-entry-title')
    ).to_have_text("task_started")
    expect(
        session_list.locator('[data-audit-id="two"] .audit-entry-meta')
    ).to_have_class("audit-entry-meta audit-entry-status-recorded")
    session_list.locator('[data-audit-id="one"]').click()
    assert page.evaluate("window.__auditActions_s") == ["one"]
    assert page.evaluate("window.__auditActions_g") == []
    session_row = session_list.locator('[data-audit-id="one"]')
    session_row.focus()
    session_list.evaluate(
        "el => { el.style.maxHeight = '24px'; el.scrollTop = 15; }"
    )
    scroll_before = session_list.evaluate("el => el.scrollTop")
    assert scroll_before > 0
    page.evaluate("""() => {
      window.__sessionRow = document.activeElement;
      window.__sessionChanges = 0;
      new MutationObserver(records => {
        for (const record of records) window.__sessionChanges +=
          record.type === 'attributes' ? 1 : record.addedNodes.length + record.removedNodes.length;
      }).observe(document.getElementById('audit-s-contract'), {
        subtree:true, attributes:true, childList:true
      });
      window.__auditView_s.render([...window.__syntheticRecords], 'two', 'No session records');
    }""")
    page.wait_for_timeout(100)
    assert page.evaluate("window.__sessionChanges") == 0
    assert session_list.evaluate("el => el.scrollTop") == scroll_before
    expect(session_row).to_be_focused()
    assert session_row.evaluate("el => el === window.__sessionRow")
    page.evaluate(
        """() => window.__auditView_s.render([], '', 'Session access revoked')"""
    )
    expect(session_list.locator(".audit-entry")).to_have_count(0)
    expect(session_list.locator(".empty-state")).to_have_text(
        "Session access revoked"
    )
    expect(global_list.locator(".audit-entry")).to_have_count(2)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


def test_react_audit_details_state_and_scopes(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    page = harness.page
    assert page.evaluate(
        "typeof window.WorkgateReactAuditDetails?.mount === 'function'"
    )

    # Exercise the actual authenticated Audit controller and HTTP selection.
    now = time.time()
    record = {
        "id": "react-detail-real",
        "tool": "write_file",
        "operation": "files",
        "event": "call",
        "status": "completed",
        "ts": now,
        "input": {"path": "safe.txt", "content": "sample"},
        "output": {"ok": True, "data": {"message": "write completed"}},
    }

    def records_route(route):
        if parse_qs(urlparse(route.request.url).query).get("scope") != [
            "global"
        ]:
            route.continue_()
            return
        response = route.fetch()
        payload = response.json()
        payload["data"]["entries"] = [record]
        payload["data"]["total_matched"] = 1
        payload["data"]["entry"] = record
        route.fulfill(response=response, json=payload)

    def detail_route(route):
        if parse_qs(urlparse(route.request.url).query).get("id") != [
            record["id"]
        ]:
            route.continue_()
            return
        route.fulfill(status=200, json={"ok": True, "data": {"entry": record}})

    page.route("**/api/ui/audit?*", records_route)
    page.route("**/api/ui/audit/detail?*", detail_route)
    harness.navigate("audit")
    detail = page.locator("#audit-detail-body")
    expect(detail).to_have_attribute("data-audit-entry-id", "react-detail-real")
    expect(detail).to_have_attribute("data-expanded-pane", "split")
    expect(detail.locator(".audit-call-panel")).to_have_count(2)
    expect(detail.locator(".audit-call-panel-heading").first).to_have_attribute(
        "aria-expanded", "true"
    )
    request = detail.locator(".audit-call-panel").first
    result = detail.locator(".audit-call-panel").nth(1)
    expect(request.locator(".audit-tree-branch").first).to_be_visible()
    expect(result).to_contain_text("write completed")
    page.locator("#audit-list .audit-entry").first.click()
    expect(detail.locator(".audit-call-panel")).to_have_count(2)
    page.locator("#audit-refresh").click()
    expect(detail).to_have_attribute("data-audit-entry-id", "react-detail-real")

    # Isolated global and session mounts check the exact same rendering logic,
    # without coupling to a particular Audit backend's stored event history.
    page.evaluate("""() => {
      window.__auditedXss = 0;
      window.__auditedCopy = '';
      Object.defineProperty(navigator, 'clipboard', { configurable: true,
        value: { writeText: async text => { window.__auditedCopy = text; } } });
      for (const scope of ['global', 'session']) {
        const host = document.createElement('div');
        host.id = `detail-${scope}-contract`;
        host.className = 'audit-detail-body';
        document.getElementById('app-main').append(host);
        window[`__auditDetail_${scope}`] = window.WorkgateReactAuditDetails.mount(
          host, n => `${n} B`
        );
      }
      window.__detailRecord = {
        id:'same-record', tool:'read_file', event:'call',
        input: { path:'<img src=x onerror="window.__auditedXss=1">',
          args:{numbers:[1,2,3],flag:false} },
        output: { nested: { value: 3, items:[1,2] },
          rows: Array.from({length:80}, (_,i) => `line-${i}`) },
        related_events:[{kind:'response'}], extra_field:'supplemental'
      };
      window.__auditDetail_global.renderEntry(window.__detailRecord);
      window.__auditDetail_session.renderEntry({
        id:'different-session', input:{text:'session independent'}, output:'raw text',
        image_preview:{mime_type:'image/png', data_base64:'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+mWN0AAAAASUVORK5CYII=',
          path:'capture.png',bytes:68}
      });
    }""")
    global_detail = page.locator("#detail-global-contract")
    session_detail = page.locator("#detail-session-contract")
    expect(global_detail.locator(".audit-call-panel")).to_have_count(2)
    expect(session_detail.locator(".audit-call-panel")).to_have_count(2)
    expect(global_detail).to_have_attribute("data-expanded-pane", "split")
    expect(
        session_detail.locator(".audit-image-preview img")
    ).to_have_attribute(
        "src",
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+mWN0AAAAASUVORK5CYII=",
    )
    expect(
        session_detail.locator(".audit-image-preview figcaption")
    ).to_have_text("capture.png (68 B)")
    global_request = global_detail.locator(".audit-call-panel").first
    global_result = global_detail.locator(".audit-call-panel").nth(1)
    expect(global_request).to_contain_text("<img src=x onerror=")
    assert global_request.locator("img").count() == 0
    assert page.evaluate("window.__auditedXss") == 0
    expect(global_result).to_contain_text("supplemental")
    expect(global_result).to_contain_text("response")

    # Pane/Raw state, nested tree disclosure, body focus and scroll must remain
    # attached to the SAME DOM nodes when the record is refreshed/updated.
    global_request.get_by_role("button", name="Raw").click()
    expect(global_request.get_by_role("button", name="Raw")).to_have_attribute(
        "aria-pressed", "true"
    )
    global_result.get_by_role("button", name="Call result").click()
    expect(global_detail).to_have_attribute("data-expanded-pane", "result")
    nested = global_result.locator("details.audit-tree-branch").nth(1)
    nested.locator("summary").first.click()
    expect(nested).to_have_attribute("open", "")
    global_result.get_by_role("button", name="Raw").click()
    expect(global_result.locator(".audit-detail-json")).to_be_visible()
    global_result.get_by_role("button", name="Tree").click()
    expect(nested).to_have_attribute("open", "")
    result_body = global_result.locator(".audit-call-panel-body")
    result_body.evaluate(
        "el => { el.style.maxHeight='45px'; el.scrollTop=40; }"
    )
    result_body.focus()
    expect(result_body).to_be_focused()
    scroll_before = result_body.evaluate("el => el.scrollTop")
    assert scroll_before > 0
    page.evaluate("""() => {
      window.__oldDetailPanel = document.querySelector('#detail-global-contract .audit-call-panel');
      window.__oldResultBody = document.querySelectorAll('#detail-global-contract .audit-call-panel-body')[1];
      window.__oldExpandedTree = document.querySelectorAll('#detail-global-contract .audit-call-panel:nth-child(2) details.audit-tree-branch')[1];
      window.__detailMutations = 0;
      window.__detailMutationRecords = [];
      new MutationObserver(records => {
        for (const record of records) {
          window.__detailMutations += record.type === 'attributes' ? 1 : record.addedNodes.length + record.removedNodes.length;
          window.__detailMutationRecords.push({type:record.type, attribute:record.attributeName,
            target:record.target.outerHTML?.slice(0,260),old:record.oldValue});
        }
      }).observe(document.getElementById('detail-global-contract'), {
        subtree:true, attributes:true, childList:true
      });
      window.__auditDetail_global.renderEntry({...window.__detailRecord});
    }""")
    page.wait_for_timeout(100)
    assert page.evaluate("window.__detailMutations") == 0, page.evaluate(
        "window.__detailMutationRecords"
    )
    assert global_result.locator(".audit-call-panel-body").evaluate(
        "el => el === window.__oldResultBody"
    )
    expect(result_body).to_be_focused()
    assert result_body.evaluate("el => el.scrollTop") == scroll_before
    expect(global_detail).to_have_attribute("data-expanded-pane", "result")
    expect(nested).to_have_attribute("open", "")
    expect(
        global_request.locator(".audit-value-toolbar button").nth(1)
    ).to_have_attribute("aria-pressed", "true")

    # Same selected record, changed output: keep interaction state while
    # updating content; selecting another ID resets the layout to split.
    page.evaluate("""() => {
      window.__auditDetail_global.renderEntry({ ...window.__detailRecord,
        output: {...window.__detailRecord.output,
          nested:{...window.__detailRecord.output.nested, updated: true}}
      });
    }""")
    expect(global_result).to_contain_text("updated")
    assert global_result.locator(".audit-call-panel-body").evaluate(
        "el => el === window.__oldResultBody"
    )
    expect(global_detail).to_have_attribute("data-expanded-pane", "result")
    expect(nested).to_have_attribute("open", "")
    expect(result_body).to_be_focused()
    assert result_body.evaluate("el => el.scrollTop") == scroll_before
    page.evaluate("""() => window.__auditDetail_global.renderEntry({
      id:'next-record', input:'non-JSON',output:{ok:false,error:'next error'}
    })""")
    expect(global_detail).to_have_attribute(
        "data-audit-entry-id", "next-record"
    )
    expect(global_detail).to_have_attribute("data-expanded-pane", "split")
    expect(
        global_request.locator(".audit-value-toolbar button").first
    ).to_be_hidden()
    expect(global_request.locator(".audit-detail-json")).to_be_visible()
    expect(session_detail).to_have_attribute(
        "data-audit-entry-id", "different-session"
    )

    # Clipboard success/error, image failure and session teardown.
    global_result.get_by_role("button", name="Copy").click()
    expect(global_result.get_by_role("button", name="Copied")).to_be_visible()
    assert "next error" in page.evaluate("window.__auditedCopy")
    page.evaluate("""() => {
      Object.defineProperty(navigator, 'clipboard', {configurable:true,
        value:{writeText:async()=>{throw new Error('blocked')}}});
    }""")
    global_request.get_by_role("button", name="Copy").click()
    expect(
        global_request.get_by_role("button", name="Copy failed")
    ).to_be_visible()
    page.evaluate("""() => window.__auditDetail_session.renderEntry({
      id:'different-session', input:{message:'test'}, output:{ok:true},
      image_preview_error:'image too large'
    })""")
    expect(session_detail.locator(".audit-image-preview")).to_have_count(0)
    expect(session_detail.locator(".audit-preview-error")).to_contain_text(
        "image too large"
    )
    page.evaluate(
        """() => window.__auditDetail_session.renderMessage('Session access revoked')"""
    )
    expect(session_detail.locator(".audit-call-panel")).to_have_count(0)
    expect(session_detail.locator(".audit-detail-message")).to_have_text(
        "Session access revoked"
    )
    assert session_detail.get_attribute("data-audit-entry-id") is None
    assert session_detail.get_attribute("data-expanded-pane") is None
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()
