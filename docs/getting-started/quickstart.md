# Quickstart

Get Workgate running on one computer and make your first MCP tool call.

## 1. Install Colocate

On **Linux**, install **Colocate** (Control + Executor together) from the latest stable release:

```sh
curl -fsSL https://raw.githubusercontent.com/rijuyuezhu/workgate/main/deploy/source/bootstrap.sh | sh -s -- --stable --role colocate --name workstation
```

The installer sets up a managed user service and guides you through approving the local Executor in the WebUI. For Windows PowerShell, prerelease channels, or multi-machine installs, see [Install & deployment options](install-options.md).

## 2. Connect your client

- **WebUI**: `http://127.0.0.1:8765/ui`
- **Local MCP endpoint**: `http://127.0.0.1:8765/mcp`

For cloud-hosted clients (ChatGPT, Gemini Task mode) or remote machines, publish Control over HTTPS with [VPS & HTTPS](vps.md), then follow [Connect a client](clients.md).

## 3. Try it

Ask your client:

> Use Workgate to start a session in my project directory, show the Git status, and summarize the project.

Next: [Common workflows](../guides/common-workflows.md) · [Add another Executor](../guides/executors.md) · [WebUI](../guides/webui.md).
