"""Built Hosted Chat workspace against isolated native Control transport."""

import os
import re
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from tests.hosted_chat.test_generation_http import fake_stream
from tests.support.hosted_chat_http import provider, runtime_for
from workgate.control.http.app import build_http_app
from workgate.ui.http.workspace_assets import workspace_asset_routes


@pytest.mark.browser
@pytest.mark.timeout(90)
def test_hosted_chat_workspace_roundtrip(tmp_path, monkeypatch):
    if os.environ.get("WORKGATE_HOSTED_CHAT_E2E") != "1":
        pytest.skip("requires the built workspace and Chromium")
    assets = Path(__file__).resolve().parents[3] / "ui/workspace/client/dist"
    assert (assets / "index.html").is_file()
    runtime = runtime_for(tmp_path)
    provider(runtime)
    calls = fake_stream(monkeypatch)
    app = build_http_app(runtime=runtime)
    # The production mount is separately gated by integration acceptance.
    app.router.routes.extend(workspace_asset_routes("/ui", asset_dir=assets))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while (
                not server.started
                and thread.is_alive()
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            assert server.started
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page()
                    errors = []
                    failures = []
                    page.on(
                        "pageerror", lambda error: errors.append(str(error))
                    )
                    page.on(
                        "response",
                        lambda response: (
                            failures.append((response.status, response.url))
                            if response.url.startswith(origin + "/")
                            and response.status >= 400
                            else None
                        ),
                    )
                    page.goto(origin + "/ui/chat/c/new")
                    composer = page.get_by_test_id("text-input")
                    expect(composer).to_be_visible(timeout=15000)
                    composer.fill("browser smoke prompt")
                    page.get_by_test_id("send-button").click()
                    expect(
                        page.get_by_text("test answer", exact=True)
                    ).to_be_visible(timeout=15000)
                    expect(page).to_have_url(
                        re.compile(r"/ui/chat/c/(?!new$)[^/]+$")
                    )
                    conversation_url = page.url
                    page.reload()
                    expect(
                        page.get_by_text("test answer", exact=True)
                    ).to_be_visible(timeout=15000)
                    expect(page).to_have_url(conversation_url)
                    # Native event streams remain open; wait on the actual UI,
                    # not network idle. Observe effects after the reload.
                    expect(composer).to_be_editable(timeout=15000)
                    page.wait_for_timeout(1000)
                    assert calls == ["browser smoke prompt"]
                    assert not errors
                    assert not failures
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()
