"""Paired Control test harness backed by the native Rust `workgate-executor` binary."""

from pathlib import Path

from tests.support.rust_paired import (
    RustPairedControlHarness,
    build_rust_paired_control_harness,
)
from workgate_core.config.settings import Settings

PairedControlHarness = RustPairedControlHarness


def build_paired_control_harness(
    settings: Settings,
    *,
    executor_state_dir: Path | None = None,
) -> RustPairedControlHarness:
    """Build one control wired to a real Rust `workgate-executor stdio-rpc` process."""
    _ = executor_state_dir
    return build_rust_paired_control_harness(settings)


def build_paired_mcp(settings: Settings):
    """Build the public MCP adapter over one test-only paired Rust executor."""
    from workgate_control.control.mcp.app import build_mcp

    harness = build_paired_control_harness(settings)
    return build_mcp(runtime=harness.control), harness


def build_paired_http_app(settings: Settings):
    """Build the public REST adapter over one test-only paired Rust executor."""
    from workgate_control.control.http.app import build_http_app

    harness = build_paired_control_harness(settings)
    return build_http_app(runtime=harness.control), harness
