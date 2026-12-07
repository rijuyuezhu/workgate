import copy
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.support.paired import (
    build_paired_control_harness,
    build_paired_http_app,
)

import workgate_control.ui.dashboard as dashboard_module
import workgate_control.ui.http.dashboard as ui_dashboard_module
from workgate_control.oauth.core.scopes import SCOPE_SHELL_READ
from workgate_control.oauth.protocol.token_codec import issue_access_token
from workgate_core.config.settings import clear_settings_cache, get_settings

BASE_URL = "https://workgate.example"


@pytest.fixture(autouse=True)
def _reset_settings():
    clear_settings_cache()
    yield
    clear_settings_cache()


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    *,
    auth_mode: str = "none",
) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(workspace))
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(workspace / ".state"))
    monkeypatch.setenv("WORKGATE_AUTH_MODE", auth_mode)
    monkeypatch.setenv("WORKGATE_BASE_URL", BASE_URL)
    monkeypatch.setenv("WORKGATE_AGENT_BRIDGE_ENABLED", "false")
    clear_settings_cache()


def _client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    auth_mode: str = "none",
):
    _configure(monkeypatch, tmp_path / "workspace", auth_mode=auth_mode)
    app, harness = build_paired_http_app(get_settings())
    return (
        TestClient(
            app,
            base_url=BASE_URL,
            client=("203.0.113.14", 50005),
        ),
        harness,
    )


def _token(scope: str) -> str:
    return issue_access_token(
        client_id="webui-dashboard-test",
        scope=scope,
        resource=f"{BASE_URL}/mcp",
    )


def _headers(scope: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(scope)}"}


def _snapshot(_config=None, *, health: str = "healthy") -> dict[str, Any]:
    return {
        "generated_at": 100.0,
        "health": health,
        "version": {
            "version": "3.9.1",
            "package_version": "3.9.1",
            "python": "3.14.0",
            "platform": "test-platform",
        },
        "system": {
            "timestamp": 99.0,
            "cpu_percent": 12.5,
            "cpu_count": 8,
            "memory_percent": 45.0,
            "memory_used_bytes": 450,
            "memory_total_bytes": 1_000,
            "disk_percent": 60.0,
            "disk_used_bytes": 600,
            "disk_total_bytes": 1_000,
            "load_1m": 1.5,
            "network_rx_bps": 100.0,
            "network_tx_bps": 50.0,
            "uptime_s": 3_600.0,
        },
        "alerts": [],
        "sources": {"system": "ok"},
    }


def _audit_payload() -> dict[str, Any]:
    return {
        "entries": [
            {
                "ts": 98.0,
                "tool": "read",
                "operation": "files",
                "status": "success",
                "ok": True,
                "paired": True,
                "duration_ms": 4.0,
            }
        ],
        "count": 1,
        "total_matched": 3,
        "failed_matched": 0,
    }


def _full_snapshot() -> dict[str, Any]:
    value = _snapshot()
    value.update(
        {
            "activity": _audit_payload()["entries"],
            "audit_total_24h": 3,
            "audit_failed_24h": 0,
            "sources": {"system": "ok", "audit": "ok"},
        }
    )
    return value


def _patch_dashboard_snapshot(monkeypatch, harness, snapshot_fn) -> None:
    from workgate_protocol.protocol.executor import ExecutorResult
    from workgate_protocol.protocol.ids import new_command_id

    original_call = harness.control.executor_transport.call

    async def _call(
        executor_id: str,
        op: str,
        args: dict[str, Any] | None = None,
        **kwargs: Any,
    ):
        if op == "dashboard_snapshot":
            return ExecutorResult(
                id=new_command_id(), ok=True, result=snapshot_fn()
            )
        return await original_call(executor_id, op, args, **kwargs)

    monkeypatch.setattr(harness.control.executor_transport, "call", _call)


def test_dashboard_routes_to_explicit_executor_and_normalizes_snapshot(
    monkeypatch, tmp_path
):
    client, harness = _client(monkeypatch, tmp_path)
    _patch_dashboard_snapshot(monkeypatch, harness, _snapshot)
    monkeypatch.setattr(
        dashboard_module, "query_audit", lambda **kwargs: _audit_payload()
    )

    response = client.get(
        "/api/ui/dashboard", params={"executor_id": harness.executor_id}
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["executor_id"] == harness.executor_id
    assert payload["health"] == "healthy"
    assert payload["system"]["cpu_percent"] == 12.5
    assert payload["activity"] == [
        {
            "timestamp": 98.0,
            "kind": "success",
            "title": "read",
            "detail": "files",
            "duration_ms": 4.0,
            "node": harness.executor_id,
        }
    ]


def test_dashboard_enforces_shell_read_scope(monkeypatch, tmp_path):
    client, harness = _client(monkeypatch, tmp_path, auth_mode="oauth")
    _patch_dashboard_snapshot(monkeypatch, harness, _snapshot)
    monkeypatch.setattr(
        dashboard_module, "query_audit", lambda **kwargs: _audit_payload()
    )

    denied = client.get(
        "/api/ui/dashboard",
        params={"executor_id": harness.executor_id},
        headers=_headers("shell:execute"),
    )
    allowed = client.get(
        "/api/ui/dashboard",
        params={"executor_id": harness.executor_id},
        headers=_headers(SCOPE_SHELL_READ),
    )

    assert denied.status_code == 403
    assert SCOPE_SHELL_READ in denied.text
    assert allowed.status_code == 200


def test_dashboard_handles_executor_unavailable_and_malformed_snapshot(
    monkeypatch, tmp_path
):
    client, harness = _client(monkeypatch, tmp_path)

    malformed = _snapshot()
    malformed["system"] = "bad"
    _patch_dashboard_snapshot(monkeypatch, harness, lambda: malformed)
    bad = client.get(
        "/api/ui/dashboard", params={"executor_id": harness.executor_id}
    )
    assert bad.status_code == 502
    assert "malformed dashboard system data" in bad.text

    async def offline(*args, **kwargs):
        raise ConnectionError("executor unavailable")

    monkeypatch.setattr(harness.control.executor_transport, "call", offline)
    unavailable = client.get(
        "/api/ui/dashboard", params={"executor_id": harness.executor_id}
    )
    assert unavailable.status_code == 503


def test_dashboard_optional_build_provenance():
    version = {
        "version": "5.1.0",
        "commit": "a" * 40,
        "branch": "main",
        "build_date": "2026-11-23T08:00:00Z",
    }
    assert ui_dashboard_module._normalize_version(version) == {
        **version,
        "build_date": "2026-11-23T08:00:00+00:00",
    }
    assert ui_dashboard_module._normalize_version(
        {
            "version": "5.1.0",
            "commit": "x" * 40,
            "branch": "/private/path",
            "build_date": "invalid",
            "unknown": "private",
        }
    ) == {"version": "5.1.0"}


def test_dashboard_snapshot_rejects_out_of_range_and_oversized_executor_values():
    cases: list[tuple[str, Any, str]] = [
        ("cpu_percent", -1.0, "cpu_percent"),
        ("cpu_percent", True, "cpu_percent"),
        ("cpu_percent", float("nan"), "cpu_percent"),
        ("memory_percent", 101.0, "memory_percent"),
        ("network_rx_bps", -1.0, "network_rx_bps"),
        ("cpu_count", 0, "cpu_count"),
        ("cpu_count", 1.5, "cpu_count"),
    ]
    for field, value, message in cases:
        snapshot = copy.deepcopy(_full_snapshot())
        snapshot["system"][field] = value
        with pytest.raises(RuntimeError, match=message):
            ui_dashboard_module._normalize_snapshot("exec_123", snapshot)

    invalid_counts = copy.deepcopy(_full_snapshot())
    invalid_counts["audit_total_24h"] = 1
    invalid_counts["audit_failed_24h"] = 2
    with pytest.raises(RuntimeError, match="Audit counts"):
        ui_dashboard_module._normalize_snapshot("exec_123", invalid_counts)

    invalid_source = copy.deepcopy(_full_snapshot())
    invalid_source["sources"]["audit"] = "unknown"
    with pytest.raises(RuntimeError, match="source states"):
        ui_dashboard_module._normalize_snapshot("exec_123", invalid_source)

    oversized = copy.deepcopy(_full_snapshot())
    oversized["alerts"] = [
        {"severity": "warning", "title": "x" * 1_025, "detail": "bounded"}
    ]
    with pytest.raises(RuntimeError, match="alert title"):
        ui_dashboard_module._normalize_snapshot("exec_123", oversized)


@pytest.mark.asyncio
async def test_executor_dashboard_dispatch_is_native_and_sessionless(
    monkeypatch, tmp_path
):
    _configure(monkeypatch, tmp_path / "workspace")
    harness = build_paired_control_harness(get_settings())
    result = await harness.control.executor_transport.call(
        harness.executor_id, "dashboard_snapshot", {}
    )

    assert result.ok and isinstance(result.result, dict)
    system = result.result["system"]
    assert isinstance(system, dict)
    cpu_count = system["cpu_count"]
    assert isinstance(cpu_count, int) and cpu_count >= 1


def test_fleet_resources_draining_does_not_require_session_admission(
    monkeypatch, tmp_path
):
    client, harness = _client(monkeypatch, tmp_path)
    _patch_dashboard_snapshot(monkeypatch, harness, _snapshot)
    harness.control.control_state.set_executor_draining(
        harness.executor_id, draining=True
    )
    monkeypatch.setattr(
        harness.control.session_coordinator,
        "select_executor",
        lambda *_args: pytest.fail("Unexpected session selection"),
    )
    response = client.get("/api/ui/executors/resources")
    assert response.status_code == 200
    values = response.json()["data"]["resources"]
    assert len(values) == 1
    assert values[0]["executor_id"] == harness.executor_id
    assert values[0]["cpu_percent"] == 12.5
    assert values[0]["memory_percent"] == 45.0
    assert values[0]["sampled_at"] > 0
    assert "alerts" not in response.text and "audit" not in response.text


def test_fleet_resources_scope_checked_first(monkeypatch, tmp_path):
    client, harness = _client(monkeypatch, tmp_path, auth_mode="oauth")

    async def unexpected(*_args, **_kwargs):
        pytest.fail("Unauthorized request attempted a machine call")

    monkeypatch.setattr(harness.control.executor_transport, "call", unexpected)
    denied = client.get(
        "/api/ui/executors/resources", headers=_headers("shell:execute")
    )
    assert denied.status_code == 403
    assert SCOPE_SHELL_READ in denied.text


def test_fleet_resources_isolate_failures_and_ignore_irrelevant_invalid_metrics(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from workgate_protocol.protocol.ids import new_executor_id

    client, harness = _client(monkeypatch, tmp_path)
    second, offline, revoked = (str(new_executor_id()) for _ in range(3))
    template = harness.control.control_state.snapshot_executors()[
        harness.executor_id
    ]
    for identifier in (second, offline, revoked):
        harness.control.control_state.put_executor(
            template.model_copy(
                update={"executor_id": identifier, "name": identifier}
            )
        )
    harness.control.control_state.revoke_executor(revoked, revoked_at=10.0)
    calls = []

    async def is_online(identifier):
        return identifier != offline

    async def call(identifier, op, args, *, queue_timeout_s, timeout_s):
        calls.append((identifier, op, args, queue_timeout_s, timeout_s))
        if identifier == second:
            raise TimeoutError("unavailable")
        snapshot = _snapshot()
        snapshot["system"].update(
            {
                "cpu_percent": float("nan"),
                "memory_percent": 0,
                "disk_percent": -5,
            }
        )
        return SimpleNamespace(ok=True, result=snapshot)

    monkeypatch.setattr(
        harness.control.executor_transport, "is_online", is_online
    )
    monkeypatch.setattr(harness.control.executor_transport, "call", call)
    response = client.get("/api/ui/executors/resources")
    assert response.status_code == 200
    rows = {
        row["executor_id"]: row for row in response.json()["data"]["resources"]
    }
    assert set(rows) == {harness.executor_id, second}
    assert rows[harness.executor_id]["cpu_percent"] is None
    assert rows[harness.executor_id]["memory_percent"] == 0
    assert rows[second]["cpu_percent"] is None
    assert rows[second]["memory_percent"] is None
    assert len(calls) == 2
    assert all(
        op == "dashboard_snapshot" and args == {} for _, op, args, _, _ in calls
    )
    assert all(queue <= 1 and timeout <= 5 for _, _, _, queue, timeout in calls)


def test_fleet_resources_skips_revoked(monkeypatch, tmp_path):
    client, harness = _client(monkeypatch, tmp_path)
    harness.control.control_state.revoke_executor(
        harness.executor_id, revoked_at=10.0
    )
    response = client.get("/api/ui/executors/resources")
    assert response.status_code == 200
    assert response.json()["data"] == {"resources": []}


def test_fleet_resources_obey_total_wait_budget(monkeypatch, tmp_path):
    import asyncio
    import time

    client, harness = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(ui_dashboard_module, "_FLEET_RESOURCE_BUDGET_S", 0.03)

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(2)

    monkeypatch.setattr(harness.control.executor_transport, "call", slow)
    started = time.monotonic()
    response = client.get("/api/ui/executors/resources")
    assert response.status_code == 200
    assert time.monotonic() - started < 0.5
    resources = response.json()["data"]["resources"]
    assert len(resources) == 1
    assert resources[0]["cpu_percent"] is None
    assert resources[0]["memory_percent"] is None
