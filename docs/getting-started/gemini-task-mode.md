# Connect Gemini Task Mode

Connect Google Gemini Task mode to your Workgate Control service over HTTPS so Gemini can run commands, edit files, and inspect workspaces on your paired Executors with OAuth 2.1 authorization.

## Prerequisites

- A reachable HTTPS URL for your Workgate Control service (for example, `https://workgate.example.com`).
- OAuth mode enabled on Control (`auth_mode: oauth` with `public_url` set to your HTTPS origin).
- At least one online Executor paired to Control.

## 1. Verify OAuth Discovery

Confirm that your Control service publishes Protected Resource Metadata and OAuth Authorization Server Metadata:

```bash
curl -sS https://workgate.example.com/.well-known/oauth-protected-resource | head -c 400
curl -sS https://workgate.example.com/.well-known/oauth-authorization-server | head -c 400
```

Workgate accepts both the root resource URL (`https://workgate.example.com`) and the `/mcp` endpoint (`https://workgate.example.com/mcp`) as valid OAuth resource audiences, and issues rotating persistent refresh grants (`oauth-refresh-grants.json`) with RFC 7009 `/oauth/revoke` support.

## 2. Add Workgate as an MCP Connector in Gemini

1. Open Gemini settings and add a custom MCP server using your Control MCP endpoint:
   `https://workgate.example.com/mcp`
2. Complete the OAuth browser consent flow when prompted.
3. Grant the scopes needed for your workflow (`shell:read`, `shell:write`, `shell:execute`, `audit:read`).

## 3. Start Working

In Gemini Task mode, reference Workgate and specify the target Executor and working directory. Workgate binds each execution session to the chosen Executor, enforces scope and machine permission ceilings, and records all actions in the Control audit log.

## Revoking Access

Revoke tokens at any time from the Workgate Control UI or via `POST /oauth/revoke`. Revoking a refresh grant invalidates the entire token family immediately.
