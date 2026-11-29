#!/usr/bin/env python3
"""Validate the single pure Python wheel and source distribution without dependencies."""

import sys
import tarfile
import zipfile
from pathlib import Path


def main() -> int:
    arguments = [
        arg for arg in sys.argv[1:] if arg != "--require-hosted-chat-assets"
    ]
    require_chat = "--require-hosted-chat-assets" in sys.argv[1:]
    dist = Path(arguments[0]) if arguments else Path("dist")
    chat_prefix = "workgate/hosted_chat/workspace_assets/"
    chat_files: dict[str, bytes] = {}
    wheels = list(dist.glob("*.whl"))
    sdists = list(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise SystemExit(
            "expected exactly one wheel and one source distribution"
        )
    wheel = wheels[0]
    if not wheel.name.endswith("-py3-none-any.whl"):
        raise SystemExit(f"wheel must be universal: {wheel.name}")
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        wheel_metadata = [
            name for name in names if name.endswith(".dist-info/WHEEL")
        ]
        if len(wheel_metadata) != 1:
            raise SystemExit("expected exactly one WHEEL metadata file")
        metadata = archive.read(wheel_metadata[0]).decode("utf-8")
        if (
            "Root-Is-Purelib: true" not in metadata
            or "Tag: py3-none-any" not in metadata
        ):
            raise SystemExit(
                "wheel metadata must declare a pure universal wheel"
            )
        if "workgate/ui/static/xterm_bundle.js" not in names:
            raise SystemExit(
                "universal wheel must include browser terminal assets"
            )
        chat_files = {
            name.removeprefix(chat_prefix): archive.read(name)
            for name in names
            if name.startswith(chat_prefix) and not name.endswith("/")
        }
        if require_chat:
            required = {
                "index.html",
                "manifest.webmanifest",
                "monaco/LICENSE",
                "LICENSE",
                "VENDORED.md",
            }
            if not required <= chat_files.keys() or not any(
                name.startswith("assets/") for name in chat_files
            ):
                raise SystemExit(
                    "wheel must include complete Hosted Chat assets"
                )
        if any(
            "ui_runtime/" in name or "ui-opentui/" in name for name in names
        ):
            raise SystemExit(
                "universal wheel contains obsolete native UI payload"
            )
    with tarfile.open(sdists[0], "r:gz") as archive:
        names = {name.removeprefix("/") for name in archive.getnames()}
        if not any(
            name.endswith("/ui-terminal/package-lock.json") for name in names
        ):
            raise SystemExit("sdist must include browser terminal build inputs")
        if not any(name.endswith("/ui/workspace/bun.lock") for name in names):
            raise SystemExit(
                "sdist must include pinned Hosted Chat source inputs"
            )
        if any(
            "/ui/workspace/" in name
            and (
                "/node_modules/" in name
                or "/dist/" in name
                or "/coverage/" in name
            )
            for name in names
        ):
            raise SystemExit(
                "sdist contains frontend build dependencies or intermediate output"
            )
        source_chat_files = {}
        marker = "/src/" + chat_prefix
        for member in archive.getmembers():
            if member.isfile() and marker in member.name:
                file = archive.extractfile(member)
                if file is None:
                    raise SystemExit("Could not read staged workspace asset")
                source_chat_files[member.name.split(marker, 1)[1]] = file.read()
        if chat_files != source_chat_files:
            raise SystemExit("wheel and sdist Hosted Chat assets differ")
        if any(
            "/ui-opentui/" in name or "/ui_runtime/" in name for name in names
        ):
            raise SystemExit(
                "sdist contains obsolete native UI source or payload"
            )
    print("Verified one universal Python wheel and one source distribution")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
