"""Contract tests for the zero-runtime workgate-protocol package and JSON Schema export."""

import json
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_workgate_protocol_depends_only_on_pydantic() -> None:
    with (ROOT / "packages/workgate-protocol/pyproject.toml").open("rb") as f:
        project = tomllib.load(f)["project"]
    deps = project["dependencies"]
    assert len(deps) == 1
    assert deps[0].startswith("pydantic")


def test_export_protocol_schemas_is_deterministic_and_complete(
    tmp_path: Path,
) -> None:
    out_a = tmp_path / "a.json"
    out_b = tmp_path / "b.json"
    script = ROOT / "scripts/generation/export-protocol-schemas.py"

    subprocess.run(
        [sys.executable, str(script), "--output", str(out_a)], check=True
    )
    subprocess.run(
        [sys.executable, str(script), "--output", str(out_b)], check=True
    )

    raw_a = out_a.read_text(encoding="utf-8")
    raw_b = out_b.read_text(encoding="utf-8")
    assert raw_a == raw_b

    payload = json.loads(raw_a)
    assert payload["schema_version"] == "1"
    assert payload["model_count"] == len(payload["models"])
    assert payload["model_count"] >= 20
    assert "executor.ExecutorHelloRequest" in payload["models"]
    assert "executor.ExecutorCommand" in payload["models"]
    assert "executor.ExecutorResult" in payload["models"]
