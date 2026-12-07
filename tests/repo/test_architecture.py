import ast
import re
import subprocess
import sys
import textwrap
from collections import defaultdict
from pathlib import Path

from workgate_core.config.roles import EXECUTOR_ONLY_SETTING_NAMES

_PROJECT_ROOT = Path(__file__).parents[2]
_PACKAGE_ROOTS: tuple[Path, ...] = tuple(
    root
    for root in (
        _PROJECT_ROOT / "src" / "workgate",
        *sorted((_PROJECT_ROOT / "packages").glob("*/src/workgate*")),
    )
    if root.is_dir()
)
_PACKAGE_NAME = "workgate"
_EXPLICIT_TOP_LEVEL_PACKAGES = (
    "workgate_protocol",
    "workgate_core",
    "workgate_control",
    "workgate_chat",
)

# Keep dependency cycles explicit. The current architecture has none.
_ALLOWED_DEPENDENCY_CYCLES: frozenset[frozenset[str]] = frozenset()


def _relative_package_path(path: Path) -> Path:
    for root in _PACKAGE_ROOTS:
        if path.is_relative_to(root):
            return path.relative_to(root)
    raise ValueError(f"{path} is outside configured workgate package roots")


def _module_name(path: Path) -> str:
    relative = _relative_package_path(path).with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join((_PACKAGE_NAME, *parts))


def _all_package_py_files() -> list[Path]:
    files: list[Path] = []
    for root in _PACKAGE_ROOTS:
        files.extend(root.rglob("*.py"))
    return sorted(files)


def _resolve_import_from(
    importer: str,
    importer_path: Path,
    node: ast.ImportFrom,
) -> str | None:
    if node.level == 0:
        return node.module

    importer_parts = importer.split(".")
    package_parts = (
        importer_parts
        if importer_path.name == "__init__.py"
        else importer_parts[:-1]
    )
    parent_count = node.level - 1
    if parent_count > len(package_parts):
        return None

    resolved = package_parts[: len(package_parts) - parent_count]
    if node.module:
        resolved.extend(node.module.split("."))
    return ".".join(resolved)


def _source_modules() -> dict[str, Path]:
    return {_module_name(path): path for path in _all_package_py_files()}


def _local_imports() -> set[tuple[str, str]]:
    imports: set[tuple[str, str]] = set()
    for importer, path in _source_modules().items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                target = _resolve_import_from(importer, path, node)
                if target:
                    targets.append(target)
            for target in targets:
                if target.startswith(f"{_PACKAGE_NAME}."):
                    imports.add((importer, target))
                else:
                    for explicit in _EXPLICIT_TOP_LEVEL_PACKAGES:
                        if target.startswith(f"{explicit}."):
                            normalized = (
                                f"{_PACKAGE_NAME}.{target[len(explicit) + 1 :]}"
                            )
                            imports.add((importer, normalized))
                            break
    return imports


def _module_graph() -> dict[str, set[str]]:
    modules = _source_modules()
    graph: dict[str, set[str]] = defaultdict(set)
    for importer, target in _local_imports():
        candidate = target
        while candidate not in modules and "." in candidate:
            candidate = candidate.rsplit(".", 1)[0]
        if candidate in modules and candidate != importer:
            graph[importer].add(candidate)
    return graph


def _dependency_cycles() -> frozenset[frozenset[str]]:
    graph = _module_graph()
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    low_links: dict[str, int] = {}
    cycles: set[frozenset[str]] = set()

    def visit(module: str) -> None:
        nonlocal index
        indices[module] = index
        low_links[module] = index
        index += 1
        stack.append(module)
        on_stack.add(module)

        for dependency in graph.get(module, ()):
            if dependency not in indices:
                visit(dependency)
                low_links[module] = min(
                    low_links[module], low_links[dependency]
                )
            elif dependency in on_stack:
                low_links[module] = min(low_links[module], indices[dependency])

        if low_links[module] != indices[module]:
            return

        component: set[str] = set()
        while stack:
            dependency = stack.pop()
            on_stack.remove(dependency)
            component.add(dependency)
            if dependency == module:
                break
        if len(component) > 1:
            cycles.add(frozenset(component))

    for module in _source_modules():
        if module not in indices:
            visit(module)
    return frozenset(cycles)


def test_main_cli_stays_a_thin_composition_root() -> None:
    main = f"{_PACKAGE_NAME}.main"
    actual = {
        target for importer, target in _local_imports() if importer == main
    }

    assert actual
    assert all(
        target == f"{_PACKAGE_NAME}.version" or target.endswith(".cli")
        for target in actual
    )


def test_control_is_used_only_through_process_and_public_adapters() -> None:
    plugin_control_targets = {
        f"{_PACKAGE_NAME}.control.plugins",
        f"{_PACKAGE_NAME}.control.runtime",
        f"{_PACKAGE_NAME}.control.execution_context",
        f"{_PACKAGE_NAME}.control.jobs",
        f"{_PACKAGE_NAME}.control.tool_timeouts",
        f"{_PACKAGE_NAME}.control.mcp.composition",
        f"{_PACKAGE_NAME}.control.transfers.downloads",
        f"{_PACKAGE_NAME}.control.transfers.session_copy",
    }
    edges = (
        (importer, target)
        for importer, target in _local_imports()
        if target.startswith(f"{_PACKAGE_NAME}.control.")
        and not importer.startswith(f"{_PACKAGE_NAME}.control.")
    )

    for importer, target in edges:
        is_cli_adapter = (
            importer
            in {
                f"{_PACKAGE_NAME}.main",
                f"{_PACKAGE_NAME}.colocate.temporary_control",
            }
            and target == f"{_PACKAGE_NAME}.control.cli"
        )
        is_hosted_chat_plugin = (
            importer
            in {
                f"{_PACKAGE_NAME}.hosted_chat.control_plugin",
                f"{_PACKAGE_NAME}.hosted_chat.plugin_state",
            }
            or importer.startswith(
                (
                    f"{_PACKAGE_NAME}.hosted_chat.control_host.",
                    f"{_PACKAGE_NAME}.hosted_chat.http.",
                )
            )
            or importer == f"{_PACKAGE_NAME}.hosted_chat.http"
        ) and target in plugin_control_targets
        assert is_cli_adapter or is_hosted_chat_plugin, (importer, target)


def test_control_does_not_depend_on_hosted_chat() -> None:
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer.startswith(
            (f"{_PACKAGE_NAME}.control", f"{_PACKAGE_NAME}.ui")
        )
        and target.startswith(f"{_PACKAGE_NAME}.hosted_chat")
    )

    assert actual == frozenset()


def test_control_does_not_depend_on_executor_composition() -> None:
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer.startswith(f"{_PACKAGE_NAME}.control")
        and target.startswith(f"{_PACKAGE_NAME}.executor")
    )

    assert actual == frozenset()


def test_colocate_launcher_has_no_control_or_executor_implementation_dependency() -> (
    None
):
    imports = _local_imports()
    assert not any(
        importer == f"{_PACKAGE_NAME}.colocate.cli"
        and target.startswith(
            (f"{_PACKAGE_NAME}.control", f"{_PACKAGE_NAME}.executor")
        )
        for importer, target in imports
    )


def test_control_http_hosts_depend_on_ui_only_through_routes() -> None:
    actual = {
        target
        for importer, target in _local_imports()
        if (
            importer.startswith(f"{_PACKAGE_NAME}.control.http.")
            or importer.startswith(f"{_PACKAGE_NAME}.control.mcp.")
        )
        and (
            target.startswith(f"{_PACKAGE_NAME}.server.")
            or target.startswith(f"{_PACKAGE_NAME}.ui.")
        )
    }

    # Route composition belongs to Control; transport adapters must not pull
    # in WebUI implementation modules or legacy server internals.
    assert actual <= {f"{_PACKAGE_NAME}.ui.http.routes"}


def test_telemetry_does_not_depend_on_ui_or_transport_adapters() -> None:
    forbidden_prefixes = (
        f"{_PACKAGE_NAME}.control.",
        f"{_PACKAGE_NAME}.http.",
        f"{_PACKAGE_NAME}.server.",
        f"{_PACKAGE_NAME}.ui.",
    )
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer == f"{_PACKAGE_NAME}.executor.system_telemetry"
        and target.startswith(forbidden_prefixes)
    )

    assert actual == frozenset()


def test_ui_core_does_not_depend_on_control_or_http_adapters() -> None:
    forbidden_prefixes = (
        f"{_PACKAGE_NAME}.control.",
        f"{_PACKAGE_NAME}.server.",
    )
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer.startswith(f"{_PACKAGE_NAME}.ui")
        and not importer.startswith(f"{_PACKAGE_NAME}.ui.http")
        and target.startswith(forbidden_prefixes)
    )

    assert actual == frozenset()


def test_terminal_does_not_depend_on_transports_or_ui() -> None:
    forbidden_prefixes = (
        f"{_PACKAGE_NAME}.control.",
        f"{_PACKAGE_NAME}.http.",
        f"{_PACKAGE_NAME}.server.",
        f"{_PACKAGE_NAME}.ui.",
    )
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer.startswith(f"{_PACKAGE_NAME}.executor.terminal")
        and target.startswith(forbidden_prefixes)
    )

    assert actual == frozenset()


def test_audit_does_not_depend_on_delivery_or_terminal_layers() -> None:
    forbidden_prefixes = (
        f"{_PACKAGE_NAME}.control.",
        f"{_PACKAGE_NAME}.http.",
        f"{_PACKAGE_NAME}.server.",
        f"{_PACKAGE_NAME}.terminal.",
        f"{_PACKAGE_NAME}.ui.",
    )
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer.startswith(f"{_PACKAGE_NAME}.audit")
        and target.startswith(forbidden_prefixes)
    )

    assert actual == frozenset()


def test_patch_mechanics_stay_below_delivery_layers() -> None:
    forbidden_prefixes = (
        f"{_PACKAGE_NAME}.control.",
        f"{_PACKAGE_NAME}.http.",
        f"{_PACKAGE_NAME}.server.",
        f"{_PACKAGE_NAME}.ui.",
    )
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer == f"{_PACKAGE_NAME}.executor.patch.envelope"
        and target.startswith(forbidden_prefixes)
    )

    assert actual == frozenset()


def test_terminal_uses_only_low_level_ops_helpers() -> None:
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer.startswith(f"{_PACKAGE_NAME}.executor.terminal")
        and target.startswith(f"{_PACKAGE_NAME}.ops.")
    )

    assert all(
        target.startswith(f"{_PACKAGE_NAME}.ops.utils.")
        for _importer, target in actual
    )


def test_agent_bridge_data_dependencies_follow_layering() -> None:
    layers = {
        f"{_PACKAGE_NAME}.agent_bridge.models": 0,
        f"{_PACKAGE_NAME}.agent_bridge.redaction": 0,
        f"{_PACKAGE_NAME}.agent_bridge.auth": 1,
        f"{_PACKAGE_NAME}.agent_bridge.skills": 1,
        f"{_PACKAGE_NAME}.agent_bridge.sources": 2,
        f"{_PACKAGE_NAME}.agent_bridge.status": 2,
    }
    violations = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer in layers
        and target in layers
        and layers[target] > layers[importer]
    )

    assert violations == frozenset()


def test_agent_bridge_models_are_a_dependency_leaf() -> None:
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer == f"{_PACKAGE_NAME}.agent_bridge.models"
    )

    assert actual == frozenset()


_EXECUTOR_POLICY_FIELDS = EXECUTOR_ONLY_SETTING_NAMES


def test_shared_mechanism_layers_do_not_depend_on_executor_implementation() -> (
    None
):
    shared_prefixes = (
        f"{_PACKAGE_NAME}.agent_bridge",
        f"{_PACKAGE_NAME}.jobs",
        f"{_PACKAGE_NAME}.tools",
    )
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer.startswith(shared_prefixes)
        and target.startswith(f"{_PACKAGE_NAME}.executor")
    )

    assert actual == frozenset()


def test_control_shared_http_and_public_tools_do_not_read_executor_policy() -> (
    None
):
    violations: list[tuple[str, int, str]] = []
    roots = (
        _PROJECT_ROOT
        / "packages"
        / "workgate-control"
        / "src"
        / "workgate"
        / "control",
        _PROJECT_ROOT
        / "packages"
        / "workgate-core"
        / "src"
        / "workgate"
        / "tools"
        / "registry",
    )
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(
                path.read_text(encoding="utf-8"), filename=str(path)
            )
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr in _EXECUTOR_POLICY_FIELDS
                ):
                    violations.append(
                        (
                            str(path.relative_to(_PROJECT_ROOT)),
                            node.lineno,
                            node.attr,
                        )
                    )

    assert violations == []


def test_control_builds_without_executor_or_native_terminal_dependencies(
    tmp_path: Path,
) -> None:
    script = textwrap.dedent(
        f"""
        import importlib.abc
        from pathlib import Path

        class BlockExecutorImports(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.startswith("workgate_executor.executor"):
                    raise ModuleNotFoundError(f"blocked executor dependency: {{fullname}}")
                return None

        import sys
        sys.meta_path.insert(0, BlockExecutorImports())

        from workgate_core.config.settings import Settings
        from workgate_control.control.runtime import build_control_runtime

        root = Path({str(tmp_path)!r})
        runtime = build_control_runtime(
            Settings(
                default_workdir=root / "executor-workspace-must-not-be-needed",
                state_dir=root / "control-state",
                auth_mode="none",
                ui_enabled=False,
            )
        )
        assert runtime.state_store.layout.root == root / "control-state"
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_source_dependency_graph_has_no_cycles() -> None:
    assert _dependency_cycles() == _ALLOWED_DEPENDENCY_CYCLES


def test_executor_runtime_never_imports_monolithic_settings_authority() -> None:
    """Executor code may use bootstrap helpers, but not ambient Settings authority."""
    forbidden = {"Settings", "get_settings", "configure_settings"}
    actual: list[tuple[str, str]] = []
    root = (
        _PROJECT_ROOT
        / "packages"
        / "workgate-executor"
        / "src"
        / "workgate"
        / "executor"
    )
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            target = _resolve_import_from(_module_name(path), path, node)
            if target != f"{_PACKAGE_NAME}.config.settings":
                continue
            actual.extend(
                (str(path.relative_to(_PROJECT_ROOT)), alias.name)
                for alias in node.names
                if alias.name in forbidden
            )
    assert actual == []


def test_normal_runtime_policy_does_not_read_ambient_settings() -> None:
    """Only explicit config/bootstrap composition may access the ambient getter."""
    allowed = {
        Path("config/control.py"),
        Path("config/role_config.py"),
        Path("config/settings.py"),
        Path("control/http/app.py"),
        Path("control/mcp/app.py"),
    }
    settings_module = f"{_PACKAGE_NAME}.config.settings"
    config_module = f"{_PACKAGE_NAME}.config"
    violations: list[str] = []
    for path in _all_package_py_files():
        relative = _relative_package_path(path)
        if relative in allowed:
            continue
        module = _module_name(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == settings_module:
                        violations.append(
                            f"{relative}:{node.lineno}: imports ambient settings module"
                        )
            elif isinstance(node, ast.ImportFrom):
                target = _resolve_import_from(module, path, node)
                if target == settings_module and any(
                    alias.name == "get_settings" for alias in node.names
                ):
                    violations.append(
                        f"{relative}:{node.lineno}: imports ambient get_settings"
                    )
                if target == config_module and any(
                    alias.name == "settings" for alias in node.names
                ):
                    violations.append(
                        f"{relative}:{node.lineno}: imports ambient settings module"
                    )
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "get_settings"
            ):
                violations.append(
                    f"{relative}:{node.lineno}: ambient get_settings()"
                )

    assert violations == []


def test_only_control_bootstrap_installs_ambient_settings() -> None:
    """Process-wide Settings installation is a control-bootstrap compatibility seam."""
    allowed = {
        Path("config/settings.py"),
        Path("control/cli.py"),
    }
    settings_module = f"{_PACKAGE_NAME}.config.settings"
    violations: list[str] = []
    for path in _all_package_py_files():
        relative = _relative_package_path(path)
        if relative in allowed:
            continue
        module = _module_name(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                target = _resolve_import_from(module, path, node)
                if target == settings_module and any(
                    alias.name == "configure_settings" for alias in node.names
                ):
                    violations.append(
                        f"{relative}:{node.lineno}: imports configure_settings"
                    )
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "configure_settings"
            ):
                violations.append(
                    f"{relative}:{node.lineno}: installs ambient Settings"
                )

    assert violations == []


def test_control_cli_imports_without_executor_dependencies() -> None:
    script = textwrap.dedent(
        """
        import importlib.abc
        import sys

        class BlockExecutorImports(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.startswith("workgate_executor.executor"):
                    raise ModuleNotFoundError(f"blocked executor dependency: {fullname}")
                return None

        sys.meta_path.insert(0, BlockExecutorImports())
        import workgate_control.control.cli
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_config_layer_does_not_depend_on_runtime_role_packages() -> None:
    forbidden_prefixes = (
        f"{_PACKAGE_NAME}.control.",
        f"{_PACKAGE_NAME}.executor.",
    )
    actual = frozenset(
        (importer, target)
        for importer, target in _local_imports()
        if importer.startswith(f"{_PACKAGE_NAME}.config")
        and target.startswith(forbidden_prefixes)
    )

    assert actual == frozenset()


# MALH (Modular, Acyclic, Layered, Hierarchical) architecture registry.
# Every top-level package or module under src/workgate/ must be assigned a layer.
_MALH_LAYERS: dict[str, int] = {
    # L0: Core primitives (zero business/runtime dependencies)
    "protocol": 0,
    "schemas": 0,
    "errors": 0,
    "platform": 0,
    "app_paths": 0,
    "build_info": 0,
    "version": 0,
    "utils": 0,
    "persistence": 0,
    # L1: Shared domain services & cross-cutting mechanisms
    "config": 1,
    "supervisor": 1,
    "audit": 1,
    "jobs": 1,
    "agent_bridge": 1,
    "tools": 1,
    # L2: Role runtimes & transport/UI adapters
    "oauth": 2,
    "control": 2,
    "ui": 2,
    "executor": 2,
    "hosted_chat": 2,
    # L3: Entrypoints & composition root
    "cli": 3,
    "colocate": 3,
    "main": 3,
}

# Ratcheted architectural debt to be eliminated in Phase 1.
# Tests fail both on new violations and on stale entries once fixed.
_KNOWN_UPWARD_LAYER_EDGES: frozenset[tuple[str, str]] = frozenset()
_KNOWN_PACKAGE_2CYCLES: frozenset[tuple[str, str]] = frozenset()


def _top_level_package(module: str) -> str | None:
    parts = module.split(".")
    if len(parts) < 2 or parts[0] != _PACKAGE_NAME:
        return None
    return parts[1]


def _package_dependency_edges() -> set[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    for importer, imported in _local_imports():
        src_pkg = _top_level_package(importer)
        dst_pkg = _top_level_package(imported)
        if src_pkg and dst_pkg and src_pkg != dst_pkg:
            edges.add((src_pkg, dst_pkg))
    return edges


def test_all_top_level_packages_have_explicit_malh_layer() -> None:
    discovered = {
        pkg
        for module in _source_modules()
        if (pkg := _top_level_package(module)) is not None
    }
    assert discovered == set(_MALH_LAYERS), (
        f"Unclassified packages: {sorted(discovered - set(_MALH_LAYERS))}; "
        f"stale entries: {sorted(set(_MALH_LAYERS) - discovered)}"
    )


def test_malh_layer_dependencies_flow_downward() -> None:
    upward = {
        (src, dst)
        for src, dst in _package_dependency_edges()
        if _MALH_LAYERS[dst] > _MALH_LAYERS[src]
    }
    assert upward == _KNOWN_UPWARD_LAYER_EDGES, (
        f"New upward MALH violations: {sorted(upward - _KNOWN_UPWARD_LAYER_EDGES)}; "
        f"fixed debt to remove: {sorted(_KNOWN_UPWARD_LAYER_EDGES - upward)}"
    )


def test_top_level_packages_have_no_untracked_mutual_cycles() -> None:
    edges = _package_dependency_edges()
    cycles = {(a, b) for a, b in edges if a < b and (b, a) in edges}
    assert cycles == _KNOWN_PACKAGE_2CYCLES, (
        f"New package 2-cycles: {sorted(cycles - _KNOWN_PACKAGE_2CYCLES)}; "
        f"fixed cycles to remove: {sorted(_KNOWN_PACKAGE_2CYCLES - cycles)}"
    )


_WORKSPACE_PACKAGE_MAP: dict[str, str] = {
    # workgate-protocol (pure Pydantic wire schemas & error contracts)
    "protocol": "workgate-protocol",
    "schemas": "workgate-protocol",
    "errors": "workgate-protocol",
    # workgate-core (L0 + shared L1)
    "platform": "workgate-core",
    "persistence": "workgate-core",
    "app_paths": "workgate-core",
    "build_info": "workgate-core",
    "version": "workgate-core",
    "utils": "workgate-core",
    "config": "workgate-core",
    "supervisor": "workgate-core",
    "audit": "workgate-core",
    "jobs": "workgate-core",
    "agent_bridge": "workgate-core",
    "tools": "workgate-core",
    # L2 distribution packages
    "hosted_chat": "workgate-hosted-chat",
    "oauth": "workgate-control",
    "control": "workgate-control",
    "ui": "workgate-control",
    # L3 meta/CLI entrypoint package
    "main": "workgate-cli",
    "cli": "workgate-cli",
    "colocate": "workgate-cli",
}

_ALLOWED_WORKSPACE_EDGES: frozenset[tuple[str, str]] = frozenset(
    {
        ("workgate-cli", "workgate-control"),
        ("workgate-cli", "workgate-hosted-chat"),
        ("workgate-cli", "workgate-core"),
        ("workgate-cli", "workgate-protocol"),
        ("workgate-control", "workgate-core"),
        ("workgate-control", "workgate-protocol"),
        ("workgate-hosted-chat", "workgate-control"),
        ("workgate-hosted-chat", "workgate-core"),
        ("workgate-hosted-chat", "workgate-protocol"),
        ("workgate-core", "workgate-protocol"),
    }
)

_KNOWN_SUBPACKAGE_2CYCLES: dict[str, frozenset[tuple[str, str]]] = {
    "control": frozenset({("http", "mcp")}),
    "hosted_chat": frozenset(
        {
            ("actions", "approvals"),
            ("agents", "graph"),
            ("approvals", "graph"),
            ("attachments", "storage"),
            ("events", "generations"),
            ("generations", "graph"),
            ("generations", "tools"),
            ("graph", "providers"),
            ("graph", "subagents"),
            ("graph", "tools"),
            ("provider_plugins", "providers"),
            ("providers", "subagents"),
            ("providers", "tools"),
        }
    ),
}


def test_workspace_package_boundaries() -> None:
    """Enforce zero-violation DAG boundaries across the six uv workspace packages."""
    assert set(_WORKSPACE_PACKAGE_MAP) == set(_MALH_LAYERS)
    violations: list[tuple[str, str, str, str]] = []
    for importer, target in sorted(_local_imports()):
        src_pkg = _top_level_package(importer)
        dst_pkg = _top_level_package(target)
        if not src_pkg or not dst_pkg:
            continue
        src_ws = _WORKSPACE_PACKAGE_MAP[src_pkg]
        dst_ws = _WORKSPACE_PACKAGE_MAP[dst_pkg]
        if (
            src_ws != dst_ws
            and (src_ws, dst_ws) not in _ALLOWED_WORKSPACE_EDGES
        ):
            violations.append((src_ws, dst_ws, importer, target))
    assert violations == [], f"Workspace boundary violations: {violations}"


def test_runtime_subpackages_have_no_untracked_mutual_cycles() -> None:
    """Ratchet subpackage 2-cycles inside large L2 runtimes toward zero."""
    edges = _local_imports()
    for runtime, known in _KNOWN_SUBPACKAGE_2CYCLES.items():
        prefix = f"{_PACKAGE_NAME}.{runtime}."
        sub_edges: set[tuple[str, str]] = set()
        for importer, target in edges:
            if importer.startswith(prefix) and target.startswith(prefix):
                src_sub = importer[len(prefix) :].split(".", 1)[0]
                dst_sub = target[len(prefix) :].split(".", 1)[0]
                if src_sub != dst_sub:
                    sub_edges.add((src_sub, dst_sub))
        cycles = {(a, b) for a, b in sub_edges if a < b and (b, a) in sub_edges}
        assert cycles == known, (
            f"{runtime} subpackage 2-cycles drift — "
            f"new: {sorted(cycles - known)}; "
            f"fixed to remove: {sorted(known - cycles)}"
        )


# ---------------------------------------------------------------------------
# Native Rust Executor (crates/workgate-executor) MALH enforcement
# ---------------------------------------------------------------------------
_RUST_EXECUTOR_SRC = (
    Path(__file__).resolve().parents[2] / "crates" / "workgate-executor" / "src"
)
_RUST_MALH_LAYERS: dict[str, int] = {
    # L0 — Core & wire protocol
    "path": 0,
    "profile": 0,
    "protocol": 0,
    # L1 — Domain services
    "agent_bridge": 1,
    "browser": 1,
    "fs": 1,
    "gui": 1,
    "ops": 1,
    "search": 1,
    "shell": 1,
    "transfer": 1,
    # L2 — Runtime orchestration
    "client": 2,
    "dispatch": 2,
    "session": 2,
    "session_orientation": 2,
    # L3 — Crate composition & CLI entrypoints
    "lib": 3,
    "main": 3,
}
_RUST_CRATE_IMPORT_RE = re.compile(r"\buse\s+crate::([a-z_][a-z0-9_]*)\b")


def _rust_top_module(path: Path) -> str:
    rel = path.relative_to(_RUST_EXECUTOR_SRC)
    return rel.parts[0] if len(rel.parts) > 1 else rel.stem


def test_rust_executor_malh_layers_and_acyclicity() -> None:
    """Every Rust executor module has an explicit MALH layer and downward-only imports."""
    rs_files = sorted(_RUST_EXECUTOR_SRC.rglob("*.rs"))
    discovered = {_rust_top_module(path) for path in rs_files}
    assert discovered == set(_RUST_MALH_LAYERS), (
        f"Rust MALH layer map drift — "
        f"unclassified: {sorted(discovered - set(_RUST_MALH_LAYERS))}; "
        f"stale: {sorted(set(_RUST_MALH_LAYERS) - discovered)}"
    )

    edges: set[tuple[str, str]] = set()
    upward: list[tuple[str, int, str, int, str]] = []
    for path in rs_files:
        src_mod = _rust_top_module(path)
        src_layer = _RUST_MALH_LAYERS[src_mod]
        text = path.read_text(encoding="utf-8")
        for match in _RUST_CRATE_IMPORT_RE.finditer(text):
            dst_mod = match.group(1)
            if dst_mod == src_mod or dst_mod not in _RUST_MALH_LAYERS:
                continue
            dst_layer = _RUST_MALH_LAYERS[dst_mod]
            edges.add((src_mod, dst_mod))
            if src_layer < dst_layer:
                upward.append(
                    (
                        src_mod,
                        src_layer,
                        dst_mod,
                        dst_layer,
                        str(
                            path.relative_to(
                                Path(__file__).resolve().parents[2]
                            )
                        ),
                    )
                )
    assert upward == [], f"Upward Rust MALH layer edges: {upward}"

    cycles = {(a, b) for a, b in edges if a < b and (b, a) in edges}
    assert cycles == set(), f"Rust module mutual cycles: {sorted(cycles)}"


def test_rust_executor_no_monolithic_files() -> None:
    """Keep Rust executor modules modular and dispatch.rs a thin router."""
    oversized: list[tuple[str, int]] = []
    for path in sorted(_RUST_EXECUTOR_SRC.rglob("*.rs")):
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        limit = 300 if path.name == "dispatch.rs" else 550
        if line_count > limit:
            oversized.append(
                (
                    str(path.relative_to(Path(__file__).resolve().parents[2])),
                    line_count,
                )
            )
    assert oversized == [], f"Oversized Rust modules: {oversized}"


def test_rust_executor_covers_all_python_executor_operations() -> None:
    """Enforce 100% operation parity between Control protocol and Rust dispatch.rs."""
    from workgate_protocol.protocol import executor as proto_exec

    canonical_tool_ops = (
        "activate_agent_skill",
        "agent_mcp.call_tool",
        "agent_mcp.list_servers",
        "agent_mcp.list_tools",
        "agent_mcp.manage",
        "agent_skill.manage",
        "apply_patch",
        "bash",
        "browser_act",
        "browser_run_script",
        "browser_session",
        "browser_snapshot",
        "close_terminal_bridge",
        "dashboard_snapshot",
        "delete_file_or_dir",
        "edit_lines",
        "fetch",
        "glob_search",
        "gui_action",
        "gui_list",
        "gui_state",
        "hashline_edit",
        "job",
        "kill_persistent_shell",
        "list_agent_skills",
        "list_files",
        "list_persistent_shells",
        "open_terminal_bridge",
        "read",
        "read_agent_skill_file",
        "read_persistent_shell_output",
        "read_terminal_bridge",
        "resize_persistent_shell",
        "resize_terminal_bridge",
        "run_python_code",
        "search",
        "secret_scan",
        "send_persistent_shell_input",
        "start_persistent_shell",
        "transfer_abandon_import",
        "transfer_abort_write",
        "transfer_alloc_temp_path",
        "transfer_begin_write",
        "transfer_copy_file",
        "transfer_delete_temp_path",
        "transfer_finish_write",
        "transfer_pack_dir",
        "transfer_read_chunk",
        "transfer_release_receipts",
        "transfer_stat",
        "transfer_unpack_archive",
        "transfer_write_chunk",
        "tree_view",
        "view_image",
        "workspace_search",
        "write_file",
        "write_terminal_bridge",
    )

    dispatch_src = (_RUST_EXECUTOR_SRC / "dispatch.rs").read_text(
        encoding="utf-8"
    )
    rust_literals = set(re.findall(r'"([a-z0-9_.]+)"', dispatch_src))
    const_ops = {
        name: getattr(proto_exec, name)
        for name in dir(proto_exec)
        if name.endswith("_OP")
    }
    rust_ops = rust_literals | {
        op for name, op in const_ops.items() if name in dispatch_src
    }

    expected_ops = set(canonical_tool_ops) | set(const_ops.values())
    prefixes = ("ui.files.", "ui.terminals.", "transfer.", "peer.")
    missing = sorted(
        op
        for op in expected_ops
        if op not in rust_ops and not any(op.startswith(pf) for pf in prefixes)
    )
    assert missing == [], f"Operations missing from Rust dispatch.rs: {missing}"
