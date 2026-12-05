"""Real Chromium contracts for React files default view, navigation, and preview."""

import base64
import os
import re
import time

import pytest
from playwright.sync_api import Route, expect

from tests.e2e.browser.harness import BrowserHarness

pytestmark = [
    pytest.mark.browser,
    pytest.mark.timeout(120),
    pytest.mark.skipif(
        os.environ.get("WORKGATE_BROWSER_E2E") != "1", reason="Chromium E2E"
    ),
]


def test_react_files_default_reuses_authenticated_files_api(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    workspace = harness.executor_workspace
    directory = workspace / "react-subdir"
    directory.mkdir()
    (directory / "inside.txt").write_text(
        "from React directory", encoding="utf-8"
    )

    # The authenticated default Files view now uses React/SVAR.
    harness.navigate("files")
    expect(page.locator("#connection-state")).to_have_text("Connected")
    expect(page.locator("#file-list.react-files-list")).to_be_visible()
    prototype = page.locator(".wg-files-list")
    expect(prototype).to_be_visible(timeout=10000)
    expect(prototype).to_contain_text("notes.txt", timeout=10000)
    # Pinned SVAR Filemanager renders icon-only mode buttons. Verify actual
    # accessible names and keyboard operation, not pixel/DOM snapshots.
    modes = page.locator("#file-list .wx-modes")
    for name in ("List view", "Grid view", "Column view"):
        control = modes.get_by_role("button", name=name, exact=True)
        expect(control).to_be_visible()
        expect(control).to_have_attribute("title", name)
    modes.get_by_role("button", name="Grid view").focus()
    page.keyboard.press("Enter")
    expect(modes.get_by_role("button", name="Grid view")).to_have_class(
        re.compile(r"\bwx-selected\b")
    )
    expect(modes.get_by_role("button", name="Grid view")).to_have_attribute(
        "title", "Grid view"
    )
    modes.get_by_role("button", name="List view").click()
    expect(modes.get_by_role("button", name="List view")).to_have_class(
        re.compile(r"\bwx-selected\b")
    )
    # Selecting uses WorkGate's existing preview and authenticated request path.
    preview_urls = []

    def count_note_preview(request) -> None:
        if (
            "/api/ui/files/preview?" in request.url
            and "notes.txt" in request.url
        ):
            preview_urls.append(request.url)

    page.on("request", count_note_preview)
    prototype.get_by_text("notes.txt", exact=True).click()
    expect(page.locator("#file-preview-title")).to_have_text("notes.txt")
    expect(page.locator("#file-preview-body")).to_contain_text(
        "executor browser fixture", timeout=10000
    )
    page.wait_for_timeout(100)
    assert len(preview_urls) == 1
    # Keyboard navigation remains usable after a desktop mouse selection.
    page.keyboard.press("ArrowDown")
    expect(page.locator("#file-preview-title")).to_have_text(
        "stale-executor.txt"
    )
    page.keyboard.press("ArrowUp")
    expect(page.locator("#file-preview-title")).to_have_text("notes.txt")
    # A separate deliberate re-selection still refreshes its preview once.
    prototype.get_by_text("notes.txt", exact=True).click()
    page.wait_for_timeout(100)
    assert len(preview_urls) == 3

    # SVAR folder navigation drives the same WorkGate file path/controller.
    prototype.get_by_role("grid").get_by_text(
        "react-subdir", exact=True
    ).dblclick()
    expect(page.locator("#file-breadcrumbs")).to_contain_text("react-subdir")
    expect(prototype).to_contain_text("inside.txt", timeout=10000)
    prototype.get_by_text("inside.txt", exact=True).click()
    expect(page.locator("#file-preview-body")).to_contain_text(
        "from React directory", timeout=10000
    )

    # Existing download tickets work for files reached via SVAR navigation.
    expect(page.locator("#file-download")).to_be_enabled()
    with page.expect_download() as receipt:
        page.locator("#file-download").click()
    assert receipt.value.suggested_filename == "inside.txt"

    # Existing transactional upload is still handled by the Files controller.
    upload = harness.root / "uploaded-proto.txt"
    upload.write_text("React uses the existing upload API", encoding="utf-8")
    page.locator("#file-upload-input").set_input_files(str(upload))
    expect(prototype).to_contain_text("uploaded-proto.txt", timeout=10000)
    assert (
        directory / upload.name
    ).read_text() == "React uses the existing upload API"

    # No duplicate browser authentication/session state is introduced by React.
    assert page.evaluate(
        "typeof window.WorkgateReactFiles.mount === 'function'"
    )
    assert page.evaluate(
        """() => Boolean(document.querySelector('link[href*="react_files_bundle.css"]'))"""
    )

    # A normal reload continues to display the same, single React Files view.
    page.goto(f"{harness.base_url}/ui#files", wait_until="domcontentloaded")
    expect(page.locator("#connection-state")).to_have_text("Connected")
    expect(page.locator("#file-list .wg-files-list")).to_be_visible()
    expect(page.locator("#file-list .file-entry")).to_have_count(0)

    # Preserve mobile list → detail → back navigation.
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{harness.base_url}/ui#files", wait_until="domcontentloaded")
    expect(page.locator("#file-panel")).to_have_attribute(
        "data-mobile-step", "list"
    )
    # The refreshed app can retain the last directory; use its real nav.
    page.locator("#file-breadcrumbs").get_by_role(
        "button", name="Workspace"
    ).click()
    expect(page.locator(".wg-files-list")).to_contain_text(
        "copy-source.txt", timeout=10000
    )
    page.locator(".wg-files-list").get_by_text(
        "copy-source.txt", exact=True
    ).click()
    expect(page.locator("#file-panel")).to_have_attribute(
        "data-mobile-step", "detail"
    )
    expect(page.locator("#file-preview-body")).to_contain_text("copy source")
    page.locator(".mobile-subpage-bar:visible .mobile-subpage-back").click()
    expect(page.locator("#file-panel")).to_have_attribute(
        "data-mobile-step", "list"
    )

    # The component also responds when a browser is resized without reloading.
    page.set_viewport_size({"width": 1440, "height": 1000})
    expect(
        page.locator(".wg-files-list")
        .get_by_role("grid")
        .get_by_text("notes.txt", exact=True)
    ).to_be_visible(timeout=10000)

    harness.assert_clean_browser()


def test_files_folder_selection_after_sort_and_copy(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    page.set_viewport_size({"width": 1280, "height": 720})
    harness.navigate("files")
    grid = page.locator("#file-list").get_by_role("grid")
    grid.get_by_text("notes.txt", exact=True).click()
    page.locator("#file-edit").click()
    page.locator("#file-editor").fill("edited by Chromium\n")
    page.locator("#file-editor-form").get_by_role(
        "button", name="Save file"
    ).click()
    expect(page.locator("#file-state")).to_contain_text("Saved")
    delayed = False

    def delay_stale_preview(route: Route) -> None:
        nonlocal delayed
        if "stale-executor.txt" in route.request.url and not delayed:
            delayed = True
            time.sleep(0.4)
        route.continue_()

    page.route("**/api/ui/files/preview**", delay_stale_preview)
    grid.get_by_text("stale-executor.txt", exact=True).click()
    grid.get_by_text("notes.txt", exact=True).click()
    expect(page.locator("#file-preview-body")).to_contain_text(
        "edited by Chromium"
    )
    page.wait_for_timeout(600)
    page.unroute("**/api/ui/files/preview**", delay_stale_preview)
    page.locator("#file-new-folder").click()
    page.locator("#file-operation-name").fill("archive")
    page.locator("#file-operation-form button[type=submit]").click()
    grid = page.locator("#file-list").get_by_role("grid")
    expect(grid.get_by_text("archive", exact=True)).to_be_visible()
    page.locator("#file-filter").fill("copy-")
    expect(grid.get_by_text("copy-source.txt", exact=True)).to_be_visible()
    page.locator("#file-filter").clear()
    page.locator("#file-sort").select_option("size")
    page.locator("#file-sort-direction").click()
    page.locator("#file-sort").select_option("name")
    grid.get_by_text("copy-source.txt", exact=True).click()
    page.locator("#file-copy").click()
    # A row near the bottom of the viewport must be selectable even when
    # focusing SVAR's grid would normally scroll the document mid-click.
    grid.get_by_text("archive", exact=True).click()
    expect(page.locator("#file-open")).to_be_enabled()
    grid.get_by_text("archive", exact=True).dblclick()
    expect(page.locator("#file-breadcrumbs")).to_contain_text("archive")
    harness.assert_clean_browser()


def test_react_files_navigation_real_and_keyed(
    browser_harness: BrowserHarness,
) -> None:
    harness = browser_harness
    harness.login()
    harness.wait_executor_online()
    page = harness.page
    assert page.evaluate(
        "typeof window.WorkgateReactFilesNavigation?.mount === 'function'"
    )

    directory = harness.executor_workspace / "react-files-nav-directory"
    directory.mkdir(exist_ok=True)
    (directory / "inside.txt").write_text("inside React path", encoding="utf-8")
    harness.navigate("files")
    location = page.locator(
        f'#file-location-executors [data-executor-id="{harness.executor_id}"]'
    )
    expect(location).to_be_visible()
    expect(location).to_have_attribute("aria-current", "true")
    expect(location).to_be_enabled()
    page.locator("#file-path").fill(directory.name)
    page.locator("#file-path-form").get_by_role("button", name="Go").click()
    expect(page.locator("#file-breadcrumbs")).to_contain_text(directory.name)
    expect(page.locator(".wg-files-list")).to_contain_text("inside.txt")
    expect(
        page.locator("#file-breadcrumbs").get_by_role(
            "button", name=directory.name
        )
    ).to_be_disabled()
    page.locator("#file-breadcrumbs").get_by_role(
        "button", name="Workspace"
    ).click()
    expect(page.locator(".wg-files-list")).to_contain_text(directory.name)
    expect(
        page.locator("#file-breadcrumbs").get_by_role(
            "button", name="Workspace"
        )
    ).to_be_disabled()

    # Independent synthetic roots exercise exact source order, selection,
    # disabled/offline, safe text, case-sensitive paths and stable React keys.
    page.evaluate("""() => {
      const locations=document.createElement('nav');locations.id='react-files-locations-contract';
      const crumbs=document.createElement('nav');crumbs.id='react-files-breadcrumbs-contract';
      crumbs.className='file-breadcrumbs';
      document.getElementById('app-main').append(locations,crumbs);
      window.__fileNavClicks={executor:[],path:[]};
      window.__fileNavView=window.WorkgateReactFilesNavigation.mount(locations,crumbs,{
        executor:id=>window.__fileNavClicks.executor.push(id),
        path:path=>window.__fileNavClicks.path.push(path)
      });
      window.__fileLocations=[
        {id:'ex1',name:'Alpha',state:'online'},
        {id:'ex2',name:'<img src=x onerror="window.__fileNavXss=1">',state:'offline'},
        {id:'ex3',name:'Beta',state:'online'}
      ];
      window.__fileCrumbs=[
        {path:'.',label:'Workspace'},
        {path:'alpha',label:'alpha'},
        {path:'alpha/docs',label:'docs'},
        {path:'alpha/docs/notes',label:'notes'}
      ];
      window.__fileNavXss=0;
      window.__fileNavView.renderLocations(window.__fileLocations,'ex1');
      window.__fileNavView.renderBreadcrumbs(window.__fileCrumbs,'alpha/docs/notes',false);
    }""")
    locations = page.locator("#react-files-locations-contract")
    crumbs = page.locator("#react-files-breadcrumbs-contract")
    expect(locations.locator(".file-location-row")).to_have_count(3)
    expect(locations.locator('[data-executor-id="ex1"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(locations.locator('[data-executor-id="ex2"]')).to_be_disabled()
    expect(
        locations.locator('[data-executor-id="ex2"] .file-location-dot')
    ).not_to_have_class("file-location-dot online")
    assert locations.locator("img").count() == 0
    assert page.evaluate("window.__fileNavXss") == 0
    expect(crumbs.locator("button")).to_have_text(
        ["Workspace", "alpha", "docs", "notes"]
    )
    expect(crumbs.locator("button").last).to_be_disabled()
    locations.locator('[data-executor-id="ex3"]').click()
    crumbs.get_by_role("button", name="alpha").click()
    assert page.evaluate("window.__fileNavClicks") == {
        "executor": ["ex3"],
        "path": ["alpha"],
    }

    # Exact cloned snapshots cause zero DOM mutations, retaining focused node
    # and actual scroll; background refresh must not re-create whole rails.
    crumbs.evaluate(
        "el=>{el.style.display='block';el.style.height='24px';el.style.minHeight='0';el.style.overflowY='scroll';el.scrollTop=18;}"
    )
    crumb = crumbs.get_by_role("button", name="alpha")
    crumb.focus()
    expect(crumb).to_be_focused()
    scroll_before = crumbs.evaluate("el=>el.scrollTop")
    assert scroll_before > 0
    page.evaluate("""() => {
      window.__savedFileCrumb=document.activeElement;
      window.__savedFileLocation=document.querySelector('#react-files-locations-contract [data-executor-id="ex3"]');
      window.__fileNavMutations=0;
      for(const id of ['react-files-locations-contract','react-files-breadcrumbs-contract']){
        new MutationObserver(records=>{
          for(const r of records) window.__fileNavMutations +=
            r.type==='attributes'?1:r.addedNodes.length+r.removedNodes.length;
        }).observe(document.getElementById(id),{subtree:true,attributes:true,childList:true});
      }
      window.__fileNavView.renderLocations(window.__fileLocations.map(row=>({...row})),'ex1');
      window.__fileNavView.renderBreadcrumbs(window.__fileCrumbs.map(row=>({...row})),'alpha/docs/notes',false);
    }""")
    assert page.evaluate("window.__fileNavMutations") == 0
    expect(crumb).to_be_focused()
    assert crumb.evaluate("el=>el === window.__savedFileCrumb")
    assert crumbs.evaluate("el=>el.scrollTop") == scroll_before
    assert locations.locator('[data-executor-id="ex3"]').evaluate(
        "el=>el === window.__savedFileLocation"
    )

    page.evaluate("""() => {
      window.__fileNavView.renderLocations([
        {...window.__fileLocations[0],state:'offline'},
        {...window.__fileLocations[1],state:'online',name:'Renamed'},
        window.__fileLocations[2]
      ],'ex2');
      window.__fileNavView.renderBreadcrumbs(window.__fileCrumbs,'alpha/docs/notes',true);
    }""")
    expect(locations.locator('[data-executor-id="ex1"]')).to_be_disabled()
    expect(locations.locator('[data-executor-id="ex2"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(crumbs.locator("button:not(:disabled)")).to_have_count(0)
    assert crumb.evaluate("el=>el === window.__savedFileCrumb")
    page.evaluate("""() => {
      window.__fileNavView.renderBreadcrumbs([{path:'/',label:'/'},
        {path:'/absolute',label:'absolute'}],'/absolute',false);
      window.__fileNavView.renderLocations([], '');
    }""")
    expect(crumbs.locator("button")).to_have_text(["/", "absolute"])
    expect(crumbs.locator("button").last).to_be_disabled()
    expect(locations.locator("button")).to_have_count(0)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= window.innerWidth + 2"
    )
    harness.assert_clean_browser()


_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/B9sAAAAASUVORK5CYII="
)


def test_react_files_preview_real_and_synthetic(
    browser_harness: BrowserHarness,
) -> None:
    h = browser_harness
    h.login()
    h.wait_executor_online()
    (h.executor_workspace / "preview-test.png").write_bytes(_PNG)
    (h.executor_workspace / "preview-test.bin").write_bytes(
        bytes.fromhex("00ff1020")
    )
    h.navigate("files")
    page = h.page
    assert page.evaluate(
        "typeof window.WorkgateReactFilesPreview?.mount === 'function'"
    )
    grid = page.locator("#file-list .wg-files-list")
    grid.get_by_text("notes.txt", exact=True).click()
    expect(page.locator("#file-preview-title")).to_have_text("notes.txt")
    expect(
        page.locator("#file-preview-body .file-preview-text")
    ).to_contain_text("executor browser fixture")
    grid.get_by_text("preview-test.png", exact=True).click()
    image = page.locator("#file-preview-body img.file-preview-image")
    expect(image).to_be_visible()
    expect(image).to_have_attribute(
        "src", re.compile(r"^data:image/.*;base64,")
    )
    assert image.evaluate("img => img.naturalWidth") == 1
    grid.get_by_text("preview-test.bin", exact=True).click()
    expect(
        page.locator("#file-preview-body .file-preview-text")
    ).to_contain_text("00ff1020")
    expect(page.locator("#file-preview-meta")).to_contain_text("hex")
    # Ordinary file editing must continue hiding the React host while retaining
    # the JS form and its conflict/save workflow.
    grid.get_by_text("notes.txt", exact=True).click()
    page.locator("#file-edit").click()
    expect(page.locator("#file-preview-body")).to_be_hidden()
    expect(page.locator("#file-editor-form")).to_be_visible()
    page.locator("#file-editor-cancel").click()
    expect(page.locator("#file-preview-body")).to_be_visible()

    # No backend, auth, or media fixtures are needed for these view contracts.
    page.evaluate("""() => {
      const host = document.createElement('div');
      host.id = 'react-file-preview-contract';
      document.getElementById('app-main').append(host);
      window.__previewCalls = [];
      window.__filePreview = window.WorkgateReactFilesPreview.mount(
        host, (dir, path) => window.__previewCalls.push([dir, path]));
      window.__filePreview.render({kind:'message', message:'<img src=x onerror=alert(1)>'});
    }""")
    contract = page.locator("#react-file-preview-contract")
    expect(contract).to_contain_text("<img src=x onerror=alert(1)>")
    assert contract.locator("img").count() == 0

    page.evaluate("""() => window.__filePreview.render({
      kind: 'directory', directory:'/safe', entries:[
        {name:'<script>unsafe</script>',path:'/safe/x',type:'dir'},
        {name:'data.txt',path:'/safe/data.txt',type:'file'},
        {name:'link',path:'/safe/link',type:'link'}
      ]
    })""")
    expect(contract.locator(".file-preview-entry")).to_have_count(3)
    expect(contract).to_contain_text("<script>unsafe</script>")
    assert contract.locator("script").count() == 0
    contract.locator(".file-preview-entry").first.click()
    assert page.evaluate("window.__previewCalls") == [["/safe", "/safe/x"]]
    page.evaluate(
        """() => window.__filePreview.render({kind:'directory',entries:[]})"""
    )
    expect(contract).to_contain_text("Directory is empty.")
    page.evaluate("""() => window.__filePreview.render({
      kind:'text', language:'python', source:'print(42)',
      tokens: window.WorkgateSyntax.tokenize('print(42)', 'python')
    })""")
    expect(contract.locator(".syntax-code.language-python")).to_have_text(
        "print(42)"
    )
    expect(contract.locator(".syntax-token.syntax-number")).to_have_text("42")
    page.evaluate("""() => window.__filePreview.render({
      kind:'text',language:'plain',source:'A <b>literal</b>'
    })""")
    expect(contract.locator("pre")).to_have_text("A <b>literal</b>")
    assert contract.locator("b").count() == 0
    h.assert_clean_browser()
