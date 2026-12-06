#!/usr/bin/env python3
"""Select Workgate CI jobs from a path-based change plan (#549)."""

import json
import os
import subprocess
import sys
from pathlib import Path

ALL_JOBS = frozenset(
    {
        "pre-commit",
        "pyright",
        "test",
        "windows-native",
        "windows-arm64-dependencies",
        "topology",
        "coverage",
        "browser-e2e",
        "package-smoke",
        "release-matrix",
        "hosted-chat-frontend",
    }
)
DOCS_ONLY_JOBS = frozenset({"pre-commit"})
DOC_SUFFIXES = frozenset(
    {".md", ".png", ".svg", ".css", ".jpg", ".jpeg", ".webp", ".gif", ".ico"}
)

GLOBAL_TRIGGERS = (
    "pyproject.toml",
    "uv.lock",
    ".github/workflows/ci.yml",
    "scripts/validation/ci_plan.py",
)
HOSTED_CHAT_FRONTEND_PREFIXES = (
    "ui/workspace/",
    "src/workgate/hosted_chat/",
    "packages/workgate-hosted-chat/",
    "tests/hosted_chat/",
    "tests/e2e/browser/test_hosted_chat_workspace_e2e.py",
    "scripts/install-bun-dependencies.sh",
    "scripts/release/stage-hosted-chat-assets.py",
)
BROWSER_E2E_PREFIXES = (
    "src/workgate/ui/",
    "packages/workgate-control/src/workgate_control/ui/",
    "packages/workgate-executor/src/workgate_executor/browser/",
    "src/workgate/browser/",
    "ui-terminal/",
    "tests/e2e/browser/",
    "tests/webui/",
    "scripts/testing/run-browser-e2e.py",
)
RELEASE_INFRA_PREFIXES = (
    ".github/workflows/",
    "scripts/release/",
    "scripts/validation/check-release-matrix.py",
    "scripts/validation/check-release-provenance.py",
    "scripts/validation/check-python-dist.py",
    "tests/repo/test_release_",
    "tests/repo/test_arm64_crypto_wheel.py",
)


def _is_doc_path(path: str) -> bool:
    if path == "mkdocs.yml":
        return True
    suffix = Path(path).suffix.lower()
    if path.startswith("docs/") and suffix in DOC_SUFFIXES:
        return True
    return "/" not in path and suffix == ".md"


def _matches_any(paths: list[str], prefixes: tuple[str, ...]) -> bool:
    return any(
        path == prefix or path.startswith(prefix)
        for path in paths
        for prefix in prefixes
    )


def jobs_for_paths(
    paths: list[str] | None, *, event_name: str = "pull_request"
) -> frozenset[str]:
    """Select CI jobs for changed paths; push/manual runs always execute full CI."""
    if not paths or event_name != "pull_request":
        return ALL_JOBS
    if all(_is_doc_path(path) for path in paths):
        return DOCS_ONLY_JOBS
    if _matches_any(paths, GLOBAL_TRIGGERS):
        return ALL_JOBS

    jobs = {
        "pre-commit",
        "pyright",
        "test",
        "windows-native",
        "topology",
        "coverage",
        "package-smoke",
    }
    if _matches_any(paths, HOSTED_CHAT_FRONTEND_PREFIXES):
        jobs.add("hosted-chat-frontend")
    if _matches_any(paths, BROWSER_E2E_PREFIXES):
        jobs.add("browser-e2e")
    if _matches_any(paths, RELEASE_INFRA_PREFIXES):
        jobs.add("windows-arm64-dependencies")
        jobs.add("release-matrix")
    return frozenset(jobs)


def changed_paths(event_name: str, event: dict, head: str) -> list[str] | None:
    if event_name == "pull_request":
        base = event["pull_request"]["base"]["sha"]
    elif event_name == "push":
        base = event["before"]
    else:
        return None
    if not base or not head or set(base) == {"0"}:
        return None
    try:
        result = subprocess.run(
            [
                "git",
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                base,
                head,
                "--",
            ],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        print(
            f"Unable to determine changed paths; using full CI: {exc}",
            file=sys.stderr,
        )
        return None
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


def aggregate_state(needs: dict) -> str:
    plan = needs.get("changes", {})
    if plan.get("result") != "success":
        return "incomplete"
    try:
        selected = json.loads(plan["outputs"]["jobs"])
        if (
            not isinstance(selected, list)
            or not selected
            or not all(isinstance(j, str) for j in selected)
        ):
            return "incomplete"
        expected = set(selected)
        if len(expected) != len(selected) or not expected <= ALL_JOBS:
            return "incomplete"
    except KeyError, TypeError, ValueError:
        return "incomplete"
    results = {
        name: info.get("result")
        for name, info in needs.items()
        if name != "changes"
    }
    if "failure" in results.values():
        return "failure"
    if set(results) != ALL_JOBS:
        return "incomplete"
    for name, result in results.items():
        if result != ("success" if name in expected else "skipped"):
            return "incomplete"
    return "success"


def main() -> None:
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "plan":
        event_name = os.environ.get("GITHUB_EVENT_NAME", "")
        try:
            event = json.loads(
                Path(os.environ["GITHUB_EVENT_PATH"]).read_text(
                    encoding="utf-8"
                )
            )
            paths = changed_paths(event_name, event, os.environ["GITHUB_SHA"])
        except (KeyError, OSError, ValueError) as exc:
            print(
                f"Unable to read change event; using full CI: {exc}",
                file=sys.stderr,
            )
            paths = None
        selected = sorted(jobs_for_paths(paths, event_name=event_name))
        print("Selected CI jobs:", ", ".join(selected))
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(
                f"jobs={json.dumps(selected, separators=(',', ':'))}\n"
            )
    elif action == "verify":
        needs = json.loads(os.environ["NEEDS_JSON"])
        state = aggregate_state(needs)
        print(f"Aggregate CI state: {state}")
        for name, info in needs.items():
            print(f"  {name}: {info.get('result')}")
        if state != "success":
            raise SystemExit(f"CI gate failed: aggregate state is {state}")
    else:
        raise SystemExit("Expected plan or verify")


if __name__ == "__main__":
    main()
