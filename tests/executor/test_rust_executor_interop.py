"""Cross-language interop test: Python ControlRuntime <-> Rust native Executor."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.routing import Route

from workgate_control.control.executor_transport import ExecutorTransport
from workgate_control.control.http.executor_routes import executor_routes
from workgate_control.control.state import ControlState, ExecutorTrustRecord
from workgate_core.persistence import SqliteStateStore
from workgate_core.version import __version__
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.ids import new_executor_id, new_session_id

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CRATE_DIR = _REPO_ROOT / "crates" / "workgate-executor"
_BIN_NAME = "workgate-executor.exe" if os.name == "nt" else "workgate-executor"
_DEBUG_BIN = _CRATE_DIR / "target" / "debug" / _BIN_NAME


def _ensure_rust_binary() -> Path | None:
    if _DEBUG_BIN.is_file():
        return _DEBUG_BIN
    if (
        os.environ.get("WORKGATE_BUILD_RUST_IN_PYTEST") != "1"
        or shutil.which("cargo") is None
    ):
        return None
    proc = subprocess.run(
        ["cargo", "build", "--manifest-path", str(_CRATE_DIR / "Cargo.toml")],
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0 or not _DEBUG_BIN.is_file():
        return None
    return _DEBUG_BIN


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_rust_executor_connects_and_executes_against_python_control(
    tmp_path: Path,
) -> None:
    binary = _ensure_rust_binary()
    if binary is None:
        pytest.skip("Rust toolchain / workgate-executor binary not available")

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    state_dir = tmp_path / "control-state"

    store = SqliteStateStore(lambda: state_dir)
    state = ControlState(store)
    state.start()

    executor_id = new_executor_id()
    credential = new_executor_credential()
    state.put_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="rust-native-interop",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1,
        )
    )

    transport = ExecutorTransport(
        state,
        max_pending_commands=4,
        heartbeat_interval_s=5,
        offline_after_s=20,
        poll_timeout_s=2,
    )
    transport.start()

    port = _free_port()
    control_url = f"http://127.0.0.1:{port}"

    async def _interop_page(_request: Request) -> HTMLResponse:
        return HTMLResponse(
            "<html><body style='height:1500px'>"
            "<button id='go' onmouseover=\"document.getElementById('hov').textContent='hovered-ok'\" "
            "onclick=\"document.getElementById('out').textContent='cdp-clicked-ok'\">Go</button>"
            "<select id='sel' onchange=\"document.getElementById('sel_out').textContent=this.value\">"
            "<option value='opt1'>One</option><option value='opt2'>Two</option></select>"
            "<input id='inp' onkeydown=\"if(event.key==='Enter')document.getElementById('key_out').textContent='enter-ok'\">"
            "<input id='up' type='file' onchange=\"document.getElementById('up_out').textContent=this.files[0].name\">"
            "<div id='out'>cdp-initial</div>"
            "<div id='hov'>no-hover</div>"
            "<div id='sel_out'>opt1</div>"
            "<div id='key_out'>no-key</div>"
            "<div id='up_out'>no-file</div>"
            "</body></html>"
        )

    app = Starlette(
        routes=[
            *executor_routes(transport),
            Route("/_interop_test_page", _interop_page),
        ]
    )
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning"
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    profile_path = tmp_path / "profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "version": 1,
                "control_url": control_url,
                "executor_id": executor_id,
                "credential": credential,
            }
        ),
        encoding="utf-8",
    )

    # Wait for uvicorn to start listening.
    for _ in range(50):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started

    # 1. Verify `validate` subcommand succeeds against live Control.
    val_proc = await asyncio.create_subprocess_exec(
        str(binary),
        "validate",
        "--profile",
        str(profile_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    val_out, val_err = await asyncio.wait_for(
        val_proc.communicate(), timeout=15
    )
    assert val_proc.returncode == 0, f"validate failed: {val_out!r} {val_err!r}"

    # 2. Spawn `run` subcommand and verify hello + live RPC dispatch.
    exec_proc = await asyncio.create_subprocess_exec(
        str(binary),
        "run",
        "--profile",
        str(profile_path),
        "--default-workdir",
        str(workdir),
        "--workgate-version",
        __version__,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        for _ in range(100):
            if await transport.inventory(executor_id) is not None:
                break
            await asyncio.sleep(0.05)

        live = await transport.inventory(executor_id)
        assert live is not None, "Rust executor did not complete hello"
        assert live.runtime.ownership == "self-contained"
        assert "sessions.v1" in live.capabilities

        session_id = new_session_id()
        created = await transport.call(
            executor_id,
            op="session.create",
            session_id=session_id,
            args={"workdir": "."},
            timeout_s=10.0,
        )
        assert created.ok, created

        written = await transport.call(
            executor_id,
            op="write_file",
            session_id=session_id,
            args={"path": "greeting.txt", "content": "hello-rust-sqlite"},
            timeout_s=10.0,
        )
        assert written.ok, written

        read_res = await transport.call(
            executor_id,
            op="read",
            session_id=session_id,
            args={"path": "greeting.txt"},
            timeout_s=10.0,
        )
        assert read_res.ok, read_res
        assert isinstance(read_res.result, dict)
        snap_id = read_res.result["snapshot_id"]
        assert read_res.result["content"] == (
            f"[greeting.txt#{snap_id}]\n1:hello-rust-sqlite"
        )

        # Raw read selector returns unnumbered text
        raw_read = await transport.call(
            executor_id,
            op="read",
            session_id=session_id,
            args={"path": "greeting.txt:raw"},
            timeout_s=10.0,
        )
        assert raw_read.ok and isinstance(raw_read.result, dict)
        assert raw_read.result["content"] == "hello-rust-sqlite"

        # Grounded hashline_edit round-trip + connector search/fetch + run_python_code + dashboard
        hl_edit = await transport.call(
            executor_id,
            op="hashline_edit",
            session_id=session_id,
            args={
                "input": f"[greeting.txt#{snap_id}]\n1:hello-rust-sqlite\n+hello-rust-hashline\n"
            },
            timeout_s=10.0,
        )
        assert hl_edit.ok and isinstance(hl_edit.result, dict), hl_edit
        assert hl_edit.result["hunk_count"] == 1

        ws_search = await transport.call(
            executor_id,
            op="workspace_search",
            session_id=session_id,
            args={"query": "hello-rust-hashline"},
            timeout_s=10.0,
        )
        assert ws_search.ok and isinstance(ws_search.result, dict)
        ws_results = ws_search.result["results"]
        assert isinstance(ws_results, list) and len(ws_results) == 1

        fetched = await transport.call(
            executor_id,
            op="fetch",
            session_id=session_id,
            args={"id": "greeting.txt"},
            timeout_s=10.0,
        )
        assert fetched.ok and isinstance(fetched.result, dict)
        assert fetched.result["text"] == "hello-rust-hashline"

        py_run = await transport.call(
            executor_id,
            op="run_python_code",
            session_id=session_id,
            args={"code": "print('py-ok')"},
            timeout_s=15.0,
        )
        assert py_run.ok and isinstance(py_run.result, dict)
        py_stdout = py_run.result["stdout"]
        assert isinstance(py_stdout, str) and py_stdout.strip() == "py-ok"

        dash = await transport.call(
            executor_id,
            op="dashboard_snapshot",
            session_id=session_id,
            args={},
            timeout_s=10.0,
        )
        assert dash.ok and isinstance(dash.result, dict)
        sess_count = dash.result["session_count"]
        assert isinstance(sess_count, int) and sess_count >= 1

        bash_res = await transport.call(
            executor_id,
            op="bash",
            session_id=session_id,
            args={"command": "cat greeting.txt"},
            timeout_s=10.0,
        )
        assert bash_res.ok, bash_res
        assert isinstance(bash_res.result, dict)
        assert bash_res.result["exit_code"] == 0
        assert bash_res.result["stdout"] == "hello-rust-hashline"

        edit_res = await transport.call(
            executor_id,
            op="edit_lines",
            session_id=session_id,
            args={
                "path": "greeting.txt",
                "start_line": 1,
                "end_line": 1,
                "replacement": "line-1\nrust-needle-line",
            },
            timeout_s=10.0,
        )
        assert edit_res.ok, edit_res

        glob_res = await transport.call(
            executor_id,
            op="glob_search",
            session_id=session_id,
            args={"pattern": "*.txt"},
            timeout_s=10.0,
        )
        assert glob_res.ok, glob_res
        assert isinstance(glob_res.result, dict)
        assert glob_res.result["paths"] == ["greeting.txt"]

        search_res = await transport.call(
            executor_id,
            op="search",
            session_id=session_id,
            args={"pattern": "rust-needle"},
            timeout_s=10.0,
        )
        assert search_res.ok, search_res
        assert isinstance(search_res.result, dict)
        matches = search_res.result["matches"]
        assert isinstance(matches, list) and len(matches) == 1
        first_match = matches[0]
        assert isinstance(first_match, dict)
        assert first_match["line"] == 2

        tree_res = await transport.call(
            executor_id,
            op="tree_view",
            session_id=session_id,
            args={"depth": 2},
            timeout_s=10.0,
        )
        assert tree_res.ok, tree_res
        assert isinstance(tree_res.result, dict)
        entries = tree_res.result["entries"]
        assert isinstance(entries, list) and len(entries) >= 1
        first_entry = entries[0]
        assert first_entry == "greeting.txt"

        del_res = await transport.call(
            executor_id,
            op="delete_file_or_dir",
            session_id=session_id,
            args={"path": "greeting.txt"},
            timeout_s=10.0,
        )
        assert del_res.ok, del_res
        assert not (workdir / "greeting.txt").exists()

        job_start = await transport.call(
            executor_id,
            op="job.start_reserved",
            session_id=session_id,
            args={
                "job_id": "job_rust_interop",
                "command": "echo async-job-ok",
                "name": "interop-job",
            },
            timeout_s=10.0,
        )
        assert job_start.ok, job_start
        assert isinstance(job_start.result, dict)
        job_res = job_start.result["result"]
        assert isinstance(job_res, dict) and job_res["attempt"] == 1

        job_output = ""
        job_status = "running"
        for _ in range(40):
            lookup = await transport.call(
                executor_id,
                op="job.lookup_attempt",
                session_id=session_id,
                args={"job_id": "job_rust_interop", "attempt": 1, "lines": 50},
                timeout_s=10.0,
            )
            assert lookup.ok, lookup
            assert isinstance(lookup.result, dict)
            job_info = lookup.result["job"]
            assert isinstance(job_info, dict)
            job_status = str(job_info["status"])
            job_output = str(lookup.result["output"])
            if job_status != "running":
                break
            await asyncio.sleep(0.05)
        assert job_status == "succeeded"
        assert "async-job-ok" in job_output

        batch = await transport.call(
            executor_id,
            op="job.list_attempts",
            session_id=session_id,
            args={"attempts": [{"job_id": "job_rust_interop", "attempt": 1}]},
            timeout_s=10.0,
        )
        assert batch.ok, batch
        assert isinstance(batch.result, dict)
        receipts = batch.result["receipts"]
        assert isinstance(receipts, list) and len(receipts) == 1
        first_receipt = receipts[0]
        assert isinstance(first_receipt, dict)
        assert first_receipt["state"] == "matching"
        receipt_job = first_receipt["job"]
        assert isinstance(receipt_job, dict)
        assert receipt_job["status"] == "succeeded"

        pty_cmd = "cmd" if os.name == "nt" else "cat"
        pty_start = await transport.call(
            executor_id,
            op="shell.start_reserved",
            session_id=session_id,
            args={
                "shell_id": "sh_rust_interop",
                "command": pty_cmd,
                "rows": 24,
                "cols": 80,
            },
            timeout_s=10.0,
        )
        assert pty_start.ok, pty_start

        pty_send = await transport.call(
            executor_id,
            op="send_persistent_shell_input",
            session_id=session_id,
            args={
                "shell_id": "sh_rust_interop",
                "input_text": "rust-pty-live",
                "enter": True,
            },
            timeout_s=10.0,
        )
        assert pty_send.ok, pty_send

        pty_output = ""
        for _ in range(40):
            pty_read = await transport.call(
                executor_id,
                op="read_persistent_shell_output",
                session_id=session_id,
                args={"shell_id": "sh_rust_interop", "lines": 50},
                timeout_s=10.0,
            )
            assert pty_read.ok, pty_read
            assert isinstance(pty_read.result, dict)
            pty_output = str(pty_read.result["output"])
            if "rust-pty-live" in pty_output:
                break
            await asyncio.sleep(0.05)
        assert "rust-pty-live" in pty_output

        pty_resize = await transport.call(
            executor_id,
            op="resize_persistent_shell",
            session_id=session_id,
            args={"shell_id": "sh_rust_interop", "rows": 40, "cols": 120},
            timeout_s=10.0,
        )
        assert pty_resize.ok, pty_resize

        pty_kill = await transport.call(
            executor_id,
            op="kill_persistent_shell",
            session_id=session_id,
            args={"shell_id": "sh_rust_interop"},
            timeout_s=10.0,
        )
        assert pty_kill.ok, pty_kill

        synthetic_token = "AKIA" + "0" * 16
        (workdir / "leak.env").write_text(
            f"TEST_KEY={synthetic_token}\n", encoding="utf-8"
        )
        scan_res = await transport.call(
            executor_id,
            op="secret_scan",
            session_id=session_id,
            args={"glob": "*.env"},
            timeout_s=10.0,
        )
        assert scan_res.ok, scan_res
        assert isinstance(scan_res.result, dict)
        findings = scan_res.result["findings"]
        assert isinstance(findings, list) and len(findings) == 1
        first_finding = findings[0]
        assert isinstance(first_finding, dict)
        assert first_finding["rule"] == "aws_access_key"
        assert first_finding["redacted_preview"] == "AKIA****"

        tx_stat = await transport.call(
            executor_id,
            op="transfer_stat",
            session_id=session_id,
            args={"path": "leak.env"},
            timeout_s=10.0,
        )
        assert tx_stat.ok, tx_stat
        assert isinstance(tx_stat.result, dict)
        tx_sha = str(tx_stat.result["sha256"])

        tx_chunk = await transport.call(
            executor_id,
            op="transfer_read_chunk",
            session_id=session_id,
            args={"path": "leak.env", "offset": 0, "length": 1024},
            timeout_s=10.0,
        )
        assert tx_chunk.ok, tx_chunk
        assert isinstance(tx_chunk.result, dict)
        chunk_b64 = str(tx_chunk.result["data_b64"])

        tx_begin = await transport.call(
            executor_id,
            op="transfer_begin_write",
            session_id=session_id,
            args={
                "transfer_id": "tx_interop_1",
                "path": "leak_copy.env",
                "overwrite": True,
            },
            timeout_s=10.0,
        )
        assert tx_begin.ok, tx_begin

        tx_write = await transport.call(
            executor_id,
            op="transfer_write_chunk",
            session_id=session_id,
            args={
                "transfer_id": "tx_interop_1",
                "offset": 0,
                "data_b64": chunk_b64,
            },
            timeout_s=10.0,
        )
        assert tx_write.ok, tx_write

        tx_done = await transport.call(
            executor_id,
            op="transfer_finish_write",
            session_id=session_id,
            args={
                "transfer_id": "tx_interop_1",
                "expected_sha256": tx_sha,
            },
            timeout_s=10.0,
        )
        assert tx_done.ok, tx_done
        assert (workdir / "leak_copy.env").read_bytes() == (
            workdir / "leak.env"
        ).read_bytes()

        # Verify ui.executor_diagnostics + ui.config.inspect / ui.config.save
        diag_res = await transport.call(
            executor_id,
            op="ui.executor_diagnostics",
            session_id=session_id,
            args={},
            timeout_s=10.0,
        )
        assert diag_res.ok and isinstance(diag_res.result, dict)
        assert diag_res.result["runtime"] == "rust-native"

        cfg_path = str(tmp_path / "exec_cfg.json")
        cfg_insp = await transport.call(
            executor_id,
            op="ui.config.inspect",
            session_id=session_id,
            args={"config_path": cfg_path},
            timeout_s=10.0,
        )
        assert cfg_insp.ok and isinstance(cfg_insp.result, dict)
        assert cfg_insp.result["editable"] is True
        assert cfg_insp.result["status"] == "running"
        assert isinstance(cfg_insp.result["fields"], list)
        cfg_rev = str(cfg_insp.result["revision"])
        cfg_save = await transport.call(
            executor_id,
            op="ui.config.save",
            session_id=session_id,
            args={
                "config_path": cfg_path,
                "revision": cfg_rev,
                "changes": {"interop_check": True},
            },
            timeout_s=10.0,
        )
        assert cfg_save.ok, cfg_save

        # Verify WebUI Files field-level contract against live Rust Executor
        ui_wr = await transport.call(
            executor_id,
            op="ui.files.write",
            session_id=session_id,
            args={"path": "ui_contract.txt", "content": "contract-ok"},
            timeout_s=10.0,
        )
        assert ui_wr.ok and isinstance(ui_wr.result, dict)
        assert ui_wr.result["bytes"] == 11

        ui_list = await transport.call(
            executor_id,
            op="ui.files.list",
            session_id=session_id,
            args={"path": "."},
            timeout_s=10.0,
        )
        assert ui_list.ok and isinstance(ui_list.result, dict)
        for key in (
            "path",
            "parent",
            "count",
            "limit_count",
            "is_truncated",
            "mutations",
        ):
            assert key in ui_list.result, f"missing ui.files.list key: {key}"

        ui_cont = await transport.call(
            executor_id,
            op="ui.files.content",
            session_id=session_id,
            args={"path": "ui_contract.txt"},
            timeout_s=10.0,
        )
        assert ui_cont.ok and isinstance(ui_cont.result, dict)
        assert ui_cont.result["kind"] == "text"
        assert isinstance(ui_cont.result["file_sha256"], str)

        ui_chunk = await transport.call(
            executor_id,
            op="ui.files.download.chunk",
            session_id=session_id,
            args={"path": "ui_contract.txt", "offset": 0, "length": 64},
            timeout_s=10.0,
        )
        assert ui_chunk.ok and isinstance(ui_chunk.result, dict)
        assert ui_chunk.result["bytes"] == 11
        assert isinstance(ui_chunk.result["sha256"], str)

        # Verify gui.stream.attach echoes Control grant.stream_id & connected=True
        gui_stream = await transport.call(
            executor_id,
            op="gui.stream.attach",
            session_id=session_id,
            args={
                "stream_id": "gstream_ctrl_contract",
                "session_id": session_id,
                "window_id": "desktop",
                "include_frame": False,
            },
            timeout_s=10.0,
        )
        assert gui_stream.ok and isinstance(gui_stream.result, dict)
        assert gui_stream.result["stream_id"] == "gstream_ctrl_contract"
        assert gui_stream.result["connected"] is True

        # Verify unified job op + session helpers + ui.terminals.list
        job_u = await transport.call(
            executor_id,
            op="job",
            session_id=session_id,
            args={"list_jobs": True},
            timeout_s=10.0,
        )
        assert job_u.ok and isinstance(job_u.result, dict)
        assert isinstance(job_u.result["jobs"], list)

        orient = await transport.call(
            executor_id,
            op="session.orientation",
            session_id=session_id,
            args={},
            timeout_s=10.0,
        )
        assert orient.ok and isinstance(orient.result, dict)
        assert "workdir" in orient.result

        # Verify list_agent_skills over live Control <-> Rust Executor RPC
        skills_res = await transport.call(
            executor_id,
            op="list_agent_skills",
            session_id=session_id,
            args={},
            timeout_s=10.0,
        )
        assert skills_res.ok and isinstance(skills_res.result, dict)

        # Verify edit_lines snapshot_id grounding (valid & stale rejection)
        (workdir / "snap_edit.txt").write_text(
            "alpha\nbeta\n", encoding="utf-8"
        )
        snap_read = await transport.call(
            executor_id,
            op="read",
            session_id=session_id,
            args={"path": "snap_edit.txt"},
            timeout_s=10.0,
        )
        assert snap_read.ok and isinstance(snap_read.result, dict)
        good_snap = str(snap_read.result["snapshot_id"])
        good_edit = await transport.call(
            executor_id,
            op="edit_lines",
            session_id=session_id,
            args={
                "path": "snap_edit.txt",
                "start_line": 1,
                "end_line": 1,
                "replacement": "ALPHA",
                "snapshot_id": good_snap,
            },
            timeout_s=10.0,
        )
        assert good_edit.ok, good_edit
        stale_edit = await transport.call(
            executor_id,
            op="edit_lines",
            session_id=session_id,
            args={
                "path": "snap_edit.txt",
                "start_line": 1,
                "end_line": 1,
                "replacement": "STALE",
                "snapshot_id": good_snap,
            },
            timeout_s=10.0,
        )
        assert not stale_edit.ok

        # Real headless Chromium CDP E2E when browser.v1 is available on host
        if "browser.v1" in live.capabilities:
            b_start = await transport.call(
                executor_id,
                op="browser_session",
                session_id=session_id,
                args={
                    "action": "start",
                    "headless": True,
                    "url": f"{control_url}/_interop_test_page",
                },
                timeout_s=30.0,
            )
            assert b_start.ok and isinstance(b_start.result, dict), b_start
            bsid = str(b_start.result["browser_session_id"])
            try:
                b_snap1 = await transport.call(
                    executor_id,
                    op="browser_snapshot",
                    session_id=session_id,
                    args={
                        "browser_session_id": bsid,
                        "screenshot": True,
                        "screenshot_path": "cdp_shot.png",
                    },
                    timeout_s=30.0,
                )
                assert b_snap1.ok and isinstance(b_snap1.result, dict), b_snap1
                assert "cdp-initial" in str(b_snap1.result.get("text", ""))
                assert (workdir / "cdp_shot.png").is_file()
                assert (workdir / "cdp_shot.png").stat().st_size > 100

                # Existing screenshot_path must never be overwritten
                dup_shot = await transport.call(
                    executor_id,
                    op="browser_snapshot",
                    session_id=session_id,
                    args={
                        "browser_session_id": bsid,
                        "screenshot": True,
                        "screenshot_path": "cdp_shot.png",
                    },
                    timeout_s=15.0,
                )
                assert not dup_shot.ok

                (workdir / "upload_sample.txt").write_text(
                    "up", encoding="utf-8"
                )
                b_act = await transport.call(
                    executor_id,
                    op="browser_act",
                    session_id=session_id,
                    args={
                        "browser_session_id": bsid,
                        "actions": [
                            {"type": "hover", "selector": "#go"},
                            {"type": "click", "selector": "#go"},
                            {
                                "type": "select_option",
                                "selector": "#sel",
                                "value": "opt2",
                            },
                            {
                                "type": "press",
                                "selector": "#inp",
                                "key": "Enter",
                            },
                            {"type": "scroll", "dy": 120},
                            {
                                "type": "upload_file",
                                "selector": "#up",
                                "path": "upload_sample.txt",
                            },
                        ],
                    },
                    timeout_s=15.0,
                )
                assert b_act.ok, b_act

                b_snap2 = await transport.call(
                    executor_id,
                    op="browser_snapshot",
                    session_id=session_id,
                    args={
                        "browser_session_id": bsid,
                        "screenshot": False,
                    },
                    timeout_s=15.0,
                )
                assert b_snap2.ok and isinstance(b_snap2.result, dict), b_snap2
                body_txt = str(b_snap2.result.get("text", ""))
                assert "cdp-clicked-ok" in body_txt
                assert "hovered-ok" in body_txt
                assert "opt2" in body_txt
                assert "enter-ok" in body_txt
                assert "upload_sample.txt" in body_txt
            finally:
                await transport.call(
                    executor_id,
                    op="browser_session",
                    session_id=session_id,
                    args={
                        "action": "close",
                        "browser_session_id": bsid,
                        "save_storage_state_path": "saved_state.json",
                    },
                    timeout_s=10.0,
                )
            saved_st = json.loads(
                (workdir / "saved_state.json").read_text(encoding="utf-8")
            )
            assert isinstance(saved_st.get("cookies"), list)

        # Live WebUI Terminal Bridge + ui.terminals.* E2E
        tb_start = await transport.call(
            executor_id,
            op="ui.terminals.start",
            session_id=session_id,
            args={
                "shell_id": "sh_bridge_e2e",
                "command": pty_cmd,
                "rows": 24,
                "cols": 80,
            },
            timeout_s=10.0,
        )
        assert tb_start.ok, tb_start
        tb_open = await transport.call(
            executor_id,
            op="open_terminal_bridge",
            session_id=session_id,
            args={"shell_id": "sh_bridge_e2e", "cols": 80, "rows": 24},
            timeout_s=10.0,
        )
        assert tb_open.ok and isinstance(tb_open.result, dict), tb_open
        bridge_id = str(tb_open.result["bridge_id"])
        tb_wr = await transport.call(
            executor_id,
            op="write_terminal_bridge",
            session_id=session_id,
            args={"bridge_id": bridge_id, "data_b64": "YnJpZGdlLW9rCg=="},
            timeout_s=10.0,
        )
        assert tb_wr.ok, tb_wr
        tb_rsz = await transport.call(
            executor_id,
            op="resize_terminal_bridge",
            session_id=session_id,
            args={"bridge_id": bridge_id, "cols": 100, "rows": 30},
            timeout_s=10.0,
        )
        assert tb_rsz.ok, tb_rsz
        tb_close = await transport.call(
            executor_id,
            op="close_terminal_bridge",
            session_id=session_id,
            args={"bridge_id": bridge_id},
            timeout_s=10.0,
        )
        assert tb_close.ok, tb_close
        tb_kill = await transport.call(
            executor_id,
            op="ui.terminals.kill",
            session_id=session_id,
            args={"shell_id": "sh_bridge_e2e"},
            timeout_s=10.0,
        )
        assert tb_kill.ok, tb_kill

        # Live transfer/extra (pack_dir + unpack_archive), transfer.http_download & peer P2P E2E
        (workdir / "pack_src").mkdir()
        (workdir / "pack_src" / "item.txt").write_text(
            "packed-ok", encoding="utf-8"
        )
        packed = await transport.call(
            executor_id,
            op="transfer_pack_dir",
            session_id=session_id,
            args={"path": "pack_src", "archive_path": "pack.tar"},
            timeout_s=10.0,
        )
        assert packed.ok, packed
        unpacked = await transport.call(
            executor_id,
            op="transfer_unpack_archive",
            session_id=session_id,
            args={"archive_path": "pack.tar", "dst_path": "pack_dst"},
            timeout_s=10.0,
        )
        assert unpacked.ok, unpacked
        assert (workdir / "pack_dst" / "item.txt").read_text(
            encoding="utf-8"
        ) == "packed-ok"

        http_dl = await transport.call(
            executor_id,
            op="transfer.http_download",
            session_id=session_id,
            args={
                "url": f"{control_url}/_interop_test_page",
                "path": "dl_page.html",
            },
            timeout_s=10.0,
        )
        assert http_dl.ok and "cdp-initial" in (
            workdir / "dl_page.html"
        ).read_text(encoding="utf-8")

        p_prep = await transport.call(
            executor_id,
            op="peer.probe_prepare",
            session_id=session_id,
            args={"bind_host": "127.0.0.1"},
            timeout_s=10.0,
        )
        assert p_prep.ok and isinstance(p_prep.result, dict), p_prep
        p_conn = await transport.call(
            executor_id,
            op="peer.probe_connect",
            session_id=session_id,
            args={
                "host": "127.0.0.1",
                "port": p_prep.result["port"],
                "token": p_prep.result["token"],
            },
            timeout_s=10.0,
        )
        assert (
            p_conn.ok
            and isinstance(p_conn.result, dict)
            and p_conn.result["connected"] is True
        )

        # Live P2P transfer (peer_prepare -> peer_send -> peer_status) over loopback TCP
        (workdir / "p2p_src.bin").write_bytes(b"p2p-live-payload-12345")
        tp_prep = await transport.call(
            executor_id,
            op="transfer.peer_prepare",
            session_id=session_id,
            args={"path": "p2p_dst.bin", "bind_host": "127.0.0.1"},
            timeout_s=10.0,
        )
        assert tp_prep.ok and isinstance(tp_prep.result, dict), tp_prep
        tp_send = await transport.call(
            executor_id,
            op="transfer.peer_send",
            session_id=session_id,
            args={
                "host": "127.0.0.1",
                "port": tp_prep.result["port"],
                "token": tp_prep.result["token"],
                "path": "p2p_src.bin",
            },
            timeout_s=10.0,
        )
        assert tp_send.ok, tp_send
        tp_stat = await transport.call(
            executor_id,
            op="transfer.peer_status",
            session_id=session_id,
            args={"transfer_id": tp_prep.result["transfer_id"]},
            timeout_s=10.0,
        )
        assert tp_stat.ok and isinstance(tp_stat.result, dict), tp_stat
        assert (
            workdir / "p2p_dst.bin"
        ).read_bytes() == b"p2p-live-payload-12345"

        # Live agent_bridge ui.skill.files + ui.mcp.auth + YAML ui.config.* E2E
        skill_dir = workdir / ".agents" / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: demo\n---\nbody\n",
            encoding="utf-8",
        )
        (skill_dir / "helper.txt").write_text("hi", encoding="utf-8")
        sk_act = await transport.call(
            executor_id,
            op="activate_agent_skill",
            session_id=session_id,
            args={"name": "demo-skill"},
            timeout_s=10.0,
        )
        assert sk_act.ok and isinstance(sk_act.result, dict)
        assert "helper.txt" in str(sk_act.result.get("related_files", []))

        yaml_cfg = tmp_path / "exec.yaml"
        yaml_cfg.write_text(
            "mcp_session_idle_timeout_s: 1800\n", encoding="utf-8"
        )
        y_insp = await transport.call(
            executor_id,
            op="ui.config.inspect",
            session_id=session_id,
            args={"config_path": str(yaml_cfg)},
            timeout_s=10.0,
        )
        assert y_insp.ok and isinstance(y_insp.result, dict)
        assert y_insp.result["config_format"] == "yaml"
        y_save = await transport.call(
            executor_id,
            op="ui.config.save",
            session_id=session_id,
            args={
                "config_path": str(yaml_cfg),
                "revision": y_insp.result["revision"],
                "changes": {"mcp_session_idle_timeout_s": 2400},
            },
            timeout_s=10.0,
        )
        assert y_save.ok, y_save
        y_apply = await transport.call(
            executor_id,
            op="ui.config.apply",
            session_id=session_id,
            args={"config_path": str(yaml_cfg)},
            timeout_s=10.0,
        )
        assert (
            y_apply.ok
            and isinstance(y_apply.result, dict)
            and y_apply.result["applied"] is True
        )

        term_res = await transport.call(
            executor_id,
            op="session.terminate",
            session_id=session_id,
            args={},
            timeout_s=10.0,
        )
        assert term_res.ok, term_res
    finally:
        exec_proc.terminate()
        try:
            await asyncio.wait_for(exec_proc.wait(), timeout=5)
        except TimeoutError:
            exec_proc.kill()
            await exec_proc.wait()
        server.should_exit = True
        await serve_task
        await transport.aclose()
        state.close()
        store.close()
