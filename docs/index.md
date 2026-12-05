# Workgate

Connect ChatGPT, Gemini, or any MCP client to workspaces on your own computers: inspect and edit files, run commands and tests, manage Git, and operate long-running tasks safely.

Workgate has two roles: **Control** serves the MCP endpoint, OAuth, WebUI, and optional Hosted Chat; **Executors** run on your workspace machines and connect outbound to Control. Start with both on one machine (**Colocate**), then add more Executors whenever you need them.

## Start here

1. **[Quickstart](getting-started/quickstart.md)** — install Colocate and run your first tool call in 2 minutes.
2. **[Connect a client](getting-started/clients.md)** — connect ChatGPT, Gemini Task mode, or a local MCP client.
3. **[Install & deployment options](getting-started/install-options.md)** — choose channels, multi-machine layouts, or manage native services.
4. **[Architecture](architecture.md)** — system topology and MALH module boundaries.

## Guides & Reference

- **Daily use**: [Common workflows](guides/common-workflows.md) · [WebUI](guides/webui.md) · [Hosted Chat](guides/hosted-chat.md) · [Executors](guides/executors.md) · [Skills & MCP integrations](guides/agent-bridge.md)
- **Operations**: [VPS & HTTPS](getting-started/vps.md) · [Audit log](guides/audit-log.md) · [Security](security.md) · [Troubleshooting](troubleshooting.md)
- **Reference (auto-generated)**: [CLI](reference/cli.md) · [Configuration](reference/configuration.md) · [Tools](reference/tools.md)

!!! warning "Permissions"
    Executors run with the permissions of their OS account. Review [Security](security.md) before granting workspace access.
