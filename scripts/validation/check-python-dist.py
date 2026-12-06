#!/usr/bin/env python3
"""Validate pure Python workspace wheels and source distributions without dependencies."""

import sys
import tarfile
import zipfile
from pathlib import Path

EXPECTED_DISTRIBUTIONS = (
    "workgate",
    "workgate_control",
    "workgate_core",
    "workgate_executor",
    "workgate_hosted_chat",
    "workgate_protocol",
)


def _by_prefix(paths: list[Path]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for path in paths:
        prefix = path.name.split("-", 1)[0]
        if prefix in found:
            raise SystemExit(f"duplicate distribution artifact for {prefix}")
        found[prefix] = path
    return found


def main() -> int:
    arguments = [
        arg for arg in sys.argv[1:] if arg != "--require-hosted-chat-assets"
    ]
    require_chat = "--require-hosted-chat-assets" in sys.argv[1:]
    dist = Path(arguments[0]) if arguments else Path("dist")
    chat_prefix = "workgate_chat/hosted_chat/workspace_assets/"
    chat_files: dict[str, bytes] = {}
    wheels = sorted(dist.glob("*.whl"))
    sdists = sorted(dist.glob("*.tar.gz"))

    wheel_map = _by_prefix(wheels)
    sdist_map = _by_prefix(sdists)
    expected = set(EXPECTED_DISTRIBUTIONS)
    if set(wheel_map) != expected or set(sdist_map) != expected:
        raise SystemExit(
            f"expected workspace wheels/sdists {sorted(expected)}, "
            f"got wheels={sorted(wheel_map)} sdists={sorted(sdist_map)}"
        )

    for name, wheel in wheel_map.items():
        if not wheel.name.endswith("-py3-none-any.whl"):
            raise SystemExit(f"wheel must be universal: {wheel.name}")
        with zipfile.ZipFile(wheel) as archive:
            names = set(archive.namelist())
            wheel_metadata = [
                item for item in names if item.endswith(".dist-info/WHEEL")
            ]
            if len(wheel_metadata) != 1:
                raise SystemExit(
                    f"expected exactly one WHEEL metadata file in {wheel.name}"
                )
            metadata = archive.read(wheel_metadata[0]).decode("utf-8")
            if (
                "Root-Is-Purelib: true" not in metadata
                or "Tag: py3-none-any" not in metadata
            ):
                raise SystemExit(
                    f"wheel metadata must declare a pure universal wheel: {wheel.name}"
                )
            if (
                name == "workgate_control"
                and "workgate_control/ui/static/xterm_bundle.js" not in names
            ):
                raise SystemExit(
                    "workgate-control wheel must include browser terminal assets"
                )
            if name == "workgate_hosted_chat":
                chat_files = {
                    item.removeprefix(chat_prefix): archive.read(item)
                    for item in names
                    if item.startswith(chat_prefix) and not item.endswith("/")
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
                        item.startswith("assets/") for item in chat_files
                    ):
                        raise SystemExit(
                            "workgate-hosted-chat wheel must include complete Hosted Chat assets"
                        )
            if any(
                "ui_runtime/" in item or "ui-opentui/" in item for item in names
            ):
                raise SystemExit(
                    f"universal wheel contains obsolete native UI payload: {wheel.name}"
                )

    with tarfile.open(sdist_map["workgate"], "r:gz") as archive:
        names = {item.removeprefix("/") for item in archive.getnames()}
        if not any(
            item.endswith("/ui-terminal/package-lock.json") for item in names
        ):
            raise SystemExit("sdist must include browser terminal build inputs")
        if not any(item.endswith("/ui/workspace/bun.lock") for item in names):
            raise SystemExit(
                "sdist must include pinned Hosted Chat source inputs"
            )
        if any(
            "/ui/workspace/" in item
            and (
                "/node_modules/" in item
                or "/dist/" in item
                or "/coverage/" in item
            )
            for item in names
        ):
            raise SystemExit(
                "sdist contains frontend build dependencies or intermediate output"
            )
        if any(
            "/ui-opentui/" in item or "/ui_runtime/" in item for item in names
        ):
            raise SystemExit(
                "sdist contains obsolete native UI source or payload"
            )

    with tarfile.open(sdist_map["workgate_hosted_chat"], "r:gz") as archive:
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

    print(
        f"Verified {len(wheel_map)} universal workspace wheels and "
        f"{len(sdist_map)} source distributions"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
