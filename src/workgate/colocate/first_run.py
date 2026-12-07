"""Pair the local Executor against temporary Control before installing Colocate."""

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from workgate_core.app_paths import app_paths
from workgate_core.config.control import CONTROL_SETTING_NAMES
from workgate_core.config.settings import load_settings
from workgate_core.platform.process import noninteractive_creationflags

_READY_TIMEOUT_S = 45


def _local_host(host: str) -> str:
    if host in {"127.0.0.1", "localhost"}:
        return "127.0.0.1"
    if host == "::1":
        return "[::1]"
    raise RuntimeError(
        "Colocate setup requires a loopback-only Control bind; "
        "configure remote access after pairing"
    )


def _require_free_control_port(host: str, port: int) -> None:
    # Check the intended bind, not the platform-specific error from connecting
    # to a port where no server exists (Windows can report TimeoutError).
    family = socket.AF_INET6 if host == "[::1]" else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            if sys.platform == "win32":
                probe.setsockopt(
                    socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1
                )
            probe.bind((host.strip("[]"), port))
    except OSError as exc:
        raise RuntimeError(
            "Control port is occupied or unavailable; stop the existing service first"
        ) from exc


def _wait_ready(url: str, process: subprocess.Popen[bytes]) -> None:
    # Never proxy a health check for a local service.
    opener = build_opener(ProxyHandler({}))
    until = time.monotonic() + _READY_TIMEOUT_S
    while time.monotonic() < until:
        if process.poll() is not None:
            raise RuntimeError("temporary Control exited before readiness")
        try:
            with opener.open(f"{url}/readyz", timeout=0.5) as response:
                if (
                    response.status == 200
                    and response.read(1024) == b'{"ok":true}'
                ):
                    return
        except OSError:
            pass
        time.sleep(0.2)
    raise TimeoutError("temporary Control did not become ready in 45 seconds")


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        process.wait(timeout=2)
        return
    try:
        process.wait(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _run_cli(*arguments: str, quiet: bool = False) -> str:
    """Cross process boundaries through the public CLI, not Control internals."""
    try:
        result = subprocess.run(
            [sys.executable, "-m", "workgate.main", *arguments],
            check=True,
            text=True,
            capture_output=quiet,
        )
    except subprocess.CalledProcessError as exc:
        if quiet and exc.stderr:
            raise RuntimeError(exc.stderr.strip()) from exc
        raise
    return result.stdout if quiet else ""


def _initialize_control(path: Path) -> None:
    _run_cli("control", "init-config", "--config", str(path), quiet=True)
    print(
        f"Control configuration ready: {path} (approval PIN stored in private YAML)",
        flush=True,
    )


def _control_service_installed() -> bool:
    status = _run_cli("control", "status-service", quiet=True).strip()
    if status == "Control service: not-installed":
        return False
    if not status.startswith("Control service: "):
        raise RuntimeError(f"unexpected Control service status: {status!r}")
    return True


def _connect(args: argparse.Namespace, url: str) -> None:
    arguments = ["executor", "connect", url]
    if args.executor_config:
        arguments.extend(["--config", args.executor_config])
    if args.name:
        arguments.extend(["--name", args.name])
    _run_cli(*arguments)


def _reject_existing_services(args: argparse.Namespace) -> None:
    """Do not install another role alongside existing native services."""
    from workgate_core.platform.windows_task import WindowsUserTask

    from . import service as colocate_service

    if sys.platform == "win32":
        installed = colocate_service._windows_task().status() is not None
    elif sys.platform == "linux":
        colocate = colocate_service.systemd_user_unit_path(
            colocate_service._systemctl(
                "show", "--property=UnitPath", "--value"
            ).stdout,
            colocate_service._SERVICE_NAME,
        )
        installed = colocate.exists() or colocate.is_symlink()
    else:
        raise RuntimeError("Colocate setup requires Linux or Windows services")
    if installed or _control_service_installed():
        raise RuntimeError(
            "Control or Colocate native service already installed; "
            "uninstall it explicitly before setup"
        )
    _ = args
    if sys.platform == "win32":
        exec_installed = (
            WindowsUserTask("Workgate Executor", "Managed by Workgate").status()
            is not None
        )
    else:
        exec_unit = colocate_service.systemd_user_unit_path(
            colocate_service._systemctl(
                "show", "--property=UnitPath", "--value"
            ).stdout,
            "workgate-executor.service",
        )
        exec_installed = exec_unit.exists() or exec_unit.is_symlink()
    if exec_installed:
        raise RuntimeError(
            "separate Executor service already installed; "
            "uninstall it explicitly before setup"
        )


def setup_colocate(args: argparse.Namespace) -> None:
    """Owner approval happens before any persistent native service installation."""
    if getattr(sys, "frozen", False):
        raise RuntimeError(
            "Colocate first-run setup requires a Python source installation"
        )
    if any(key.startswith("WORKGATE_") for key in os.environ):
        raise RuntimeError(
            "Colocate setup needs durable YAML, not WORKGATE_* overrides"
        )
    _reject_existing_services(args)
    control_file = (
        Path(args.control_config or app_paths().config_file)
        .expanduser()
        .absolute()
    )
    _initialize_control(control_file)
    settings = load_settings(control_file, setting_names=CONTROL_SETTING_NAMES)
    if not settings.ui_enabled:
        raise RuntimeError(
            "Colocate setup requires Control WebUI for owner approval"
        )
    host = _local_host(settings.host)
    url = f"http://{host}:{settings.port}"

    # Refuse to attach to or interrupt any pre-existing listener.
    _require_free_control_port(host, settings.port)

    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "workgate.colocate.temporary_control",
            str(control_file),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        creationflags=noninteractive_creationflags(),
    )
    try:
        _wait_ready(url, process)
        print(
            f"Temporary Control: {url}{settings.ui_path}",
            flush=True,
        )
        print(
            "Approve the Executor pairing in the WebUI with your private admin PIN.",
            flush=True,
        )
        _connect(args, url)
    finally:
        _stop(process)

    from .service import install_colocate_service

    install_colocate_service(args)
