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
    L2A["L2 Control & Web<br/>control · ui"]
    L2B["L2 Executor Runtime<br/>executor"]
    L2C["L2 Hosted Chat<br/>hosted_chat"]
    L1["L1 Shared Services & Mechanisms<br/>config · oauth · audit · jobs · agent_bridge · tools · supervisor"]
    L0["L0 Core Primitives (Zero Business Logic)<br/>protocol · schemas · errors · platform · persistence · app_paths · version · build_info · utils"]

    L3 --> L2A
    L3 --> L2B
    L3 --> L2C
    L2A --> L1
    L2B --> L1
    L2C --> L1
    L1 --> L0
```

## Layer & Package Map

| Layer | Packages / Modules | Responsibility |
| :--- | :--- | :--- |
| **L3 — Entrypoints** | `main`, `cli`, `colocate` | CLI argument parsing, role dispatch, and colocate process composition. |
| **L2 — Runtimes** | `control`, `ui`, `executor`, `hosted_chat` | Role-specific servers, HTTP/WS adapters, WebUI routes, Executor agent, and Hosted Chat backend. Runtimes must not import each other's internals. |
| **L1 — Shared Services** | `config`, `oauth`, `audit`, `jobs`, `agent_bridge`, `tools`, `supervisor` | Cross-cutting domain services shared by one or more runtimes. |
| **L0 — Core Primitives** | `protocol`, `schemas`, `errors`, `platform`, `persistence`, `app_paths`, `version`, `build_info`, `utils` | Wire types, Pydantic/typed schemas, OS abstractions, SQLite/file primitives, paths, and stateless helpers. |

### Runtime Subpackage Hierarchy

The three large L2 runtimes decompose into domain subpackages:

| Runtime | Subpackages | Scope |
| :--- | :--- | :--- |
| `control` | `http/` (`hosted_chat/`), `mcp/`, `hosted_chat/`, `transfers/` | REST & MCP transport adapters, Hosted Chat orchestration/routes, and download/payload/transfer coordination. |
| `executor` | `fs/`, `shell/`, `transfers/`, `source/`, `gui/`, `jobs/`, `patch/`, `search/`, `terminal/`, `tool_session/` | Scoped local filesystem, shell execution, cross-executor transfers, source updates/migration, GUI, and session runtime. |
| `hosted_chat` | `graph/`, `generations/`, `agents/`, `storage/`, `tools/`, `providers/`, `provider_plugins/`, `memory/`, `events/`, `schedules/`, `attachments/`, `actions/`, `skills/`, `web/`, `context/`, `subagents/`, `approvals/` | LLM provider integration, persistent memory, event/schedule loops, attachments, actions, skills, web research, context compaction, subagents, and approvals. |

## Automated Enforcement & Active Debt

`tests/repo/test_architecture.py` enforces:

1. **Complete layer classification**: Every top-level package/module across `src/workgate/` and `packages/workgate-*/src/workgate/` must be assigned to `L0`–`L3`.
2. **Downward-only layer flow**: No lower layer may import from a higher layer.
3. **Zero module cycles & ratcheted package acyclicity**: File-level imports are strictly acyclic; top-level package 2-cycles are ratcheted down toward zero.
4. **Role isolation**: `control` and `cli` remain importable without `executor` or native terminal/GUI dependencies, and `workgate-control` lazily loads optional `workgate-hosted-chat`.
5. **`uv` workspace package boundaries**: Enforces zero cross-package violations across the five physical PEP 420 distribution packages (`workgate-core`, `workgate-executor`, `workgate-hosted-chat`, `workgate-control`, `workgate`).
6. **Subpackage 2-cycle ratchet**: Prevents new mutual cycles between subpackages inside `control`, `executor`, and `hosted_chat`.

### Physical `uv` Workspace Layout

Workgate is organized as a five-package PEP 420 implicit-namespace (`workgate.*`) `uv` workspace with zero boundary violations:

| Distribution Package | Workspace Path | Included Modules | Internal Dependencies |
| :--- | :--- | :--- | :--- |
| `workgate-core` | `packages/workgate-core` | All L0 + L1 packages (`protocol`..`utils`, `config`..`tools`, `version`, `build_info`) | *(none)* |
| `workgate-executor` | `packages/workgate-executor` | `executor` | `workgate-core` |
| `workgate-hosted-chat` | `packages/workgate-hosted-chat` | `hosted_chat` | `workgate-core` |
| `workgate-control` | `packages/workgate-control` | `control`, `ui` | `workgate-core`, `workgate-hosted-chat` (optional extra) |
| `workgate` (meta / CLI) | `.` (root) | `main`, `cli`, `colocate` | `workgate-core`, `workgate-control`, `workgate-executor` |

### Current Architecture Status

- **Upward layer edges**: **0**
- **Top-level package 2-cycles**: **0**
- **File-level import cycles**: **0**
- **`uv` workspace boundary violations**: **0**
