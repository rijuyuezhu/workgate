#!/usr/bin/env python3
"""Select Workgate CI jobs from a conservative, path-based change plan (#549)."""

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


def jobs_for_paths(paths: list[str] | None) -> frozenset[str]:
    """Fail open to ALL_JOBS unless every changed path is a pure docs asset."""
    if not paths:
        return ALL_JOBS
    for path in paths:
        if path == "mkdocs.yml" or (
            path.startswith("docs/")
            and Path(path).suffix.lower() in DOC_SUFFIXES
        ):
            continue
        return ALL_JOBS
    return DOCS_ONLY_JOBS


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
        try:
            event = json.loads(
                Path(os.environ["GITHUB_EVENT_PATH"]).read_text(
                    encoding="utf-8"
                )
            )
            paths = changed_paths(
                os.environ["GITHUB_EVENT_NAME"],
                event,
                os.environ["GITHUB_SHA"],
            )
        except (KeyError, OSError, ValueError) as exc:
            print(
                f"Unable to read change event; using full CI: {exc}",
                file=sys.stderr,
            )
            paths = None
        selected = sorted(jobs_for_paths(paths))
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
