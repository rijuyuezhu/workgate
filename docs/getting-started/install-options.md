# Install & Deployment Options

This page is the single source of truth for choosing a Workgate deployment layout, selecting a release channel, installing on Linux or Windows, running from source, and managing native services.

## Choose a deployment layout

| Setup | Roles | Guide |
| :--- | :--- | :--- |
| **One computer** | **Colocate** (Control + Executor together) | [Quickstart](quickstart.md) |
| **Several computers (LAN/tailnet)** | **Control** on one host; **Executor** on each workspace host | Install below, then [Executors](../guides/executors.md) |
| **Cloud clients (ChatGPT / Gemini)** | **Control** behind public HTTPS; **Executors** on your computers | [VPS & HTTPS](vps.md) |

## Release channels

| Channel | Source | Recommended for |
| :--- | :--- | :--- |
| **Stable** (`--stable` / `-Stable`) | Newest non-prerelease GitHub Release | Production (`v5.0.0+`) |
| **Latest** (`--latest` / `-Latest`) | Newest GitHub Release (including alpha/beta/RC) | Trying new features |
| **Pinned** (`vTAG FULL_SHA`) | Exact tag + full commit SHA | Repeatable deployments |
| **Dev** | Local Git checkout (`main`) | Contributing and local testing |

All release installers resolve the tag to a full commit SHA and verify the checkout before installing.

## Install a managed service

=== "Linux (sh)"

    Install **Colocate** (replace `--stable` with `--latest` for prereleases):

    ```sh
    curl -fsSL https://raw.githubusercontent.com/rijuyuezhu/workgate/main/deploy/source/bootstrap.sh | sh -s -- --stable --role colocate --name workstation
    ```

    For other roles, swap the flags after `--stable` / `--latest`:

    - **Control**: `--role control --base-url https://control.example.com`
    - **Executor**: `--role executor --control-url https://control.example.com --name workstation`

    To pin an exact release tag and commit SHA:

    ```sh
    curl -fsSL https://raw.githubusercontent.com/rijuyuezhu/workgate/FULL_COMMIT_SHA/deploy/source/bootstrap.sh | sh -s -- vRELEASE FULL_COMMIT_SHA --role colocate --name workstation
    ```

=== "Windows PowerShell"

    Install **Colocate** (replace `-Stable` with `-Latest` for prereleases):

    ```powershell
    & ([scriptblock]::Create((Invoke-RestMethod 'https://raw.githubusercontent.com/rijuyuezhu/workgate/main/deploy/source/bootstrap.ps1'))) -Role colocate -Stable -Name workstation
    ```

    For other roles:

    - **Control**: `-Role control -Stable -BaseUrl 'https://control.example.com'`
    - **Executor**: `-Role executor -Stable -ControlUrl 'https://control.example.com' -Name workstation`
    - **Pinned**: download `bootstrap.ps1` from `FULL_COMMIT_SHA` and pass `-Tag vRELEASE -Commit FULL_COMMIT_SHA`

    Windows ARM64 automatically consumes the native dependency wheel attached to the selected release.

After installation, approve new Executors in the Control WebUI (`/ui`), then follow [Connect a client](clients.md).

## Manage native services

Managed installations register native user services (systemd on Linux, launchd on macOS, Task Scheduler on Windows). Use the role subcommand (`control`, `executor`, or `colocate`):

```sh
workgate control status-service
workgate control restart-service
workgate control stop-service
workgate control start-service
```

Already running Workgate? Follow the [source upgrade and rollback guide](https://github.com/rijuyuezhu/workgate/blob/main/deploy/source/README.md) rather than rerunning the first-time bootstrapper.

## Run from a development checkout

Dev checkouts run directly from source without replacing an existing managed service:

```sh
git clone https://github.com/rijuyuezhu/workgate.git
cd workgate
uv sync --locked
uv run workgate control init-config
uv run workgate colocate
```

To pair a local dev Executor manually against a dev Control:

1. Run `uv run workgate control` in one terminal.
2. Run `uv run workgate executor connect http://127.0.0.1:8765 --name local` in another.
3. Approve the device at `http://127.0.0.1:8765/ui` using the admin PIN from your Control config.

For contributor workflows and tests, see [Development](../development.md).
