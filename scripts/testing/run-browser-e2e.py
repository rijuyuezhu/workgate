import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BROWSER_TESTS_DIR = REPO_ROOT / "tests" / "e2e" / "browser"
CORE_BROWSER_TESTS = (
    "tests/e2e/browser/test_human_ui_e2e.py",
    "tests/e2e/browser/test_image_preview.py",
    "tests/e2e/browser/test_executor_topology_e2e.py",
)


def discover_browser_tests() -> list[str]:
    react_tests = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in BROWSER_TESTS_DIR.glob("test_react_*_e2e.py")
    )
    return [*CORE_BROWSER_TESTS, *react_tests]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the real Chromium Human UI end-to-end suite."
    )
    parser.add_argument(
        "--artifacts",
        type=Path,
        default=Path("browser-artifacts"),
        help="Directory for traces, screenshots, video, browser logs, and process logs.",
    )
    parser.add_argument(
        "--workers",
        default="auto",
        help="pytest-xdist worker count (default: auto; use 0 to disable parallelism).",
    )
    args = parser.parse_args()
    artifacts = args.artifacts.resolve()
    artifacts.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["WORKGATE_BROWSER_E2E"] = "1"
    env["WORKGATE_BROWSER_ARTIFACTS"] = str(artifacts)
    if "PLAYWRIGHT_BROWSERS_PATH" not in env:
        cache_home = Path(
            env.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))
        ).expanduser()
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(cache_home / "ms-playwright")

    command = [sys.executable, "-m", "pytest", "-q", "-m", "browser"]
    if str(args.workers) != "0":
        command.extend(["-n", str(args.workers)])
    command.extend(discover_browser_tests())
    return subprocess.run(command, env=env, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
