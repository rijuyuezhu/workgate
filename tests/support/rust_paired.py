"""Rust-backed paired Control test harness using `workgate-executor stdio-rpc`.

Zero dependency on the legacy Python `workgate_executor` package.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from workgate_control.control.runtime import (
    ControlRuntime,
    build_control_runtime,
)
from workgate_control.control.state import ExecutorTrustRecord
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


@dataclass
class RustPairedControlHarness:
    """ControlRuntime wired directly to a real Rust `workgate-executor stdio-rpc` process."""

    control: ControlRuntime
    executor_id: str
    default_workdir: Path
    _proc: asyncio.subprocess.Process | None = field(default=None, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def _ensure_proc(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._proc.returncode is not None:
            binary = find_rust_executor_binary()
            self._proc = await asyncio.create_subprocess_exec(
                str(binary),
                "stdio-rpc",
                "--default-workdir",
                str(self.default_workdir),
                "--workgate-version",
                __version__,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        return self._proc

    async def _rpc(self, command: ExecutorCommand) -> ExecutorResult:
        async with self._lock:
            proc = await self._ensure_proc()
            assert proc.stdin is not None and proc.stdout is not None
            payload = (command.model_dump_json() + "\n").encode("utf-8")
            proc.stdin.write(payload)
            await proc.stdin.drain()
            raw = await proc.stdout.readline()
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
        res = await self._rpc(
            ExecutorCommand(id=new_command_id(), op="rpc.hello", args={})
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
        return await self._rpc(cmd)

    async def aclose(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        self._proc = None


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
    harness = RustPairedControlHarness(control, executor_id, default_workdir)
    transport = cast(Any, control.executor_transport)
    transport.is_online = harness.is_online
    transport.inventory = harness.inventory
    transport.call = harness.call
    return harness
