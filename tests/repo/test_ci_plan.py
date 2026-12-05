"""Tests for change-aware CI job selection and gate verification (#549)."""

import importlib.util
import json
from pathlib import Path

_PATH = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "validation"
    / "ci_plan.py"
)
_SPEC = importlib.util.spec_from_file_location("workgate_ci_plan", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
ci_plan = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ci_plan)


def _needs(selected: set[str], **overrides: str) -> dict:
    needs = {
        "changes": {
            "result": "success",
            "outputs": {"jobs": json.dumps(sorted(selected))},
        }
    }
    for job in ci_plan.ALL_JOBS:
        needs[job] = {"result": "success" if job in selected else "skipped"}
    for job, result in overrides.items():
        needs[job] = {"result": result}
    return needs


def test_docs_only_changes_run_only_pre_commit() -> None:
    assert ci_plan.jobs_for_paths(
        ["docs/guide.md", "docs/img/diagram.svg", "mkdocs.yml", "README.md"]
    ) == {"pre-commit"}


def test_backend_pr_skips_unrelated_heavy_jobs() -> None:
    selected = ci_plan.jobs_for_paths(["src/workgate/executor/shell.py"])
    assert "coverage" in selected
    assert "test" in selected
    assert "windows-native" in selected
    assert "browser-e2e" not in selected
    assert "hosted-chat-frontend" not in selected
    assert "windows-arm64-dependencies" not in selected
    assert "release-matrix" not in selected


def test_ui_and_hosted_chat_prs_enable_matching_jobs() -> None:
    assert "browser-e2e" in ci_plan.jobs_for_paths(["src/workgate/ui/app.py"])
    assert "hosted-chat-frontend" in ci_plan.jobs_for_paths(
        ["ui/workspace/client/src/App.tsx"]
    )
    assert "release-matrix" in ci_plan.jobs_for_paths(
        [".github/workflows/release.yml"]
    )


def test_push_and_global_files_run_full_ci() -> None:
    assert (
        ci_plan.jobs_for_paths(
            ["src/workgate/executor/shell.py"], event_name="push"
        )
        == ci_plan.ALL_JOBS
    )
    assert ci_plan.jobs_for_paths(["pyproject.toml"]) == ci_plan.ALL_JOBS
    assert ci_plan.jobs_for_paths([]) == ci_plan.ALL_JOBS
    assert ci_plan.jobs_for_paths(None) == ci_plan.ALL_JOBS


def test_gate_verifies_exact_selected_job_outcomes() -> None:
    assert ci_plan.aggregate_state(_needs({"pre-commit"})) == "success"
    assert (
        ci_plan.aggregate_state(
            _needs({"pre-commit"}, **{"pre-commit": "failure"})
        )
        == "failure"
    )
    assert (
        ci_plan.aggregate_state(
            _needs({"pre-commit"}, **{"pre-commit": "skipped"})
        )
        == "incomplete"
    )
    assert ci_plan.aggregate_state(_needs(set(ci_plan.ALL_JOBS))) == "success"
