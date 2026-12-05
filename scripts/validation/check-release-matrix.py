#!/usr/bin/env python3
"""Check version consistency and core release workflow contracts."""

import ast
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _section(text: str, name: str) -> str:
    match = re.search(
        rf"^  {re.escape(name)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    if match is None:
        raise SystemExit(f"missing workflow job: {name}")
    return match.group(1)


def _require(section: str, *fragments: str) -> None:
    for fragment in fragments:
        if fragment not in section:
            raise SystemExit(f"missing release contract: {fragment}")


def main() -> int:
    release = (ROOT / ".github/workflows/release.yml").read_text(
        encoding="utf-8"
    )
    with (ROOT / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    project_python = project["requires-python"].removeprefix(">=")
    version = project["version"]

    runtime = ast.parse(
        (ROOT / "packages/workgate-core/src/workgate/version.py").read_text(
            encoding="utf-8"
        )
    )
    versions = [
        assignment.value.value
        for assignment in runtime.body
        if isinstance(assignment, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "__version__"
            for target in assignment.targets
        )
        and isinstance(assignment.value, ast.Constant)
        and isinstance(assignment.value.value, str)
    ]
    if versions != [version]:
        raise SystemExit("pyproject version must match workgate.__version__")
    if f'  PYTHON_VERSION: "{project_python}"' not in release:
        raise SystemExit("release Python version must match project minimum")

    validation = _section(release, "validate-release")
    package = _section(release, "build-python-package")
    arm64 = _section(release, "build-arm64-cryptography")
    publish = _section(release, "github-release")

    _require(validation, "scripts/validation/check-release-provenance.py")
    _require(package, "uv build", "check-python-dist.py")
    _require(arm64, "runs-on: windows-11-arm", "build_arm64_crypto_wheel.ps1")
    _require(
        publish,
        "- build-python-package",
        "- build-arm64-cryptography",
        "sha256sum > SHA256SUMS.txt",
        "scripts/validation/check-release-provenance.py",
    )
    print(
        f"Release matrix OK: v{version} (Python >={project_python}, source wheel + sdist + ARM64 dependency wheel)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
