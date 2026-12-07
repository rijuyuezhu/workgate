"""Run native Windows contracts and deployment topology verification."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run(*args: str) -> None:
    print(f"\n=== {' '.join(args)} ===", flush=True)
    subprocess.run((sys.executable, *args), cwd=ROOT, check=True)


def main() -> None:
    if sys.platform != "win32":
        raise RuntimeError("Native Windows Python required")
    modules = sorted(
        p
        for folder in ("contracts", "executor")
        for p in (ROOT / "tests" / folder).glob("test_windows_*.py")
    )
    if modules:
        run("-m", "pytest", "-n", "auto", "-q", *(str(p) for p in modules))
    run("-m", "pytest", "-q", "tests/e2e/test_deployment_topology.py")


if __name__ == "__main__":
    main()
