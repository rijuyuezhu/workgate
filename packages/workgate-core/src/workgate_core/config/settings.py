"""Runtime settings for Workgate."""

import hashlib
import os
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from ..app_paths import app_paths, ensure_private_directory
from ..persistence import StateLayout
from ..platform.shell import default_python, default_shell

AUDIT_LOG_STATE_DIR_NAME = "audit_log"
AUDIT_PAYLOAD_STATE_DIR_NAME = "payloads"
AGENT_AUTH_STATE_DIR_NAME = "agent_auth"
ENV_PREFIX = "WORKGATE_"
_CONFIG_PATH_FIELDS = frozenset({"default_workdir", "state_dir", "data_dir"})
_RESERVED_UI_PATHS = (
    "/api",
    "/downloads",
    "/healthz",
    "/mcp",
    "/oauth",
    "/openapi.json",
    "/readyz",
    "/redoc",
    "/docs",
)

_PositiveInt = Annotated[int, Field(gt=0)]
_NonNegativeInt = Annotated[int, Field(ge=0)]
_PositiveFloat = Annotated[float, Field(gt=0)]
_Port = Annotated[int, Field(ge=1, le=65535)]
_StringList = Annotated[list[str], NoDecode]


def normalize_ui_path(value: str) -> str:
    """Normalize and validate the browser UI mount path."""
    raw = str(value or "").strip()
    if not raw.startswith("/"):
        raise ValueError("ui_path must start with '/'")
    if any(character in raw for character in ("?", "#", "\\")):
        raise ValueError("ui_path must be a plain URL path")
    parts = [part for part in raw.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise ValueError(
            "ui_path must identify a non-root path without dot segments"
        )
    if any(not re.fullmatch(r"[A-Za-z0-9._~-]+", part) for part in parts):
        raise ValueError(
            "ui_path segments may contain only URL-safe ASCII characters"
        )
    normalized = "/" + "/".join(parts)
    for reserved in _RESERVED_UI_PATHS:
        if normalized == reserved or normalized.startswith(reserved + "/"):
            raise ValueError(
                f"ui_path conflicts with reserved service path: {reserved}"
            )
    return normalized


class Settings(BaseSettings):
    """Runtime settings.

    Environment variables use the WORKGATE_ prefix. Optional YAML config can
    be supplied with --config or WORKGATE_CONFIG. Effective precedence is:
    defaults < config file < environment variables < CLI overrides.
    """

    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX, extra="ignore", use_attribute_docstrings=True
    )
    """Pydantic settings configuration for environment loading."""

    # Server.
    mode: Literal["mcp", "http", "stdio"] = "mcp"
    """Server transport mode."""
    host: str = "127.0.0.1"
    """Bind host for HTTP/MCP transports; defaults to loopback for reverse-proxy deployments."""
    port: _Port = 8765
    """Bind port for HTTP/MCP transports."""
    log_level: Literal["critical", "error", "warning", "info", "debug"] = "info"
    """Runtime log level for Workgate and its HTTP server."""
    forwarded_allow_ips: str = "127.0.0.1"
    """Comma-separated proxy addresses/networks trusted for forwarded HTTP headers."""

    # WebUI.
    hosted_chat_enabled: bool = True
    """Enable development-stage Hosted Chat routes; off pending acceptance."""
    ui_enabled: bool = True
    """Mount the browser WebUI and its authenticated API on the HTTP server."""
    ui_path: str = "/ui"
    """Non-root URL path where the browser WebUI is mounted."""
    ui_terminal_idle_timeout_s: _NonNegativeInt = 3600
    """Idle timeout for authenticated WebUI terminal WebSockets; 0 disables idle expiry."""
    ui_task_page_size: int = Field(default=50, ge=1, le=100)
    """Default WebUI Task page size; requests have a fixed safety cap of 100."""
    ui_terminal_max_connections: int = Field(default=8, ge=1, le=128)
    """Maximum concurrent WebUI terminal WebSocket connections."""

    # Paths and state.
    default_workdir: Path = Field(default_factory=Path.cwd)
    """Default executor working directory; missing defaults fall back to the filesystem root."""
    state_dir: Path = Field(default_factory=lambda: app_paths().state_dir)
    """Directory for durable Workgate runtime state."""
    state_backend: Literal["file", "sqlite"] = "file"
    """Control state persistence backend (file or sqlite WAL)."""
    data_dir: Path = Field(default_factory=lambda: app_paths().data_dir)
    """Directory for durable Workgate application data such as immutable control payloads."""

    # Authentication and OAuth.
    auth_mode: Literal["none", "oauth"] = "oauth"
    """Authentication mode. Do not expose public services with none."""
    auth_bypass_localhost: bool = False
    """Allow direct loopback HTTP requests without bearer authentication. Forwarded or non-loopback Host requests still require OAuth."""
    mcp_session_idle_timeout_s: _PositiveInt = 1800
    """Idle timeout for stateful Streamable HTTP MCP sessions in seconds."""
    mcp_max_sessions: _PositiveInt = 1024
    """Maximum concurrent stateful Streamable HTTP MCP sessions."""
    base_url: str | None = None
    """Externally reachable base URL used for OAuth metadata, callbacks, and generated links. If unset, URLs fall back to the bind host and port; configure this before exposing the service behind a proxy or public hostname."""
    oauth_issuer: str | None = None
    """Override URL for OAuth issuer metadata; usually derived from base_url."""
    oauth_resource: str | None = None
    """Override URL for OAuth resource metadata; usually derived from base_url plus /mcp."""
    oauth_admin_pin: str | None = None
    """Admin PIN required to approve OAuth authorization. Public OAuth URLs require a non-placeholder value of at least 8 characters."""
    oauth_access_token_ttl_s: _NonNegativeInt = 3600
    """Bearer token lifetime in seconds; 0 disables token expiry."""
    oauth_code_ttl_s: _PositiveInt = 300
    """OAuth authorization-code lifetime in seconds. The authorization must be done within this time."""
    oauth_max_pending_codes: _NonNegativeInt = 2048
    """Maximum unused, unexpired OAuth authorization codes kept in memory; set to 0 to disable this capacity limit."""
    oauth_client_ttl_s: _NonNegativeInt = 86400
    """Pending OAuth client registration lifetime in seconds. Approved clients are persisted without this TTL; set to 0 to disable pending expiration."""
    oauth_max_dynamic_clients: _NonNegativeInt = 256
    """Maximum pending OAuth client registrations kept in memory. Approved clients do not count; set to 0 to disable this capacity limit."""
    oauth_registration_max_body_bytes: _PositiveInt = 16384
    """Maximum JSON body size accepted by dynamic OAuth client registration."""
    oauth_registration_max_redirect_uris: _PositiveInt = 10
    """Maximum redirect URIs accepted in one dynamic OAuth client registration."""
    oauth_registration_max_redirect_uri_chars: _PositiveInt = 2048
    """Maximum length of each dynamic OAuth client redirect URI."""
    oauth_registration_max_client_name_chars: _PositiveInt = 200
    """Maximum length of a dynamic OAuth client display name."""

    # Safety and resource limits.
    tool_timeout_s: _PositiveFloat = 60
    """Base control-owned MCP/HTTP tool watchdog timeout in seconds."""
    run_shell_default_timeout_s: _PositiveInt = 10
    """Default timeout for bounded shell command calls in seconds."""
    run_shell_max_timeout_s: _PositiveInt = 3600
    """Maximum timeout accepted by bounded shell command calls in seconds."""
    subprocess_env_blocklist: _StringList = Field(default_factory=list)
    """Additional exact environment variable names withheld from user-launched subprocesses."""
    subprocess_env_blocked_prefixes: _StringList = Field(default_factory=list)
    """Additional environment variable prefixes withheld from user-launched subprocesses."""
    max_output_bytes: _PositiveInt = 200_000
    """Command output limit in bytes."""
    max_job_log_bytes: _PositiveInt = 10_000_000
    """Maximum retained output bytes for one tracked background-job attempt."""
    max_jobs: _NonNegativeInt = 1_000
    """Maximum retained tracked-job records; 0 keeps only active jobs."""
    max_agent_sessions: int | None = Field(default=None, ge=1, le=10_000)
    """Control-wide execution-session limit; null admits unlimited sessions. A full explicit cap may reclaim sessions idle for 5 hours after confirming no active resources."""
    agent_session_retention_s: int = Field(
        default=30 * 24 * 60 * 60,
        ge=0,
        le=366 * 24 * 60 * 60,
    )
    """Idle execution-session retention (seconds), checked hourly; 0 disables age expiry. Active jobs, terminals, offline and unconfirmed sessions are preserved."""
    max_session_snapshots: int = Field(default=2_000, ge=1, le=100_000)
    """Maximum grounding snapshots retained for one execution session."""
    max_session_snapshot_bytes: int = Field(
        default=8 * 1024 * 1024,
        ge=1_024,
        le=16_000_000,
    )
    """Maximum encoded grounding-snapshot metadata retained for one session."""
    max_file_read_bytes: _PositiveInt = 512_000
    """Per-file read limit in bytes."""
    max_view_image_bytes: _PositiveInt = 20 * 1024 * 1024
    """Maximum raw bytes accepted by the native MCP image viewer."""
    max_skills: _PositiveInt = 256
    """Maximum number of discovered Skills across all configured sources."""
    max_skill_related_files: _PositiveInt = 1_000
    """Maximum related files returned for one Skill."""
    max_skill_scan_entries: _PositiveInt = 5_000
    """Maximum filesystem entries inspected during one Skill registry scan."""
    max_skill_path_bytes: _PositiveInt = 200_000
    """Maximum UTF-8 bytes used by returned related Skill paths."""
    max_file_write_bytes: _PositiveInt = 5_000_000
    """Per-file write/edit limit in bytes."""
    max_grep_results: _PositiveInt = 200
    """Maximum grep result count."""
    max_directory_entries: _PositiveInt = 5_000
    """Maximum listed directory entries."""
    max_glob_results: _PositiveInt = 5_000
    """Maximum glob search results."""
    max_tree_entries: _PositiveInt = 5_000
    """Maximum tree-view entries."""
    max_todos: _PositiveInt = 1_000
    """Todo-list item limit."""
    task_idle_block_after_s: int = Field(default=0, ge=0, le=365 * 24 * 60 * 60)
    """Optional auto-block of idle Tasks; disabled by default."""
    max_todo_bytes: _PositiveInt = 1_000_000
    """Todo-list total byte limit."""
    max_http_request_bytes: _NonNegativeInt = 16_000_000
    """Maximum inbound HTTP request-body bytes; 0 disables the shared limit."""
    max_audit_log_bytes: _NonNegativeInt = 20_000_000
    """Maximum active audit JSONL bytes before recent-record retention; 0 disables this size cap."""
    max_audit_archive_bytes: _NonNegativeInt = 1_000_000_000
    """Total compressed cold Audit archive budget; zero disables cold retention."""
    max_audit_event_bytes: _PositiveInt = 1_000_000
    """Maximum encoded bytes retained for one audit event before preview truncation."""
    audit_payloads_enabled: bool = True
    """Store large audit field values as private content-addressed payloads."""
    audit_inline_value_bytes: int = Field(
        default=16 * 1024, ge=256, le=16_000_000
    )
    """Maximum canonical JSON bytes kept inline for one audit field value."""
    max_audit_payload_bytes: int = Field(
        default=64 * 1024 * 1024, ge=1_024, le=1_000_000_000
    )
    """Maximum canonical JSON bytes accepted for one recoverable audit payload."""
    max_audit_payload_store_bytes: int = Field(
        default=256 * 1024 * 1024, ge=1_024, le=4_000_000_000
    )
    """Maximum compressed bytes retained in the private audit payload store."""
    audit_payload_retention_s: int = Field(
        default=7 * 24 * 60 * 60, ge=0, le=366 * 24 * 60 * 60
    )
    """Recovery lifetime and orphan grace period for private audit payload objects."""
    max_tmp_files: _NonNegativeInt = 500
    """Temporary-file count limit; 0 removes all eligible scratch files during pruning."""
    max_tmp_bytes: _NonNegativeInt = 50_000_000
    """Temporary-file byte limit; 0 removes all eligible scratch files during pruning."""
    max_transfer_payload_bytes: _PositiveInt = 4 * 1024 * 1024 * 1024
    """Maximum retained bytes admitted for one cross-executor transfer payload."""
    max_transfer_payload_store_bytes: _PositiveInt = 16 * 1024 * 1024 * 1024
    """Maximum aggregate bytes reserved or retained for cross-executor transfer payloads."""
    transfer_object_store_bucket: str | None = None
    """S3-compatible bucket enabling the optional object-store transfer route."""
    transfer_object_store_prefix: str = "workgate"
    """Object-key prefix used for temporary transfer objects."""
    transfer_object_store_region: str | None = None
    """Optional S3-compatible region used by the control-side presigner."""
    transfer_object_store_endpoint_url: str | None = None
    """Optional S3-compatible endpoint URL used by the control-side presigner."""
    transfer_object_store_presign_ttl_s: _PositiveInt = 3600
    """Lifetime in seconds for object-store presigned PUT/GET URLs."""
    max_transfer_archive_entries: _PositiveInt = 100_000
    """Maximum entries accepted from one transferred archive."""
    max_transfer_unpacked_bytes: _PositiveInt = 10_000_000_000
    """Maximum declared regular-file bytes accepted while unpacking an archive."""
    max_concurrent_commands: _PositiveInt = 4
    """Concurrent command limit."""
    max_tmux_sessions: _PositiveInt = 16
    """Persistent shell limit."""
    file_download_enabled: bool = True
    """Enable download links created by protected tools."""
    file_download_default_ttl_s: _PositiveInt = 3600
    """Default lifetime for file download links in seconds."""
    file_download_max_ttl_s: _PositiveInt = 604800
    """Maximum lifetime accepted for file download links in seconds."""
    file_download_default_max_downloads: _NonNegativeInt = 0
    """Default download-count limit for file links; 0 means unlimited until expiry."""
    file_download_max_file_bytes: _NonNegativeInt = 0
    """Maximum file size allowed for download links; 0 disables this size limit."""
    # Executor transport.
    executor_max_pending_commands: int = Field(default=64, ge=1)
    """Maximum queued or offered ordinary commands retained per executor."""
    executor_pairing_max_pending: int = Field(default=32, ge=1, le=1024)
    """Maximum live process-local executor pairing attempts admitted by control."""
    executor_pairing_ttl_s: int = Field(default=600, ge=60, le=24 * 3600)
    """Lifetime in seconds for one process-local executor pairing attempt."""
    executor_migration_url: str | None = None
    """Optional HTTPS origin to which connected executors should authenticate and migrate."""

    # Native desktop automation.
    gui_niri_native_keyboard_enabled: bool = False
    """Allow trusted local Niri Wayland-socket keyboard input using optional wtype (no Portal prompt)."""
    gui_niri_native_pointer_enabled: bool = False
    """Allow explicitly trusted Niri native pointer input using optional wdotool (no Portal prompt)."""

    # Agent capability bridge.
    agent_bridge_enabled: bool = True
    """Enable agent capability bridge tools."""
    agent_mcp_probe_timeout_s: _PositiveInt = 5
    """Agent MCP server probe timeout in seconds."""
    agent_mcp_call_timeout_s: _PositiveInt = 60
    """Agent MCP tool-call timeout in seconds."""

    # Tool executables.
    shell_executable: str = Field(default_factory=default_shell)
    """Shell executable for bounded and persistent POSIX sessions."""
    tmux_bin: str = "tmux"
    """tmux executable required for persistent shells on POSIX systems."""
    rg_bin: str = "rg"
    """ripgrep executable."""
    git_bin: str = "git"
    """Git executable used for patch validation and application."""
    python_bin: str = Field(default_factory=default_python)
    """Python executable for user commands."""

    @property
    def audit_log_path(self) -> Path:
        """Path to the JSONL audit log, derived from state_dir."""
        return StateLayout(self.state_dir).audit_log_path

    @property
    def audit_payload_dir(self) -> Path:
        """Private content-addressed audit payload directory."""
        return StateLayout(self.state_dir).audit_payload_dir

    @property
    def agent_config_dir(self) -> Path:
        """Declarative Agent Bridge configuration directory."""
        return app_paths().agent_config_dir

    @property
    def agent_auth_dir(self) -> Path:
        """Private Agent Bridge credential directory, derived from state_dir."""
        return StateLayout(self.state_dir).agent_auth_dir

    @property
    def config_dir(self) -> Path:
        """Platform-native Workgate configuration namespace."""
        return app_paths().config_dir

    @property
    def runtime_dir(self) -> Path:
        """Private safely disposable Workgate runtime namespace."""
        return app_paths().runtime_dir

    @property
    def resolved_base_url(self) -> str:
        """Configured base_url, or a local HTTP URL derived from host and port."""
        if self.base_url:
            return self.base_url.rstrip("/")
        host = self.host
        if host in {"", "0.0.0.0", "::"}:
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}"

    @field_validator(
        "default_workdir",
        "state_dir",
        "data_dir",
        mode="before",
    )
    @classmethod
    def expand_path(cls, value: str | Path) -> Path:
        """Expand user and environment variables for path settings before validation."""
        expanded = os.path.expandvars(os.path.expanduser(str(value)))
        return Path(os.path.abspath(expanded))

    @field_validator("ui_path", mode="before")
    @classmethod
    def validate_ui_path(cls, value: str) -> str:
        """Reject root, traversal, and service-reserved WebUI paths."""
        return normalize_ui_path(value)

    @field_validator("executor_migration_url", mode="before")
    @classmethod
    def validate_executor_migration_url(cls, value: Any) -> str | None:
        """Validate and normalize an explicit HTTPS migration origin."""
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError("executor_migration_url must be a string")
        from workgate_protocol.protocol.endpoint_migration import https_origin

        return https_origin(value)

    @field_validator(
        "subprocess_env_blocklist",
        "subprocess_env_blocked_prefixes",
        mode="before",
    )
    @classmethod
    def normalize_subprocess_env_filters(cls, value: Any) -> list[str]:
        """Normalize comma-separated or list environment filter entries."""
        if value is None or value == "":
            return []
        entries = value.split(",") if isinstance(value, str) else value
        if not isinstance(entries, list | tuple):
            raise ValueError(
                "subprocess environment filters must be a list or comma-separated string"
            )
        normalized: list[str] = []
        for entry in entries:
            name = str(entry).strip()
            if not name:
                continue
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(
                    "subprocess environment filter entries must be environment variable names or prefixes"
                )
            if name not in normalized:
                normalized.append(name)
        return normalized

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        """Normalize supported log levels before Literal validation."""
        return str(value).strip().lower()

    @model_validator(mode="after")
    def validate_limit_relationships(self) -> Settings:
        """Keep related runtime limits internally consistent."""
        if self.run_shell_max_timeout_s < self.run_shell_default_timeout_s:
            raise ValueError(
                "run_shell_max_timeout_s must be greater than or equal to "
                "run_shell_default_timeout_s"
            )
        if self.file_download_max_ttl_s < self.file_download_default_ttl_s:
            raise ValueError(
                "file_download_max_ttl_s must be greater than or equal to "
                "file_download_default_ttl_s"
            )
        if self.audit_inline_value_bytes > self.max_audit_payload_bytes:
            raise ValueError(
                "audit_inline_value_bytes must not exceed max_audit_payload_bytes"
            )
        if self.max_audit_payload_bytes > self.max_audit_payload_store_bytes:
            raise ValueError(
                "max_audit_payload_bytes must not exceed max_audit_payload_store_bytes"
            )
        if (
            self.max_transfer_payload_bytes
            > self.max_transfer_payload_store_bytes
        ):
            raise ValueError(
                "max_transfer_payload_bytes must not exceed "
                "max_transfer_payload_store_bytes"
            )
        return self


def _selected_setting_names(
    setting_names: Collection[str] | None,
) -> frozenset[str]:
    """Return validated Settings names selected for one process role."""
    fields = frozenset(Settings.model_fields)
    if setting_names is None:
        return fields
    selected = frozenset(setting_names)
    unknown = selected - fields
    if unknown:
        raise ValueError(f"Unknown Settings names: {sorted(unknown)}")
    return selected


def _default_setting_values() -> dict[str, Any]:
    """Materialize every default so BaseSettings cannot import foreign env fields."""
    return {
        name: field.get_default(call_default_factory=True)
        for name, field in Settings.model_fields.items()
    }


@dataclass(frozen=True)
class LoadedConfigFile:
    """The file version parsed into a Child's runtime Settings."""

    path: Path | None
    digest: str | None
    names: frozenset[str]


def _parse_config_mapping(
    content: bytes, path: Path | None = None
) -> dict[str, Any]:
    """Parse a flat Settings mapping without exposing YAML source excerpts."""
    location = f": {path}" if path is not None else ""
    try:
        loaded = yaml.safe_load(content.decode("utf-8"))
    except UnicodeError:
        raise ValueError(f"Invalid UTF-8 configuration{location}") from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        position = (
            f" (line {mark.line + 1}, column {mark.column + 1})"
            if mark is not None
            else ""
        )
        raise ValueError(
            f"Invalid YAML configuration{location}{position}"
        ) from None
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Config file must contain a mapping{location}")
    if not all(isinstance(key, str) for key in loaded):
        raise ValueError(f"Config keys must be strings{location}")
    unknown = loaded.keys() - Settings.model_fields.keys()
    if unknown:
        raise ValueError(
            f"Unknown config settings{location}: {sorted(unknown)}"
        )
    return loaded


def read_config_file(
    path: str | Path | None,
    *,
    setting_names: Collection[str] | None = None,
    source_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Read optional YAML configuration values for one role-owned field set."""
    if not path:
        return {}
    config_path = Path(path).expanduser()
    loaded = _parse_config_mapping(
        source_bytes if source_bytes is not None else config_path.read_bytes(),
        config_path,
    )
    selected = _selected_setting_names(setting_names)
    loaded = {name: value for name, value in loaded.items() if name in selected}
    for name in _CONFIG_PATH_FIELDS.intersection(loaded):
        value = loaded[name]
        if value is None:
            continue
        expanded = os.path.expandvars(os.path.expanduser(str(value)))
        if not Path(expanded).is_absolute():
            raise ValueError(
                f"Config setting {name} must be an absolute path after "
                f"user/environment expansion: {value!r}"
            )
    return loaded


def env_overrides(
    setting_names: Collection[str] | None = None,
) -> dict[str, Any]:
    """Return explicitly present environment values for one role-owned field set."""
    selected = _selected_setting_names(setting_names)
    present = {
        name: field_name
        for field_name in selected
        if (name := f"{ENV_PREFIX}{field_name.upper()}") in os.environ
    }
    if not present:
        return {}
    values = _default_setting_values()
    for env_name, field_name in present.items():
        values[field_name] = os.environ[env_name]
    parsed = Settings(**values)
    return {
        field_name: getattr(parsed, field_name)
        for field_name in present.values()
    }


def initialize_runtime_directories(settings: Settings) -> None:
    """Create the filesystem roots required by a configured runtime."""
    ensure_private_directory(settings.state_dir)
    ensure_private_directory(settings.audit_log_path.parent)


def load_settings(
    config_path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
    *,
    setting_names: Collection[str] | None = None,
    default_config_path: str | Path | None = None,
    default_overrides: Mapping[str, Any] | None = None,
    on_file_read: Callable[[LoadedConfigFile], None] | None = None,
) -> Settings:
    """Load settings without mutating the runtime filesystem.

    When ``setting_names`` is provided, YAML/environment values owned by another
    process role are not imported into this process. Unselected fields retain
    model defaults.
    """
    selected = _selected_setting_names(setting_names)
    selected_config: str | Path | None = config_path
    if selected_config is None:
        selected_config = os.getenv("WORKGATE_CONFIG")
    if selected_config is None:
        default_config = (
            Path(default_config_path).expanduser()
            if default_config_path is not None
            else app_paths().config_file
        )
        selected_config = default_config if default_config.is_file() else None

    values = _default_setting_values()
    if default_overrides:
        foreign_defaults = frozenset(default_overrides) - selected
        if foreign_defaults:
            raise ValueError(
                "Settings role defaults are not owned by this role: "
                f"{sorted(foreign_defaults)}"
            )
        values.update(default_overrides)
    path = (
        Path(selected_config).expanduser().absolute()
        if selected_config is not None
        else None
    )
    content = path.read_bytes() if path is not None else None
    file_values = read_config_file(
        path, setting_names=selected, source_bytes=content
    )
    values.update(file_values)
    values.update(env_overrides(selected))
    if overrides:
        foreign = frozenset(overrides) - selected
        if foreign:
            raise ValueError(
                f"Settings overrides are not owned by this role: {sorted(foreign)}"
            )
        values.update(overrides)
    settings = Settings(**values)
    if on_file_read is not None:
        on_file_read(
            LoadedConfigFile(
                path,
                hashlib.sha256(content).hexdigest()
                if content is not None
                else None,
                frozenset(file_values),
            )
        )
    return settings


_configured_settings: Settings | None = None


def get_settings() -> Settings:
    """Return cached settings, optionally primed by configure_settings. If no settings are cached, a new one is loaded from load_settings without any CLI overrides."""
    global _configured_settings
    if _configured_settings is None:
        _configured_settings = load_settings()
    return _configured_settings


def configure_settings(settings: Settings) -> None:
    """Install a fully resolved Settings object for subsequent get_settings calls."""
    global _configured_settings
    _configured_settings = settings


def clear_settings_cache() -> None:
    """Clear cached settings. Intended for tests and CLI reconfiguration."""
    global _configured_settings
    _configured_settings = None
