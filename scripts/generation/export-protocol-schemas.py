#!/usr/bin/env python3
"""Export deterministic JSON Schema for Workgate's Control <-> Executor wire protocol."""

import argparse
import inspect
import json
from pathlib import Path

from pydantic import BaseModel

from workgate_protocol.protocol import (
    credentials,
    desktop,
    endpoint_migration,
    executor,
    pairing,
    terminal,
    transfer,
)

PROTOCOL_MODULES = (
    credentials,
    desktop,
    endpoint_migration,
    executor,
    pairing,
    terminal,
    transfer,
)


def collect_protocol_schemas() -> dict[str, object]:
    """Return sorted JSON Schema definitions for every Pydantic model in workgate_protocol.protocol."""
    models: dict[str, dict[str, object]] = {}
    for module in PROTOCOL_MODULES:
        module_name = module.__name__.rsplit(".", 1)[-1]
        for attr_name, obj in sorted(
            inspect.getmembers(module, inspect.isclass)
        ):
            if (
                obj.__module__ == module.__name__
                and issubclass(obj, BaseModel)
                and obj is not BaseModel
            ):
                models[f"{module_name}.{attr_name}"] = obj.model_json_schema()
    return {
        "schema_version": "1",
        "model_count": len(models),
        "models": models,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export Control <-> Executor wire protocol JSON Schemas."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output path; prints JSON to stdout if omitted.",
    )
    args = parser.parse_args()
    payload = (
        json.dumps(collect_protocol_schemas(), indent=2, sort_keys=True) + "\n"
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
    else:
        print(payload, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
