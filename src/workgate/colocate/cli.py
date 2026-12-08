"""Launch ordinary Control and Executor CLI processes on one machine."""

import argparse
import os
from typing import Any

from workgate_core.supervisor import ChildCommand, child_command, run_parent


def register_colocate_cli(subparsers: Any) -> argparse.ArgumentParser:
    """Register the same-host launcher and native user-service operations."""
    from .service import install_colocate_service, manage_colocate_service

    parser = subparsers.add_parser(
        "colocate",
        help="Run the regular control and executor processes together",
    )
    parser.add_argument("--control-config", metavar="PATH")
    parser.add_argument("--executor-config", metavar="PATH")
    parser.add_argument(
        "--executor-bin",
        metavar="PATH",
        default=os.environ.get("WORKGATE_EXECUTOR_BIN"),
        help="Optional native Rust workgate-executor binary to launch instead of Python executor",
    )
    parser.set_defaults(handler=run_colocate)
    actions = parser.add_subparsers(dest="colocate_command")
    from .first_run import setup_colocate

    setup = actions.add_parser(
        "setup",
        help="Initialize, locally pair and install Colocate user service",
    )
    setup.add_argument(
        "--control-config", metavar="PATH", default=argparse.SUPPRESS
    )
    setup.add_argument(
        "--executor-config", metavar="PATH", default=argparse.SUPPRESS
    )
    setup.add_argument("--name", default=None)
    setup.set_defaults(handler=setup_colocate)

    install = actions.add_parser(
        "install-service", help="Install and start a native user service"
    )
    install.add_argument(
        "--control-config", metavar="PATH", default=argparse.SUPPRESS
    )
    install.add_argument(
        "--executor-config", metavar="PATH", default=argparse.SUPPRESS
    )
    install.set_defaults(handler=install_colocate_service)
    for action in ("start", "stop", "restart", "status", "uninstall"):
        operation = actions.add_parser(f"{action}-service")
        operation.set_defaults(
            handler=lambda _args, name=action: manage_colocate_service(name)
        )
    return parser


def _child_command(*args: str) -> list[str]:
    return child_command(*args)


def run_colocate(args: argparse.Namespace) -> None:
    """One Parent owns two ordinary role Children, with no nested supervisor."""
    control = ["control"]
    if args.control_config:
        control.extend(("--config", args.control_config))

    import os
    import shutil
    from pathlib import Path

    executor_bin = getattr(args, "executor_bin", None) or os.environ.get(
        "WORKGATE_EXECUTOR_BIN"
    )
    if not executor_bin:
        found = shutil.which("workgate-executor")
        if found:
            executor_bin = found
        else:
            exe_name = (
                "workgate-executor.exe"
                if os.name == "nt"
                else "workgate-executor"
            )
            repo_root = Path(__file__).resolve().parents[3]
            for profile in ("debug", "release"):
                candidate = (
                    repo_root
                    / "crates"
                    / "workgate-executor"
                    / "target"
                    / profile
                    / exe_name
                )
                if candidate.is_file():
                    executor_bin = str(candidate)
                    break
    if not executor_bin:
        raise FileNotFoundError(
            "Native workgate-executor binary not found; set --executor-bin or WORKGATE_EXECUTOR_BIN"
        )
    executor_parts: list[str] = [str(executor_bin), "run"]
    if args.executor_config:
        executor_parts.extend(("--config", args.executor_config))
    executor_cmd: tuple[str, ...] = tuple(executor_parts)

    run_parent(
        [
            ChildCommand("control", tuple(_child_command(*control))),
            ChildCommand("executor", executor_cmd),
        ]
    )
