# Architecture

This page is the single source of truth for Workgate's system topology, module boundaries, and dependency rules. Every architectural invariant documented here is enforced automatically in `tests/repo/test_architecture.py`.

## Runtime Topology

Workgate separates **Control** (state, authentication, MCP endpoint, WebUI, and optional Hosted Chat) from **Executors** (machine-local execution agents running on Linux, macOS, and Windows).

```mermaid
graph LR
    MCP["MCP Clients (ChatGPT / Gemini / IDE / CLI)"] -->|HTTPS / Streamable MCP + OAuth| Control
    Browser["Web Browser"] -->|HTTPS / WebSocket| Control
    subgraph ControlHost["Control Host (or Colocate)"]
        Control["Control Runtime (control / ui)"]
        Chat["Hosted Chat (optional, hosted_chat)"]
        State[("SQLite State & Audit")]
        Control <--> State
        Control <--> Chat
    end
    ExecLinux["Executor (Linux)"] -->|Outbound WSS| Control
    ExecWin["Executor (Windows)"] -->|Outbound WSS| Control
    ExecMac["Executor (macOS)"] -->|Outbound WSS| Control
```

- **Control** owns durable tasks, sessions, audit logs, OAuth/token issuance, the human WebUI, and the optional Hosted Chat runtime. It never executes workspace shell/GUI operations directly.
- **Executors** connect outbound over authenticated WebSocket to Control and expose scoped local capabilities (`sessions.v1`, `browser.v1`, `gui.v1`, `endpoint-migration.v1`).
- **Colocate** is a convenience launcher that runs one Control process and one local Executor process together on a single host.

## MALH Design Principles

Workgate organizes `src/workgate/` according to **MALH**:

- **Modular**: Each package has a single, cohesive responsibility and a narrow public boundary.
- **Acyclic**: Both the module-level import graph and the top-level package dependency graph must be DAGs (zero cycles).
- **Layered**: Packages are assigned to strict layers (`L0`–`L3`); dependencies only flow downward (`L3 → L2 → L1 → L0`), never upward.
- **Hierarchical**: Broad runtimes (`control`, `executor`, `hosted_chat`) decompose into self-contained subpackages rather than leaking internals across peers.

```mermaid
graph TD
    L3["L3 Entrypoints & Composition Root<br/>cli · colocate · main"]
    L2C["L2 Hosted Chat Plugin<br/>hosted_chat (via ControlPlugin SPI)"]
    L2A["L2 Control & Web<br/>control · ui · oauth"]
    L2B["L2 Executor Runtime<br/>executor (Python) / crates/workgate-executor (Rust)"]
    L1["L1 Shared Services & Mechanisms<br/>config · audit · jobs · agent_bridge · tools · supervisor"]
    L0["L0 Core & Wire Protocol<br/>protocol · schemas · errors · platform · persistence · app_paths · version · build_info · utils"]

    L3 --> L2A
    L3 --> L2B
    L3 --> L2C
    L2C --> L2A
    L2A --> L1
    L2B --> L1
    L2C --> L1
    L1 --> L0
```

## Layer & Package Map

| Layer | Packages / Modules | Responsibility |
| :--- | :--- | :--- |
| **L3 — Entrypoints** | `main`, `cli`, `colocate` | CLI argument parsing, role dispatch, and colocate process composition. |
| **L2 — Runtimes** | `control`, `ui`, `oauth`, `executor`, `hosted_chat` | Role-specific servers, HTTP/WS adapters, OAuth server, WebUI routes, Executor agent, and optional Hosted Chat plugin (`ControlPlugin` SPI). |
| **L1 — Shared Services** | `config`, `audit`, `jobs`, `agent_bridge`, `tools`, `supervisor` | Cross-cutting domain services shared by one or more runtimes. |
| **L0 — Core & Protocol** | `protocol`, `schemas`, `errors`, `platform`, `persistence`, `app_paths`, `version`, `build_info`, `utils` | Zero-runtime Pydantic wire models (`workgate-protocol`), OS abstractions, `FileStateStore` & WAL-mode `SqliteStateStore`, paths, and stateless helpers. |

### Runtime Subpackage Hierarchy

The three large L2 runtimes decompose into domain subpackages:

| Runtime | Subpackages | Scope |
| :--- | :--- | :--- |
| `control` | `http/`, `mcp/`, `transfers/`, `plugins` | REST & MCP transport adapters, download/payload/transfer coordination, and `ControlPlugin` (`workgate.control_plugins` entry point) lifecycle/route mounting. |
| `executor` | `fs/`, `shell/`, `transfers/`, `source/`, `gui/`, `jobs/`, `patch/`, `search/`, `terminal/`, `tool_session/` | Scoped local filesystem, shell execution, cross-executor transfers, source updates/migration, GUI, and session runtime. |
| `hosted_chat` | `control_host/`, `http/`, `graph/`, `generations/`, `agents/`, `storage/`, `tools/`, `providers/`, `provider_plugins/`, `memory/`, `events/`, `schedules/`, `attachments/`, `actions/`, `skills/`, `web/`, `context/`, `subagents/`, `approvals/` | `HostedChatControlPlugin`, LLM provider integration, persistent memory, event/schedule loops, attachments, actions, skills, web research, context compaction, subagents, and approvals. |

## Control Plugin SPI & Persistence

- **`ControlPlugin` SPI** (`workgate_control.control.plugins`): `ControlRuntime` discovers optional plugins via the `workgate.control_plugins` entry-point group. `workgate-hosted-chat` registers `HostedChatControlPlugin` and depends on `workgate-control`; `workgate-control` has zero imports or dependency edges back to `workgate-hosted-chat`.
- **Unified WAL SQLite Persistence** (`workgate_core.persistence.sqlite_store`): `SqliteStateStore` implements the `StateStore` protocol in WAL mode (`synchronous=FULL`, `BEGIN IMMEDIATE` + nested `SAVEPOINT` ACID transactions, versioned `schema_migrations`, and idempotent `migrate_from_file_store()` with `.pre-sqlite-backup`). Controlled via `state_backend = "file" | "sqlite"` (`--state-backend` / `WORKGATE_STATE_BACKEND`).
- **Native Single-Binary Rust Executor** (`crates/workgate-executor/`): Standalone Rust implementation of Executor Protocol v1 (`hello`, `validate`, `heartbeat`, `poll`, `result`, device-code `pair`, sessions, filesystem/search/tree tools, tracked background jobs, and cross-platform `portable-pty` persistent shells), verified against Python Control in `tests/executor/test_rust_executor_interop.py` and `.github/workflows/rust-executor.yml`.

## Automated Enforcement & Active Debt

`tests/repo/test_architecture.py` enforces:

1. **Complete layer classification**: Every top-level package/module across `src/workgate/` and `packages/workgate-*/src/workgate_*/` must be assigned to `L0`–`L3`.
2. **Downward-only layer flow**: No lower layer may import from a higher layer.
3. **Zero module cycles & ratcheted package acyclicity**: File-level imports are strictly acyclic; top-level package 2-cycles are ratcheted down toward zero.
4. **Role & plugin isolation**: `control` and `cli` remain importable without `executor` or native terminal/GUI dependencies, and `workgate-control` has zero dependency on `workgate-hosted-chat`.
5. **`uv` workspace package boundaries**: Enforces zero cross-package violations across the six explicit regular Python distribution packages (`workgate_protocol`, `workgate_core`, `workgate_control`, `workgate_executor`, `workgate_chat`, and `workgate`, with zero PEP 420 implicit namespaces).
6. **Subpackage 2-cycle ratchet**: Prevents new mutual cycles between subpackages inside `control`, `executor`, and `hosted_chat`.
7. **Wire protocol JSON Schema contract**: `scripts/generation/export-protocol-schemas.py` and `tests/contracts/test_protocol_schema_export.py` enforce deterministic JSON Schema export for all 30 Pydantic wire models in `workgate-protocol`.

### Physical Workspace Layout

Workgate is organized as a six-package Python `uv` workspace plus the native Rust Executor crate:

| Package / Crate | Workspace Path | Top-Level Import | Included Modules | Internal Dependencies |
| :--- | :--- | :--- | :--- | :--- |
| `workgate-protocol` | `packages/workgate-protocol` | `workgate_protocol` | `protocol`, `schemas`, `errors` (depends only on `pydantic`) | *(none)* |
| `workgate-core` | `packages/workgate-core` | `workgate_core` | L0 + L1 shared primitives & services (`persistence`, `config`, `audit`, `jobs`, `tools`, `agent_bridge`, `platform`, `utils`, ...) | `workgate-protocol` |
| `workgate-control` | `packages/workgate-control` | `workgate_control` | `control`, `ui`, `oauth` | `workgate-protocol`, `workgate-core` |
| `workgate-executor` | `packages/workgate-executor` | `workgate_executor` | `executor` (Python runtime) | `workgate-protocol`, `workgate-core` |
| `workgate-hosted-chat` | `packages/workgate-hosted-chat` | `workgate_chat` | `hosted_chat` (`ControlPlugin` entry point) | `workgate-protocol`, `workgate-core`, `workgate-control` |
| `workgate` (meta / CLI) | `.` (root) | `workgate` | `main`, `cli`, `colocate` | `workgate-protocol`, `workgate-core`, `workgate-control`, `workgate-executor` |
| `workgate-executor` (Rust) | `crates/workgate-executor` | *(binary)* | Native single-binary Rust Executor (protocol v1) | *(wire protocol only)* |

### Current Architecture Status

- **Upward layer edges**: **0**
- **Top-level package 2-cycles**: **0**
- **File-level import cycles**: **0**
- **`uv` workspace boundary violations**: **0**
