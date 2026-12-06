"""POSIX subprocess launch contracts."""

import ntpath
import os
import sys

from ..platform.host import HostOS, host_os


def _env_name(*parts: str) -> str:
    return "".join(parts)


_FROZEN_LOADER_ENV_VARS = (
    _env_name("LD", "_", "LIBRARY", "_", "PATH"),
    _env_name("LD", "_", "PRE", "LOAD"),
    _env_name("DYLD", "_", "LIBRARY", "_", "PATH"),
    _env_name("DYLD", "_", "INSERT", "_", "LIBRARIES"),
)


_BUILTIN_BLOCKED_ENV_NAMES = frozenset({"PYTHONPATH"})
_BUILTIN_BLOCKED_ENV_PREFIXES = ("WORKGATE_", "DOCKER_")


def user_subprocess_env_name_blocked(
    name: str,
    *,
    blocked_names: tuple[str, ...] = (),
    blocked_prefixes: tuple[str, ...] = (),
) -> bool:
    """Return whether one environment variable is hidden from user subprocesses."""
    if host_os() is HostOS.WINDOWS:
        # Windows environment keys are case-insensitive.
        name = name.upper()
        blocked_names = tuple(item.upper() for item in blocked_names)
        blocked_prefixes = tuple(item.upper() for item in blocked_prefixes)
    return (
        name in _BUILTIN_BLOCKED_ENV_NAMES
        or name in blocked_names
        or name.startswith(_BUILTIN_BLOCKED_ENV_PREFIXES)
        or name.startswith(blocked_prefixes)
    )


def _restore_or_remove_loader_var(env: dict[str, str], name: str) -> None:
    original_name = f"{name}_ORIG"
    original_value = env.pop(original_name, None)
    if original_value:
        env[name] = original_value
    else:
        env.pop(name, None)


def user_subprocess_env(
    *,
    blocked_names: tuple[str, ...] = (),
    blocked_prefixes: tuple[str, ...] = (),
    frozen: bool | None = None,
) -> dict[str, str]:
    """Return a sanitized environment for commands launched on behalf of users."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not user_subprocess_env_name_blocked(
            key,
            blocked_names=blocked_names,
            blocked_prefixes=blocked_prefixes,
        )
    }
    # Some Windows virtualenv launchers (including uv-managed CPython) set
    # PYTHONHOME to the Executor's base runtime. Child Python executables
    # would then load that runtime's stdlib instead of their own.
    if host_os() is HostOS.WINDOWS and sys.prefix != sys.base_prefix:
        base_home = ntpath.normcase(ntpath.normpath(sys.base_prefix))
        for key in tuple(env):
            if key.upper() != "PYTHONHOME":
                continue
            value = env[key]
            if value and ntpath.normcase(ntpath.normpath(value)) == base_home:
                env.pop(key, None)
    is_frozen = (
        bool(getattr(sys, "frozen", False) or getattr(sys, "_MEIPASS", None))
        if frozen is None
        else frozen
    )
    if is_frozen:
        for name in _FROZEN_LOADER_ENV_VARS:
            _restore_or_remove_loader_var(env, name)
        for name in tuple(env):
            if user_subprocess_env_name_blocked(
                name,
                blocked_names=blocked_names,
                blocked_prefixes=blocked_prefixes,
            ):
                env.pop(name, None)
    return env
