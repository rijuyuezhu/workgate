#!/usr/bin/env python3
"""Stage the already-built pinned React workspace into the Python package."""

import shutil
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    workspace = root / "ui/workspace"
    source = workspace / "client/dist"
    target = (
        root
        / "packages/workgate-hosted-chat/src/workgate_chat/hosted_chat/workspace_assets"
    )
    required = (
        "index.html",
        "assets",
        "monaco/LICENSE",
        "manifest.webmanifest",
    )
    if any(not (source / name).exists() for name in required):
        raise SystemExit(
            "Build the pinned React workspace before staging assets"
        )
    if (
        not (source / "index.html").is_file()
        or not (source / "index.html").stat().st_size
    ):
        raise SystemExit("Missing compiled workspace entry point")
    if (
        any(path.is_symlink() for path in source.rglob("*"))
        or target.is_symlink()
    ):
        raise SystemExit("Workspace assets must not contain symbolic links")
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    for name in ("LICENSE", "VENDORED.md", "WORKGATE_PORT.md"):
        shutil.copyfile(workspace / name, target / name)
    print(
        f"Staged {sum(path.is_file() for path in target.rglob('*'))} workspace files"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
