# Connect a Client

Workgate exposes a **Streamable HTTP** MCP endpoint at `/mcp` and supports OAuth 2.1 with dynamic discovery.

- **Same computer as Control**: `http://127.0.0.1:8765/mcp`
- **Remote or cloud-hosted clients**: `https://control.example.com/mcp` (requires [VPS & HTTPS](vps.md))

## ChatGPT

1. Ensure Control is reachable over **public HTTPS** (`https://control.example.com/mcp`).
2. In ChatGPT MCP connector settings, add your `/mcp` URL.
3. Complete the OAuth sign-in and owner approval flow when prompted.

## Gemini Task Mode

Workgate supports Google Gemini Task mode over HTTPS with OAuth 2.1 (`auth_mode: oauth` and `public_url` set to your HTTPS origin).

1. **Verify OAuth discovery** on your Control host:

   ```sh
   curl -sS https://control.example.com/.well-known/oauth-protected-resource | head -c 400
   curl -sS https://control.example.com/.well-known/oauth-authorization-server | head -c 400
   ```

   Workgate accepts both the root origin (`https://control.example.com`) and `/mcp` as valid OAuth resource audiences, and issues rotating persistent refresh grants (`oauth-refresh-grants.json`) with RFC 7009 `/oauth/revoke` support.

2. **Add the custom MCP server** in Gemini settings using `https://control.example.com/mcp`, complete the OAuth consent flow, and grant the scopes you need (`shell:read`, `shell:write`, `shell:execute`, `audit:read`).
3. **Revoke access** anytime from the Control WebUI or via `POST /oauth/revoke` (revoking a refresh grant invalidates the entire token family immediately).

## Other Streamable HTTP MCP clients

Enter your Control `/mcp` URL in your client's MCP server configuration and complete OAuth sign-in when prompted.

## Local stdio clients

For clients that require a local stdio subprocess (Control-only interface; use HTTP for Executor workspace operations):

```json
{
  "mcpServers": {
    "workgate": {
      "command": "workgate",
      "args": ["control", "--mode", "stdio", "--auth-mode", "none"]
    }
  }
}
```

## Verify the connection

Ask your client:

> Use Workgate to start a session in my project directory and inspect the Git status.

If authorization or connectivity fails, see [Troubleshooting](../troubleshooting.md).
