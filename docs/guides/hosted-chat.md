# Hosted Chat & Unified Remote Workspace

Workgate's Hosted Chat pairs an integrated browser chat workspace with your Control service and paired Executors. All conversation state, credentials, permissions, and audit records stay on your own Control host.

## Enabling Hosted Chat

Hosted Chat is served under your Control UI prefix (for example, `/ui/chat/`). Control operators can explicitly enable or disable it via `hosted_chat_enabled` in Control configuration.

## Channels & Virtual Model Routing

- Configure physical provider channels (OpenAI, Anthropic, Gemini, DeepSeek, OpenAI-compatible) with per-model context window metadata and bounded `models.dev` fallback discovery.
- Create **virtual channels** to route logical model names across a DAG of physical or nested virtual channels using `priority`, `round_robin`, `weighted_round_robin`, `least_connections`, or `least_latency` strategies with bounded LRU session affinity and automatic failover on rate limits or transient outages.

## Agents, Permissions & Scopes

- **Layered machine permissions**: Global, project, and conversation ceilings combine with per-agent policies. Agents can set `machine_default_permission: "inherit"` to follow live global permission changes automatically.
- **Draft permissions**: New conversations can atomically persist `draftMachinePermissions` on creation.
- **Interactive defaults**: `ask_user_question` is enabled by default for interactive foreground turns and foreground graph members while disabled for detached subagents, wakeups, and event deliveries.
- **Tool safety**: Invalid or unavailable target Executors are classified as `MachineTargetUnavailable` before dispatch without leaking sensitive details.

## Context, Compaction & Prompt Cache

- **Prompt cache preservation**: Progressive context fading is disabled and automatic Memory/Skill prompt fragments are frozen per conversation scope (`webui_prompt_snapshots`), invalidating immediately on content-policy changes or explicit opt-outs.
- **Compaction**: Triggers at 85% context occupancy by default, retries incomplete summaries, and blocks on persistent failure (`CompactionFailed`).
- **Usage accounting**: Confirmed cumulative conversation token consumption (`recordedUsage`) is tracked independently of the current context window across foreground turns and compaction summaries, with missing-vs-zero cache telemetry preserved.

## Conversations, Memory & Productivity

- **Lexical memory retrieval**: NFKC/casefold normalization, CJK bigrams/trigrams, identifier/version boundaries, and IDF ranking under live content filters.
- **Single-turn deletion**: Delete an individual turn with branch splicing and automatic summary invalidation.
- **Bookmarks & auto-titles**: Per-owner message bookmarks (`GET/POST/DELETE /api/ui/chat/message-bookmarks`) and automatic conversation title generation (`off`, `once`, `every`) with CAS updates.
- **Cancellable `sleep` tool**: Agents can pause between checks without holding shell processes open.

## Automation: Scheduled Chats & Goals

- **Scheduled chats**: Support cron, interval, and `continuous` cadences (completion-relative delay with a 5-minute error floor) without a fixed per-user quota. Schedules with explicit owner-authorized `executionScopes` run with full tool permission parity under the owner's scope ceiling; schedules without `executionScopes` remain model-only.
- **Chat goals**: Active logical tasks can continue immediately inside the running generation actor with progress signature checks and automatic pause after repeated unchanged text-only boundaries.

## Unified Remote Workspace & Adaptive Desktop Streaming

- The `/control/workspace` view unifies Executor selection, file browsing and editing, terminal interaction, background jobs, remote desktop viewing, and operational views (`sessions`, `remotes`, `audit`) inside the workspace UI while preserving direct links to Workgate Control.
- Desktop streaming uses a 5-level adaptive `FrameProfile` ladder and ACK-driven delivery pacing (`AdaptivePacer`) within the 128 KiB per-frame wire bound.
