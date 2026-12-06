"""Zero-install release contract checks require only the standard library."""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REQUIRED = (
    ".github/workflows/release.yml",
    "pyproject.toml",
    "packages/workgate-core/src/workgate_core/version.py",
    "scripts/validation/check-release-matrix.py",
)


def _check(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-S", "scripts/validation/check-release-matrix.py"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


def _isolated(tmp_path: Path) -> Path:
    for filename in REQUIRED:
        dest = tmp_path / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / filename, dest)
    return tmp_path


def test_release_matrix_is_valid() -> None:
    result = _check(ROOT)
    assert result.returncode == 0, result.stdout + result.stderr


def test_reject_mismatched_package_version(tmp_path: Path) -> None:
    root = _isolated(tmp_path)
    (root / "packages/workgate-core/src/workgate_core/version.py").write_text(
        '__version__ = "999.0.0"\n', encoding="utf-8"
    )
    result = _check(root)
    assert result.returncode != 0
    assert "version must match" in result.stderr


def test_reject_missing_arm64_release_dependency(tmp_path: Path) -> None:
    root = _isolated(tmp_path)
    path = root / ".github/workflows/release.yml"
    text = path.read_text(encoding="utf-8")
    assert "      - build-arm64-cryptography" in text
    path.write_text(
        text.replace("      - build-arm64-cryptography\n", "", 1),
        encoding="utf-8",
    )
    result = _check(root)
    assert result.returncode != 0
    assert "build-arm64-cryptography" in result.stderr
