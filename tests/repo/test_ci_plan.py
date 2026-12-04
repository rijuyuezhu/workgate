"""Tests for change-aware CI job selection and gate verification (#549)."""

import json
import runpy
from pathlib import Path

MODULE = runpy.run_path(
    str(Path(__file__).parents[2] / "scripts/validation/ci_plan.py")
)
ALL_JOBS = MODULE["ALL_JOBS"]
DOCS_ONLY_JOBS = MODULE["DOCS_ONLY_JOBS"]
jobs_for_paths = MODULE["jobs_for_paths"]
aggregate_state = MODULE["aggregate_state"]


def test_docs_only_paths_select_fast_pre_commit_only():
    assert jobs_for_paths(["docs/guide.md", "mkdocs.yml"]) == DOCS_ONLY_JOBS
    assert jobs_for_paths(["docs/assets/diagram.svg"]) == DOCS_ONLY_JOBS


def test_code_config_or_unknown_paths_fail_open_to_all_jobs():
    for paths in (
        None,
        [],
        ["README.md"],
        ["src/workgate/version.py"],
        ["docs/guide.md", "tests/repo/test_ci_plan.py"],
        ["docs/reference/generated/configuration.json"],
        [".github/workflows/ci.yml"],
    ):
        assert jobs_for_paths(paths) == ALL_JOBS


def test_aggregate_state_enforces_exact_plan_and_fail_closed():
    full_needs = {
        "changes": {
            "result": "success",
            "outputs": {"jobs": json.dumps(sorted(ALL_JOBS))},
        },
        **{name: {"result": "success"} for name in ALL_JOBS},
    }
    assert aggregate_state(full_needs) == "success"

    docs_needs = {
        "changes": {
            "result": "success",
            "outputs": {"jobs": json.dumps(sorted(DOCS_ONLY_JOBS))},
        },
        **{
            name: {"result": "success" if name in DOCS_ONLY_JOBS else "skipped"}
            for name in ALL_JOBS
        },
    }
    assert aggregate_state(docs_needs) == "success"

    failed_needs = {**full_needs, "pyright": {"result": "failure"}}
    assert aggregate_state(failed_needs) == "failure"

    unexpected_skip = {**full_needs, "coverage": {"result": "skipped"}}
    assert aggregate_state(unexpected_skip) == "incomplete"

    bad_plan = {**full_needs, "changes": {"result": "failure", "outputs": {}}}
    assert aggregate_state(bad_plan) == "incomplete"
