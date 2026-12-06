"""Built Hosted Chat workspace against isolated native Control transport."""

import asyncio
import json
import os
import re
import socket
import threading
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from tests.hosted_chat.test_generation_http import fake_stream
from tests.support.hosted_chat_http import provider, runtime_for

from workgate_chat.hosted_chat import http as hosted_chat
from workgate_chat.hosted_chat.agents.agents import AgentRepository
from workgate_chat.hosted_chat.http.workspace_assets import (
    workspace_asset_routes,
)
from workgate_chat.hosted_chat.memory.memory import MemoryRepository
from workgate_chat.hosted_chat.providers.provider_common import (
    ModelFinish,
    ModelToolCall,
)
from workgate_chat.hosted_chat.providers.provider_profiles import (
    ProviderRepository,
)
from workgate_chat.hosted_chat.storage.bookmarks import Bookmarks
from workgate_chat.hosted_chat.storage.credential_cipher import CredentialCipher
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_control.control.http.app import build_http_app


@pytest.mark.browser
@pytest.mark.timeout(90)
@pytest.mark.parametrize(
    "scenario",
    [
        "plain",
        "organization",
        "unread",
        "bookmark",
        "model-selection",
        "model-pin",
        "memory-management",
        "memory-optout",
        "agent-builder",
        "project",
        "approval",
        "approval-batch",
        "upload",
        "steer-recovery",
        "fifo",
        "fifo-abort",
        "compact",
    ],
)
def test_hosted_chat_workspace_roundtrip(tmp_path, monkeypatch, scenario):
    if os.environ.get("WORKGATE_HOSTED_CHAT_E2E") != "1":
        pytest.skip("requires the built workspace and Chromium")
    assets = Path(__file__).resolve().parents[3] / "ui/workspace/client/dist"
    assert (assets / "index.html").is_file()
    runtime = runtime_for(tmp_path)
    if scenario == "agent-builder":
        root = tmp_path / "agent-fixture"
        root.mkdir()
        (root / "config.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "研究": {
                            "type": "http",
                            "url": "https://fixture.invalid/mcp",
                        },
                        "disabled": {
                            "type": "http",
                            "enabled": False,
                            "url": "https://disabled.invalid/mcp",
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        runtime.config = replace(
            runtime.config, agent_bridge_enabled=True, agent_config_dir=root
        )
        runtime.agent_bridge._settings = runtime.config
    db = provider(runtime)
    released = threading.Event()
    if scenario in {"approval", "approval-batch"}:
        calls = []
        original = hosted_chat.run_authenticated_generation

        async def stream(profile, messages, **kwargs):
            calls.append(messages[-1]["role"])
            if not any(message["role"] == "tool" for message in messages):
                yield ModelToolCall(
                    "remember",
                    "set_memory",
                    {"key": "style", "value": "Use concise answers."},
                )
                if scenario == "approval-batch":
                    yield ModelToolCall(
                        "remember-two",
                        "set_memory",
                        {"key": "format", "value": "Prefer plain text."},
                    )
            else:
                yield "test answer"

        async def execute(*args, **kwargs):
            return await original(
                *args, **kwargs, stream_tools=stream, stream_text=stream
            )

        monkeypatch.setattr(
            hosted_chat, "run_authenticated_generation", execute
        )
    elif scenario == "model-selection":
        calls = []
        original = hosted_chat.run_authenticated_generation

        async def model_stream(profile, messages, **kwargs):
            calls.append(
                (profile.channel, profile.model, messages[-1]["content"])
            )
            yield (
                "test answer"
                if profile.model == "test-model"
                else "second model answer"
            )

        async def model_execute(*args, **kwargs):
            return await original(
                *args,
                **kwargs,
                stream_tools=model_stream,
                stream_text=model_stream,
            )

        monkeypatch.setattr(
            hosted_chat, "run_authenticated_generation", model_execute
        )
    elif scenario == "compact":
        calls = []
        WorkspaceRepository(db).save_setting(
            "local-user",
            "endpoints",
            {"summarization": {"parameters": {"maxSummaryTokens": 128}}},
        )
        original = hosted_chat.run_authenticated_generation

        async def compact_stream(profile, messages, **kwargs):
            if kwargs.get("emit_finish_reason"):
                calls.append("summary")
                assert not kwargs.get("tools")
                yield "Earlier context."
                yield ModelFinish("openai", "stop")
            else:
                calls.append("answer")
                yield "Answer " * 100

        async def compact_execute(*args, **kwargs):
            return await original(
                *args,
                **kwargs,
                stream_tools=compact_stream,
                stream_text=compact_stream,
            )

        monkeypatch.setattr(
            hosted_chat, "run_authenticated_generation", compact_execute
        )
    elif scenario in {"fifo", "fifo-abort"}:
        calls = []
        original = hosted_chat.run_authenticated_generation

        async def fifo_stream(profile, messages, **kwargs):
            calls.append(messages[-1]["content"])
            while not released.is_set():
                await asyncio.sleep(0.05)
            yield "test answer"

        async def fifo_execute(*args, **kwargs):
            return await original(
                *args,
                **kwargs,
                stream_tools=fifo_stream,
                stream_text=fifo_stream,
            )

        monkeypatch.setattr(
            hosted_chat, "run_authenticated_generation", fifo_execute
        )
    else:
        calls = fake_stream(
            monkeypatch,
            pause=asyncio.Event() if scenario == "steer-recovery" else None,
        )
    app = build_http_app(runtime=runtime)
    # The production mount is separately gated by integration acceptance.
    app.router.routes[0:0] = workspace_asset_routes("/ui", asset_dir=assets)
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
                    record = None
                    if scenario == "upload":
                        with page.expect_response(
                            lambda response: (
                                response.request.method == "POST"
                                and response.url.endswith("/api/ui/chat/files")
                            )
                        ) as upload:
                            page.locator(
                                'input[type="file"]'
                            ).first.set_input_files(
                                {
                                    "name": "browser-fixture.txt",
                                    "mimeType": "text/plain",
                                    "buffer": b"Browser fixture content.",
                                }
                            )
                        assert upload.value.status == 201
                        record = upload.value.json()
                        expect(
                            page.get_by_text(
                                "browser-fixture.txt", exact=True
                            ).first
                        ).to_be_visible(timeout=15000)
                    if scenario == "compact":
                        composer.fill("Question " + "detail " * 160)
                        page.get_by_test_id("send-button").click()
                        expect(
                            page.get_by_text(
                                re.compile(r"Answer Answer Answer")
                            )
                        ).to_be_visible(timeout=15000)
                        expect(page).to_have_url(
                            re.compile(
                                r"/ui/chat/c/(?!new(?:[?#]|$))[^/?#]+(?:[?#].*)?$"
                            )
                        )
                        cid = urlsplit(page.url).path.rsplit("/", 1)[-1]
                        repo = WorkspaceRepository(db)
                        before = repo.messages("local-user", cid)["messages"]
                        assert len(before) == 2
                        page.get_by_role(
                            "button", name=re.compile(r"Context usage")
                        ).click()
                        compact = page.get_by_role(
                            "button", name="Compact context", exact=True
                        )
                        expect(compact).to_be_enabled(timeout=15000)
                        compact.click()
                        expect(
                            page.get_by_role(
                                "button",
                                name="You compacted the context",
                                exact=True,
                            )
                        ).to_be_visible(timeout=15000)
                        after = repo.messages("local-user", cid)["messages"]
                        assert after[:2] == before
                        assert len(after) == 3
                        assert (
                            after[-1]["parentMessageId"]
                            == before[-1]["messageId"]
                        )
                        assert after[-1]["manualCompaction"] is True
                        assert after[-1]["content"][0]["type"] == "summary"
                        page.reload()
                        expect(
                            page.get_by_role(
                                "button",
                                name="You compacted the context",
                                exact=True,
                            )
                        ).to_be_visible(timeout=15000)
                        assert calls == ["answer", "summary"]
                        assert not errors
                        assert not failures
                        return
                    composer.fill("browser smoke prompt")
                    if scenario in {"fifo", "fifo-abort"}:
                        with page.expect_response(
                            lambda response: (
                                response.request.method == "POST"
                                and response.url.endswith(
                                    "/api/ui/chat/generations"
                                )
                            )
                        ) as started:
                            page.get_by_test_id("send-button").click()
                        assert started.value.status == 202
                        generation = started.value.json()
                        expect(page).to_have_url(
                            re.compile(
                                r"/ui/chat/c/(?!new(?:[?#]|$))[^/?#]+(?:[?#].*)?$"
                            )
                        )
                        for message in ("follow-up one", "follow-up two"):
                            composer.fill(message)
                            page.get_by_test_id(
                                "during-run-send-button"
                            ).click()
                            expect(
                                page.get_by_test_id(
                                    "queued-message-row"
                                ).get_by_text(message, exact=True)
                            ).to_be_visible()
                        if scenario == "fifo-abort":
                            deadline = time.monotonic() + 10
                            while not calls and time.monotonic() < deadline:
                                page.wait_for_timeout(50)
                            assert calls == ["browser smoke prompt"]
                            path = (
                                origin
                                + "/api/ui/chat/generations/"
                                + generation["runId"]
                            )
                            assert page.request.post(path + "/abort").ok
                            row = page.get_by_test_id(
                                "queued-message-row"
                            ).filter(has_text="follow-up one")
                            expect(
                                row.get_by_role(
                                    "button", name="Send now", exact=True
                                )
                            ).to_be_visible(timeout=15000)
                            page.wait_for_timeout(1000)
                            assert calls == ["browser smoke prompt"]
                            expect(
                                page.get_by_test_id("queued-message-row")
                            ).to_have_count(2)
                            row.get_by_role(
                                "button", name="Send now", exact=True
                            ).click()
                            released.set()
                            expect(
                                page.get_by_text("test answer", exact=True)
                            ).to_have_count(2, timeout=20000)
                            expect(
                                page.get_by_test_id("queued-message-row")
                            ).to_have_count(0)
                            page.wait_for_timeout(1000)
                            assert calls == [
                                "browser smoke prompt",
                                "follow-up one",
                                "follow-up two",
                            ]
                            assert not errors
                            assert not failures
                            return
                        released.set()
                        expect(
                            page.get_by_text("test answer", exact=True)
                        ).to_have_count(3, timeout=20000)
                        expect(
                            page.get_by_test_id("queued-message-row")
                        ).to_have_count(0)
                        expect(composer).to_be_editable()
                        page.wait_for_timeout(1000)
                        assert calls == [
                            "browser smoke prompt",
                            "follow-up one",
                            "follow-up two",
                        ]
                        messages = WorkspaceRepository(db).messages(
                            "local-user",
                            urlsplit(page.url).path.rsplit("/", 1)[-1],
                        )["messages"]
                        assert len(messages) == 6
                        assert all(
                            b["parentMessageId"] == a["messageId"]
                            for a, b in zip(
                                messages[:-1], messages[1:], strict=True
                            )
                        )
                        assert not errors
                        assert not failures
                        return
                    if scenario == "steer-recovery":
                        with page.expect_response(
                            lambda response: (
                                response.request.method == "POST"
                                and response.url.endswith(
                                    "/api/ui/chat/generations"
                                )
                            )
                        ) as started:
                            page.get_by_test_id("send-button").click()
                        assert started.value.status == 202
                        generation = started.value.json()
                        deadline = time.monotonic() + 10
                        while not calls and time.monotonic() < deadline:
                            page.wait_for_timeout(50)
                        assert len(calls) == 1
                        path = (
                            origin
                            + "/api/ui/chat/generations/"
                            + generation["runId"]
                        )
                        queued = page.request.post(
                            path + "/steering",
                            data={
                                "text": "recover my follow-up",
                                "clientSteerId": "browser-recovery",
                            },
                        )
                        assert queued.ok, queued.text()
                        assert page.request.post(path + "/abort").ok
                        expect(page).to_have_url(
                            re.compile(
                                r"/ui/chat/c/(?!new(?:[?#]|$))[^/?#]+(?:[?#].*)?$"
                            )
                        )
                        page.reload()
                        row = page.get_by_test_id("native-recovery-row")
                        expect(row).to_contain_text(
                            "recover my follow-up", timeout=15000
                        )
                        row.get_by_role("button", name="Edit message").click()
                        expect(composer).to_have_value(
                            "recover my follow-up", timeout=15000
                        )
                        expect(row).to_have_count(0)
                        assert (
                            page.request.get(path + "/steering").json()[
                                "leftoverSteers"
                            ]
                            == []
                        )
                        page.wait_for_timeout(1000)
                        assert len(calls) == 1
                        assert not errors
                        assert not failures
                        return
                    page.get_by_test_id("send-button").click()
                    if scenario in {"approval", "approval-batch"}:
                        review = page.locator("#pending-tool-approval-panel")
                        expect(review).to_be_visible(timeout=15000)
                        assert MemoryRepository(db).list("local-user") == []
                        page.reload()
                        expect(review).to_be_visible(timeout=15000)
                        assert MemoryRepository(db).list("local-user") == []
                        approve = review.get_by_role(
                            "button", name="Approve", exact=True
                        )
                        expect(approve).to_have_count(
                            2 if scenario == "approval-batch" else 1
                        )
                        for button in approve.all():
                            button.click()
                        review.get_by_role(
                            "button", name="Continue", exact=True
                        ).click()
                    expect(
                        page.get_by_text("test answer", exact=True)
                    ).to_be_visible(timeout=15000)
                    expect(page).to_have_url(
                        re.compile(
                            r"/ui/chat/c/(?!new(?:[?#]|$))[^/?#]+(?:[?#].*)?$"
                        )
                    )
                    # Model-selection query parameters may disappear on reload.
                    conversation_url = origin + urlsplit(page.url).path
                    if scenario == "model-selection":
                        ProviderRepository(db, CredentialCipher(db)).save(
                            {
                                "name": "测试通道",
                                "provider": "openai",
                                "models": ["second-model"],
                                "base_url": "https://models.invalid/v1",
                                "api_key": "test-secret",
                            }
                        )
                    page.reload()
                    expect(
                        page.get_by_text("test answer", exact=True)
                    ).to_be_visible(timeout=15000)
                    expect(page).to_have_url(
                        re.compile(
                            re.escape(conversation_url) + r"(?:[?#].*)?$"
                        )
                    )
                    # Native event streams remain open; wait on the actual UI,
                    # not network idle. Observe effects after the reload.
                    expect(composer).to_be_editable(timeout=15000)
                    page.wait_for_timeout(1000)
                    if scenario == "agent-builder":
                        repo = AgentRepository(db)
                        page.get_by_test_id("nav-panel-agents").click()
                        panel = page.get_by_role(
                            "form", name="Agent configuration form", exact=True
                        )
                        expect(panel).to_be_visible(timeout=15000)
                        panel.get_by_role(
                            "textbox", name="Agent name", exact=True
                        ).fill("Browser agent fixture")
                        panel.get_by_placeholder(
                            "The system instructions that the agent uses"
                        ).fill("Answer concisely.")
                        panel.locator("#provider").click()
                        panel.get_by_role(
                            "combobox", name="Provider", exact=True
                        ).click()
                        page.get_by_role("option").filter(
                            has_text="test-provider"
                        ).click()
                        panel.get_by_role(
                            "combobox", name="Model", exact=True
                        ).click()
                        page.get_by_role("option").filter(
                            has_text="test-model"
                        ).click()
                        panel.get_by_role(
                            "button", name="Back to builder", exact=True
                        ).click()
                        panel.get_by_role(
                            "button", name="Add tools", exact=True
                        ).click()
                        library = page.get_by_role(
                            "dialog", name="Tool Library"
                        )
                        access = library.get_by_role(
                            "combobox",
                            name="Default machine access",
                            exact=True,
                        )
                        expect(access).to_have_value("none")
                        access.select_option("read")
                        all_servers = library.get_by_role(
                            "checkbox",
                            name="Allow all registered servers",
                            exact=True,
                        )
                        expect(all_servers).to_be_checked()
                        all_servers.uncheck()
                        mcp_server_checkbox = library.get_by_role(
                            "checkbox", name="研究", exact=True
                        )
                        expect(mcp_server_checkbox).to_be_enabled(timeout=15000)
                        mcp_server_checkbox.check()
                        expect(
                            library.get_by_role(
                                "checkbox", name="disabled", exact=True
                            )
                        ).to_be_disabled()
                        library.get_by_role(
                            "button", name="Close", exact=True
                        ).click()
                        panel.get_by_role(
                            "button", name="Create", exact=True
                        ).click()
                        expect(
                            panel.get_by_role("button", name="Save", exact=True)
                        ).to_be_visible(timeout=15000)
                        [agent] = repo.list("local-user")["data"]
                        assert agent["name"] == "Browser agent fixture"
                        assert agent["instructions"] == "Answer concisely."
                        assert agent["machine_default_permission"] == "read"
                        assert agent["machine_permissions"] == {}
                        assert agent["mcp_servers"] == ["研究"]
                        assert (
                            agent["provider"] == "test-provider"
                            and agent["model"] == "test-model"
                        )
                        panel.get_by_role(
                            "textbox", name="Agent name", exact=True
                        ).fill("Updated browser agent fixture")
                        panel.get_by_role(
                            "button", name="Save", exact=True
                        ).click()
                        deadline = time.monotonic() + 10
                        while time.monotonic() < deadline:
                            updated = repo.get("local-user", agent["id"])
                            if (
                                updated
                                and updated["name"]
                                == "Updated browser agent fixture"
                            ):
                                break
                            page.wait_for_timeout(50)
                        updated = repo.get("local-user", agent["id"])
                        assert (
                            updated
                            and updated["name"]
                            == "Updated browser agent fixture"
                        )
                        assert updated["version"] > agent["version"]
                        assert updated["mcp_servers"] == ["研究"]
                        panel.get_by_role(
                            "button", name="Add tools", exact=True
                        ).click()
                        expect(all_servers).not_to_be_checked()
                        expect(mcp_server_checkbox).to_be_checked()
                        mcp_server_checkbox.uncheck()
                        library.get_by_role(
                            "button", name="Close", exact=True
                        ).click()
                        # Two snapshots with the same name and no timestamps must remain distinct.
                        panel.get_by_placeholder(
                            "The system instructions that the agent uses"
                        ).fill("A third revision.")
                        panel.get_by_role(
                            "button", name="Save", exact=True
                        ).click()
                        deadline = time.monotonic() + 10
                        while time.monotonic() < deadline:
                            third = repo.get("local-user", agent["id"])
                            if (
                                third
                                and third["instructions"] == "A third revision."
                            ):
                                break
                            page.wait_for_timeout(50)
                        third = repo.get("local-user", agent["id"])
                        assert third and third["version"] == 3
                        assert third["mcp_servers"] == []
                        panel.get_by_role(
                            "button", name="Version", exact=True
                        ).click()
                        expect(
                            page.get_by_role("heading", name="Version History")
                        ).to_be_visible()
                        current = page.get_by_role("listitem").filter(
                            has_text="Version 3"
                        )
                        expect(current).to_have_attribute(
                            "aria-current", "true"
                        )
                        earlier = page.get_by_role("listitem").filter(
                            has_text="Version 2"
                        )
                        earlier.hover()
                        earlier.get_by_role(
                            "button", name="Restore", exact=True
                        ).click()
                        dialog = page.get_by_role(
                            "dialog",
                            name="Are you sure you want to restore this version?",
                        )
                        dialog.get_by_role(
                            "button", name="Restore", exact=True
                        ).click()
                        expect(
                            page.get_by_text(
                                "Version restored successfully", exact=True
                            )
                        ).to_be_visible()
                        restored = repo.get("local-user", agent["id"])
                        assert restored and restored["version"] == 4
                        assert (
                            restored["name"] == updated["name"]
                            and restored["instructions"]
                            == updated["instructions"]
                        )
                        expect(
                            page.get_by_role("listitem").filter(
                                has_text="Version 4"
                            )
                        ).to_have_attribute("aria-current", "true")
                        assert restored["machine_default_permission"] == "read"
                        assert restored["machine_permissions"] == {}
                        assert restored["mcp_servers"] == ["研究"]
                        assert calls == ["browser smoke prompt"]
                    elif scenario == "memory-optout":
                        repo = WorkspaceRepository(db)

                        def open_memory_settings():
                            page.get_by_role(
                                "button", name="Account Settings", exact=True
                            ).click()
                            page.get_by_test_id("nav-settings").click()
                            page.get_by_role(
                                "tab", name="Data & Privacy", exact=True
                            ).click()
                            toggle = page.get_by_role(
                                "switch",
                                name="Reference saved memories",
                                exact=True,
                            )
                            expect(toggle).to_be_enabled(timeout=15000)
                            return toggle

                        toggle = open_memory_settings()
                        expect(toggle).to_be_checked()
                        toggle.click()
                        expect(toggle).not_to_be_checked()
                        expect(toggle).to_be_enabled()
                        assert (
                            repo.setting("local-user", "user.memories", True)
                            is False
                        )
                        page.reload()
                        expect(
                            page.get_by_text("test answer", exact=True)
                        ).to_be_visible(timeout=15000)
                        toggle = open_memory_settings()
                        expect(toggle).not_to_be_checked()
                        toggle.click()
                        expect(toggle).to_be_checked()
                        expect(toggle).to_be_enabled()
                        assert (
                            repo.setting("local-user", "user.memories", False)
                            is True
                        )
                        assert calls == ["browser smoke prompt"]
                    elif scenario == "memory-management":
                        repo = MemoryRepository(db)
                        panel_button = page.get_by_test_id("nav-panel-memories")
                        expect(panel_button).to_be_visible(timeout=15000)
                        panel_button.click()
                        panel = page.get_by_role(
                            "region", name="Memories", exact=True
                        )
                        panel.get_by_role(
                            "button", name="Create Memory", exact=True
                        ).click()
                        dialog = page.get_by_role(
                            "dialog", name="Create Memory"
                        )
                        dialog.locator("#memory-key").fill("browser_fixture")
                        dialog.locator("#memory-value").fill(
                            "A browser test memory."
                        )
                        dialog.get_by_role(
                            "button", name="Create Memory", exact=True
                        ).click()
                        expect(dialog).to_have_count(0)
                        expect(
                            panel.get_by_text(
                                "A browser test memory.", exact=True
                            )
                        ).to_be_visible()
                        [stored] = repo.list("local-user")
                        assert (
                            stored["key"] == "browser_fixture"
                            and stored["value"] == "A browser test memory."
                        )
                        memory_id = stored["_id"]
                        panel.get_by_role(
                            "button", name="Edit", exact=True
                        ).click()
                        edit = page.get_by_role("dialog", name="Edit Memory")
                        edit.locator("#memory-value").fill(
                            "Updated browser test memory."
                        )
                        edit.get_by_role(
                            "button", name="Save", exact=True
                        ).click()
                        expect(edit).to_have_count(0)
                        expect(
                            panel.get_by_text(
                                "Updated browser test memory.", exact=True
                            )
                        ).to_be_visible()
                        [stored] = repo.list("local-user")
                        assert (
                            stored["_id"] == memory_id
                            and stored["value"]
                            == "Updated browser test memory."
                        )
                        WorkspaceRepository(db).save_setting(
                            "local-user", "user.memories", False
                        )
                        page.reload()
                        expect(
                            page.get_by_text("test answer", exact=True)
                        ).to_be_visible(timeout=15000)
                        if not panel.is_visible():
                            panel_button.click()
                        expect(
                            panel.get_by_text(
                                "Updated browser test memory.", exact=True
                            )
                        ).to_be_visible(timeout=15000)
                        panel.get_by_role(
                            "button", name="Delete", exact=True
                        ).click()
                        delete = page.get_by_role(
                            "dialog", name="Delete Memory"
                        )
                        delete.get_by_role(
                            "button", name="Delete", exact=True
                        ).click()
                        expect(delete).to_have_count(0)
                        expect(
                            panel.get_by_text(
                                "Updated browser test memory.", exact=True
                            )
                        ).to_have_count(0)
                        assert repo.list("local-user") == []
                        assert calls == ["browser smoke prompt"]
                    elif scenario == "model-pin":
                        cid = urlsplit(page.url).path.rsplit("/", 1)[-1]
                        repo = WorkspaceRepository(db)
                        selector = page.get_by_test_id("model-selector-button")
                        selector.click()
                        page.locator("#model-search").fill("test-model")
                        option = page.get_by_role("option").filter(
                            has_text="test-model"
                        )
                        option.hover()
                        option.get_by_role(
                            "button", name="Pin", exact=True
                        ).click()
                        expect(
                            option.get_by_role(
                                "button", name="Unpin", exact=True
                            )
                        ).to_be_visible()
                        deadline = time.monotonic() + 10
                        while time.monotonic() < deadline:
                            if repo.setting(
                                "local-user", "workspace.preferences", {}
                            ).get("favorites"):
                                break
                            page.wait_for_timeout(50)
                        assert repo.setting(
                            "local-user", "workspace.preferences", {}
                        )["favorites"] == [
                            {"model": "test-model", "endpoint": "test-provider"}
                        ]
                        saved = repo.conversation("local-user", cid)
                        assert saved is not None and not saved.get("pinned")
                        page.reload()
                        expect(selector).to_contain_text(
                            "test-model", timeout=15000
                        )
                        selector.click()
                        page.locator("#model-search").fill("test-model")
                        expect(
                            option.get_by_role(
                                "button", name="Unpin", exact=True
                            )
                        ).to_be_visible()
                        option.get_by_role(
                            "button", name="Unpin", exact=True
                        ).click()
                        deadline = time.monotonic() + 10
                        while time.monotonic() < deadline:
                            if (
                                repo.setting(
                                    "local-user", "workspace.preferences", {}
                                ).get("favorites")
                                == []
                            ):
                                break
                            page.wait_for_timeout(50)
                        assert (
                            repo.setting(
                                "local-user", "workspace.preferences", {}
                            )["favorites"]
                            == []
                        )
                        assert calls == ["browser smoke prompt"]
                    elif scenario == "model-selection":
                        cid = urlsplit(page.url).path.rsplit("/", 1)[-1]
                        repo = WorkspaceRepository(db)
                        selector = page.get_by_test_id("model-selector-button")
                        selector.click()
                        page.locator("#model-search").fill("second-model")
                        page.get_by_text("second-model", exact=True).click()
                        expect(selector).to_contain_text("second-model")
                        deadline = time.monotonic() + 10
                        while time.monotonic() < deadline:
                            saved = repo.conversation("local-user", cid)
                            if (
                                saved is not None
                                and saved["model"] == "second-model"
                            ):
                                break
                            page.wait_for_timeout(50)
                        saved = repo.conversation("local-user", cid)
                        assert (
                            saved is not None
                            and saved["endpoint"] == "测试通道"
                            and saved["model"] == "second-model"
                        )
                        page.reload()
                        expect(selector).to_contain_text(
                            "second-model", timeout=15000
                        )
                        expect(
                            page.get_by_text("test answer", exact=True)
                        ).to_be_visible()
                        composer.fill("follow-up after model change")
                        page.get_by_test_id("send-button").click()
                        expect(
                            page.get_by_text("second model answer", exact=True)
                        ).to_be_visible(timeout=15000)
                        assert calls == [
                            (
                                "test-provider",
                                "test-model",
                                "browser smoke prompt",
                            ),
                            (
                                "测试通道",
                                "second-model",
                                "follow-up after model change",
                            ),
                        ]
                    elif scenario == "bookmark":
                        cid = urlsplit(page.url).path.rsplit("/", 1)[-1]
                        repo = WorkspaceRepository(db)
                        bookmarks = Bookmarks(db)
                        menu = page.get_by_test_id("bookmark-menu")
                        expect(menu).to_be_visible(timeout=15000)
                        menu.click()
                        page.get_by_role(
                            "menuitem", name="New Tag", exact=True
                        ).click()
                        dialog = page.get_by_role("dialog", name="New Tag")
                        dialog.get_by_role(
                            "textbox", name="Title", exact=True
                        ).fill("Browser bookmark fixture")
                        dialog.get_by_role(
                            "button", name="Save", exact=True
                        ).click()
                        expect(dialog).to_have_count(0)
                        [bookmark] = bookmarks.list("local-user")
                        assert bookmark["tag"] == "Browser bookmark fixture"
                        saved = repo.conversation("local-user", cid)
                        assert saved is not None and saved["tags"] == [
                            "Browser bookmark fixture"
                        ]
                        page.reload()
                        expect(menu).to_have_attribute(
                            "aria-pressed", "true", timeout=15000
                        )
                        menu.click()
                        selected = page.get_by_role(
                            "menuitemcheckbox",
                            name="Browser bookmark fixture",
                            exact=True,
                        )
                        expect(selected).to_be_visible()
                        selected.click()
                        expect(menu).to_have_attribute("aria-pressed", "false")
                        saved = repo.conversation("local-user", cid)
                        assert saved is not None and saved["tags"] == []
                        assert len(bookmarks.list("local-user")) == 1
                        assert calls == ["browser smoke prompt"]
                    elif scenario == "unread":
                        cid = urlsplit(page.url).path.rsplit("/", 1)[-1]
                        repo = WorkspaceRepository(db)
                        page.get_by_test_id("new-chat-button").click()
                        expect(page).to_have_url(
                            re.compile(r"/ui/chat/c/new(?:[?#].*)?$")
                        )
                        row = page.get_by_role(
                            "grid", name="Conversations"
                        ).get_by_test_id("convo-item")
                        expect(row).to_have_count(1)
                        row.hover()
                        row.get_by_role(
                            "button", name="Conversation Menu Options"
                        ).click()
                        page.get_by_role(
                            "menuitem", name="Mark as unread", exact=True
                        ).click()
                        expect(
                            row.get_by_role("img", name="Unread", exact=True)
                        ).to_be_visible()
                        marker = repo.unread("local-user")[cid]
                        assert marker.startswith("manual:")
                        page.reload()
                        expect(
                            row.get_by_role("img", name="Unread", exact=True)
                        ).to_be_visible(timeout=15000)
                        assert repo.unread("local-user")[cid] == marker
                        with page.expect_response(
                            lambda response: (
                                response.request.method == "POST"
                                and response.url.endswith(
                                    f"/conversations/{cid}/unread"
                                )
                            )
                        ) as acknowledged:
                            row.click()
                        assert acknowledged.value.ok
                        assert acknowledged.value.request.post_data_json == {
                            "unread": False,
                            "expected": marker,
                        }
                        assert acknowledged.value.json()["marker"] is None
                        expect(
                            page.get_by_text("test answer", exact=True)
                        ).to_be_visible(timeout=15000)
                        expect(
                            row.get_by_role("img", name="Unread", exact=True)
                        ).to_have_count(0)
                        assert cid not in repo.unread("local-user")
                        assert calls == ["browser smoke prompt"]
                    elif scenario == "project":
                        cid = urlsplit(page.url).path.rsplit("/", 1)[-1]
                        repo = WorkspaceRepository(db)
                        projects = page.get_by_role(
                            "button", name="Projects", exact=True
                        )
                        if projects.get_attribute("aria-expanded") == "false":
                            projects.click()
                        page.get_by_role(
                            "button", name="New project", exact=True
                        ).click()
                        dialog = page.get_by_role(
                            "dialog", name="Create project"
                        )
                        dialog.get_by_role("textbox", name="Project name").fill(
                            "Browser project fixture"
                        )
                        dialog.get_by_role(
                            "button", name="Create project", exact=True
                        ).click()
                        expect(dialog).to_have_count(0)
                        [project] = repo.projects("local-user")["projects"]
                        assert project["name"] == "Browser project fixture"
                        pid = project["id"]
                        page.goto(conversation_url)
                        menu = page.locator(f'[data-conversation-menu="{cid}"]')
                        menu.click()
                        page.get_by_role(
                            "menuitem", name="Change project", exact=True
                        ).click()
                        assignment = page.locator(
                            "#project-conversation-dialog"
                        )
                        assignment.locator("#change-project-select").click()
                        assignment.get_by_text(
                            "Browser project fixture", exact=True
                        ).click()
                        assignment.get_by_role(
                            "button", name="Save", exact=True
                        ).click()
                        expect(assignment).to_have_count(0)
                        saved = repo.conversation("local-user", cid)
                        assert saved is not None and saved["projectId"] == pid
                        page.reload()
                        expect(
                            page.get_by_text("test answer", exact=True)
                        ).to_be_visible(timeout=15000)
                        saved = repo.conversation("local-user", cid)
                        assert saved is not None and saved["projectId"] == pid
                        # Explicitly reveal lazy row actions after reload. The
                        # project may initialize before the current chat loads.
                        project_row = page.get_by_role(
                            "button", name="Browser project fixture", exact=True
                        )
                        expect(project_row).to_be_visible(timeout=15000)
                        if (
                            project_row.get_attribute("aria-expanded")
                            == "false"
                        ):
                            project_row.click()
                        project_chats = page.get_by_test_id(
                            f"project-chats-{pid}"
                        )
                        expect(
                            project_chats.get_by_test_id("convo-item")
                        ).to_have_count(1)
                        expect(
                            page.get_by_role(
                                "grid", name="Conversations"
                            ).get_by_test_id("convo-item")
                        ).to_have_count(0)
                        project_chats.get_by_test_id("convo-item").hover()
                        project_menu = project_chats.get_by_role(
                            "button", name="Conversation Menu Options"
                        )
                        expect(menu).to_have_count(1)
                        project_menu.click()
                        page.get_by_role(
                            "menuitem", name="Remove from project", exact=True
                        ).click()
                        expect(
                            page.get_by_text(
                                "Project assignment updated", exact=True
                            )
                        ).to_be_visible()
                        saved = repo.conversation("local-user", cid)
                        assert saved is not None and saved["projectId"] is None
                        assert calls == ["browser smoke prompt"]
                    elif scenario == "organization":
                        cid = urlsplit(page.url).path.rsplit("/", 1)[-1]
                        repo = WorkspaceRepository(db)

                        def stored_conversation():
                            saved = repo.conversation("local-user", cid)
                            assert saved is not None
                            return saved

                        menu = page.locator(f'[data-conversation-menu="{cid}"]')
                        expect(menu).to_be_attached(timeout=15000)
                        menu.click()
                        page.get_by_role(
                            "menuitem", name="Rename", exact=True
                        ).click()
                        name = page.get_by_role(
                            "textbox", name="New Conversation Title"
                        )
                        name.fill("Browser organization fixture")
                        name.press("Enter")
                        expect(
                            page.get_by_text(
                                "Browser organization fixture", exact=True
                            ).first
                        ).to_be_visible()
                        assert (
                            stored_conversation()["title"]
                            == "Browser organization fixture"
                        )
                        menu.click()
                        page.get_by_role(
                            "menuitem", name="Pin", exact=True
                        ).click()
                        pinned = page.locator(
                            '[data-pinned-section="conversations"]'
                        )
                        expect(
                            pinned.get_by_text(
                                "Browser organization fixture", exact=True
                            )
                        ).to_be_visible()
                        assert stored_conversation()["pinned"] is True
                        page.reload()
                        expect(
                            pinned.get_by_text(
                                "Browser organization fixture", exact=True
                            )
                        ).to_be_visible(timeout=15000)
                        menu.click()
                        page.get_by_role(
                            "menuitem", name="Unpin", exact=True
                        ).click()
                        expect(
                            pinned.get_by_text(
                                "Browser organization fixture", exact=True
                            )
                        ).to_have_count(0)
                        assert stored_conversation()["pinned"] is False
                        menu.click()
                        page.get_by_role(
                            "menuitem", name="Archive", exact=True
                        ).click()
                        expect(menu).to_have_count(0)
                        assert stored_conversation()["isArchived"] is True
                        page.reload()
                        expect(menu).to_have_count(0)
                        assert stored_conversation()["isArchived"] is True
                        assert calls == ["browser smoke prompt"]
                    elif scenario in {"approval", "approval-batch"}:
                        assert calls == ["user", "tool"]
                        expected_values = {"Use concise answers."}
                        expected_ids = ["remember"]
                        if scenario == "approval-batch":
                            expected_values.add("Prefer plain text.")
                            expected_ids.append("remember-two")
                        assert {
                            item["value"]
                            for item in MemoryRepository(db).list("local-user")
                        } == expected_values
                        messages = WorkspaceRepository(db).messages(
                            "local-user", conversation_url.rsplit("/", 1)[-1]
                        )["messages"]
                        tools = [
                            part["tool_call"]
                            for part in messages[-1]["content"]
                            if part["type"] == "tool_call"
                        ]
                        assert [tool["id"] for tool in tools] == expected_ids
                        assert len(
                            {tool["nativeStepId"] for tool in tools}
                        ) == len(expected_ids)
                        for tool in tools:
                            assert tool["nativeStepId"].startswith("native:")
                            assert tool["runStepStatus"] == "completed"
                            assert tool["progress"] == 1
                            assert tool["function"] == {
                                "name": "set_memory",
                                "arguments": "",
                                "output": None,
                            }
                        if scenario == "approval-batch":
                            group = page.get_by_test_id("tool-call-group-panel")
                            expect(group).to_have_count(1)
                            expect(group).to_have_attribute(
                                "aria-hidden", "true"
                            )
                            group.locator("..").locator(
                                "button[aria-expanded]"
                            ).first.click()
                            expect(group).to_have_attribute(
                                "aria-hidden", "false"
                            )
                        tool_rows = page.get_by_test_id("tool-call")
                        expect(tool_rows).to_have_count(len(expected_ids))
                        for row, expected_id in zip(
                            tool_rows.all(), expected_ids, strict=True
                        ):
                            expect(row).to_have_attribute(
                                "data-tool-call-id", expected_id
                            )
                            expect(row).to_contain_text("Ran Save Memory")
                    elif scenario == "upload":
                        assert record is not None
                        expect(
                            page.get_by_text(
                                "browser-fixture.txt", exact=True
                            ).first
                        ).to_be_visible(timeout=15000)
                        download = page.request.get(origin + record["filepath"])
                        assert download.ok
                        assert download.body() == b"Browser fixture content."
                        assert len(calls) == 1
                        assert "Browser fixture content." in repr(calls[0])
                        messages = WorkspaceRepository(db).messages(
                            "local-user", conversation_url.rsplit("/", 1)[-1]
                        )["messages"]
                        assert any(
                            file.get("file_id") == record["file_id"]
                            for message in messages
                            for file in message.get("files", [])
                        )
                    else:
                        assert calls == ["browser smoke prompt"]
                    assert not errors
                    assert not failures
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()
