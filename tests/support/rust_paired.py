"""Rust-backed paired Control test harness using `workgate-executor stdio-rpc`.

Zero dependency on the legacy Python `workgate_executor` package.
"""

import asyncio
import atexit
import contextlib
import json
import os
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from workgate_control.control.runtime import (
    ControlRuntime,
    build_control_runtime,
)
from workgate_control.control.state import ExecutorTrustRecord
from workgate_core.config.executor import (
    ExecutorConfig,
    resolve_executor_config,
)
from workgate_core.config.settings import Settings
from workgate_core.version import __version__
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.executor import (
    ExecutorCommand,
    ExecutorHelloRequest,
    ExecutorResult,
    SessionInventorySummary,
)
from workgate_protocol.protocol.ids import new_command_id, new_executor_id

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CRATE_DIR = _REPO_ROOT / "crates" / "workgate-executor"


def find_rust_executor_binary() -> Path:
    exe_name = (
        "workgate-executor.exe" if os.name == "nt" else "workgate-executor"
    )
    for profile in ("debug", "release"):
        candidate = _CRATE_DIR / "target" / profile / exe_name
        if candidate.is_file():
            return candidate
    subprocess.run(
        ["cargo", "build", "--manifest-path", str(_CRATE_DIR / "Cargo.toml")],
        check=True,
    )
    candidate = _CRATE_DIR / "target" / "debug" / exe_name
    if not candidate.is_file():
        raise RuntimeError(f"Rust executor binary missing at {candidate}")
    return candidate


class _RustSessionsProxy:
    def __init__(self, harness: RustPairedControlHarness) -> None:
        self._harness = harness

    def lookup(self, session_id: str) -> Any:
        res = self._harness._rpc_sync(
            ExecutorCommand(
                id=new_command_id(),
                op="session.lookup",
                session_id=session_id,
                args={},
            )
        )
        if not res.ok or res.result is None:
            return None
        return SessionInventorySummary.model_validate(res.result)

    def inventory(self) -> list[Any]:
        res = self._harness._rpc_sync(
            ExecutorCommand(id=new_command_id(), op="rpc.hello", args={})
        )
        if not res.ok or not isinstance(res.result, dict):
            return []
        rows = res.result.get("sessions")
        return (
            [SessionInventorySummary.model_validate(r) for r in rows]
            if isinstance(rows, list)
            else []
        )


class _RustExecutorFacade:
    def __init__(
        self,
        harness: RustPairedControlHarness,
        config: ExecutorConfig,
    ) -> None:
        self._harness = harness
        self._config = config
        self.sessions = _RustSessionsProxy(harness)

    @property
    def config(self) -> ExecutorConfig:
        return self._config

    @config.setter
    def config(self, value: ExecutorConfig) -> None:
        changed = (
            self._harness.agent_config_dir != value.agent_config_dir
            or self._harness.agent_auth_dir != value.agent_auth_dir
        )
        self._config = value
        self._harness.agent_config_dir = value.agent_config_dir
        self._harness.agent_auth_dir = value.agent_auth_dir
        if changed and self._harness._proc is not None:
            self._harness.close()

    async def aclose(self) -> None:
        await self._harness.aclose()


@dataclass
class RustPairedControlHarness:
    """ControlRuntime wired to a real Rust `workgate-executor stdio-rpc` process."""

    control: ControlRuntime
    executor_id: str
    default_workdir: Path
    shell: str | None = None
    state_dir: Path | None = None
    agent_config_dir: Path | None = None
    agent_auth_dir: Path | None = None
    _executor_config: ExecutorConfig | None = field(default=None, repr=False)
    _executor_facade: _RustExecutorFacade | None = field(
        default=None, repr=False
    )
    _proc: subprocess.Popen[bytes] | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def executor(self) -> _RustExecutorFacade:
        if self._executor_facade is None:
            cfg = self._executor_config or resolve_executor_config(
                Settings(default_workdir=self.default_workdir)
            )
            self._executor_facade = _RustExecutorFacade(self, cfg)
        return self._executor_facade

    def _ensure_proc_sync(self) -> subprocess.Popen[bytes]:
        if self._proc is None or self._proc.poll() is not None:
            binary = find_rust_executor_binary()
            env = dict(os.environ)
            if self.shell:
                env["WORKGATE_SHELL_EXECUTABLE"] = self.shell
            if self.state_dir is not None:
                env["WORKGATE_STATE_DIR"] = str(self.state_dir)
            if self.agent_config_dir is not None:
                env["WORKGATE_AGENT_CONFIG_DIR"] = str(self.agent_config_dir)
            if self.agent_auth_dir is not None:
                env["WORKGATE_AGENT_AUTH_DIR"] = str(self.agent_auth_dir)
            self._proc = subprocess.Popen(
                [
                    str(binary),
                    "stdio-rpc",
                    "--default-workdir",
                    str(self.default_workdir),
                    "--workgate-version",
                    __version__,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            atexit.register(self.close)
        return self._proc

    def _rpc_sync(self, command: ExecutorCommand) -> ExecutorResult:
        with self._lock:
            proc = self._ensure_proc_sync()
            assert proc.stdin is not None and proc.stdout is not None
            payload = (command.model_dump_json() + "\n").encode("utf-8")
            proc.stdin.write(payload)
            proc.stdin.flush()
            raw = proc.stdout.readline()
            if not raw:
                raise RuntimeError(
                    "Rust stdio-rpc executor closed unexpectedly"
                )
            return ExecutorResult.model_validate(
                json.loads(raw.decode("utf-8"))
            )

    async def is_online(self, executor_id: str) -> bool:
        return executor_id == self.executor_id

    async def inventory(self, executor_id: str) -> ExecutorHelloRequest | None:
        if executor_id != self.executor_id:
            return None
        res = await asyncio.to_thread(
            self._rpc_sync,
            ExecutorCommand(id=new_command_id(), op="rpc.hello", args={}),
        )
        if not res.ok or not isinstance(res.result, dict):
            return None
        return ExecutorHelloRequest.model_validate(res.result)

    async def call(
        self,
        executor_id: str,
        op: str,
        args: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout_s: float | None = None,
        queue_timeout_s: float | None = None,
    ) -> ExecutorResult:
        _ = timeout_s, queue_timeout_s
        if executor_id != self.executor_id:
            raise RuntimeError(f"executor {executor_id!r} is offline")
        cmd = ExecutorCommand(
            id=new_command_id(),
            op=op,
            session_id=session_id,
            args=args or {},
        )
        return await asyncio.to_thread(self._rpc_sync, cmd)

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    async def aclose(self) -> None:
        await asyncio.to_thread(self.close)


def build_rust_paired_control_harness(
    settings: Settings,
) -> RustPairedControlHarness:
    control = build_control_runtime(settings)
    executor_id = str(new_executor_id())
    credential = new_executor_credential()
    control.control_state.start()
    control.control_state.put_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="rust-test-executor",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1.0,
        )
    )
    default_workdir = Path(settings.default_workdir or Path.cwd())
    exec_state = (
        settings.state_dir.parent / f"{settings.state_dir.name}-executor"
    )
    exec_cfg = resolve_executor_config(
        settings.model_copy(update={"state_dir": exec_state})
    )
    harness = RustPairedControlHarness(
        control,
        executor_id,
        default_workdir,
        shell=getattr(settings, "shell_executable", None),
        state_dir=exec_state,
        agent_config_dir=exec_cfg.agent_config_dir,
        _executor_config=exec_cfg,
    )
    transport = cast(Any, control.executor_transport)
    transport.is_online = harness.is_online
    transport.inventory = harness.inventory
    transport.call = harness.call
    return harness
