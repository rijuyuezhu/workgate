//! CLI entrypoint for the Workgate native Rust executor.

use std::path::PathBuf;
use std::process::ExitCode;
use std::time::{Duration, Instant};

use clap::{Args, Parser, Subcommand};
use tokio::sync::watch;
use tracing::{error, info};
use tracing_subscriber::EnvFilter;

use workgate_executor::client::{
    ControlClient, PairPollOutcome, PairingClient,
};
use workgate_executor::ops::{
    apply_binary_update, fetch_candidate_bytes, service_install,
    service_restart, service_status, service_uninstall,
};
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::profile::ExecutorProfile;
use workgate_executor::protocol::{
    ExecutorCommand, ExecutorResult, PairStartRequest, PairingExecutorMetadata,
};
use workgate_executor::{
    build_hello_request, run_executor, runtime_platform,
    DEFAULT_WORKGATE_VERSION,
};

#[derive(Debug, Parser)]
#[command(
    name = "workgate-executor",
    version,
    about = "Native single-binary Rust executor for Workgate protocol v1"
)]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Debug, Subcommand)]
enum Commands {
    /// Connect to Workgate Control and execute dispatched commands.
    Run(RunArgs),
    /// Pair this machine with Workgate Control via device code and save profile.json.
    Pair(PairArgs),
    /// Validate an executor profile or bearer credential against Control.
    Validate(AuthArgs),
    /// Manage native user service (systemd / launchd / Windows Task Scheduler).
    Service(ServiceArgs),
    /// Atomically self-update this binary with SHA-256 verification.
    SelfUpdate(SelfUpdateArgs),
    /// Print native executor version and platform metadata.
    Version,
    /// Execute newline-delimited JSON ExecutorCommand requests over stdio (test/embedded RPC).
    StdioRpc(StdioRpcArgs),
}

#[derive(Debug, Args)]
struct StdioRpcArgs {
    /// Default working directory for new execution sessions.
    #[arg(long, env = "WORKGATE_DEFAULT_WORKDIR")]
    default_workdir: Option<PathBuf>,
    /// Protocol-reported Workgate version string.
    #[arg(long, env = "WORKGATE_PROTOCOL_VERSION", default_value = DEFAULT_WORKGATE_VERSION)]
    workgate_version: String,
}

#[derive(Debug, Args)]
struct ServiceArgs {
    /// Action: install, status, restart, or uninstall.
    action: String,
    /// Path to persisted executor/profile.json (required for install).
    #[arg(long, env = "WORKGATE_EXECUTOR_PROFILE")]
    profile: Option<PathBuf>,
}

#[derive(Debug, Args)]
struct SelfUpdateArgs {
    /// Download URL for the candidate binary.
    #[arg(long)]
    url: Option<String>,
    /// Local file path for the candidate binary.
    #[arg(long)]
    from_file: Option<PathBuf>,
    /// Expected 64-char hex SHA-256 digest.
    #[arg(long)]
    sha256: String,
}

#[derive(Debug, Args)]
struct PairArgs {
    /// Control plane origin URL (e.g. https://control.example.com).
    #[arg(long, env = "WORKGATE_CONTROL_URL")]
    control_url: String,

    /// Destination path to save the enrolled executor profile JSON.
    #[arg(long, env = "WORKGATE_EXECUTOR_PROFILE")]
    profile: PathBuf,

    /// Optional human-readable executor display name.
    #[arg(long)]
    name: Option<String>,
}

#[derive(Debug, Args)]
struct AuthArgs {
    /// Path to persisted executor/profile.json.
    #[arg(long, env = "WORKGATE_EXECUTOR_PROFILE")]
    profile: Option<PathBuf>,

    /// Control plane origin URL (used when --profile is omitted).
    #[arg(long, env = "WORKGATE_CONTROL_URL")]
    control_url: Option<String>,

    /// Executor ID (used when --profile is omitted).
    #[arg(long, env = "WORKGATE_EXECUTOR_ID")]
    executor_id: Option<String>,

    /// Executor bearer credential (used when --profile is omitted).
    #[arg(long, env = "WORKGATE_EXECUTOR_CREDENTIAL")]
    credential: Option<String>,
}

#[derive(Debug, Args)]
struct RunArgs {
    #[command(flatten)]
    auth: AuthArgs,

    /// Optional YAML/JSON executor config file.
    #[arg(long, env = "WORKGATE_CONFIG")]
    config: Option<PathBuf>,

    /// Default working directory for new execution sessions.
    #[arg(long, env = "WORKGATE_DEFAULT_WORKDIR")]
    default_workdir: Option<PathBuf>,

    /// Protocol-reported Workgate version string.
    #[arg(long, env = "WORKGATE_PROTOCOL_VERSION", default_value = DEFAULT_WORKGATE_VERSION)]
    workgate_version: String,
}

fn load_profile(auth: &AuthArgs) -> Result<ExecutorProfile, String> {
    if let Some(path) = &auth.profile {
        return ExecutorProfile::from_file(path)
            .map_err(|err| format!("failed to load profile {}: {err}", path.display()));
    }
    let control_url = auth
        .control_url
        .clone()
        .ok_or_else(|| "missing --profile or --control-url".to_string())?;
    let executor_id = auth
        .executor_id
        .clone()
        .ok_or_else(|| "missing --profile or --executor-id".to_string())?;
    let credential = auth
        .credential
        .clone()
        .ok_or_else(|| "missing --profile or --credential".to_string())?;
    ExecutorProfile::from_parts(control_url, executor_id, credential)
        .map_err(|err| err.to_string())
}

#[tokio::main]
async fn main() -> ExitCode {
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .with_writer(std::io::stderr)
        .with_target(false)
        .init();

    let cli = Cli::parse();
    match cli.command {
        Commands::Service(args) => {
            let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("workgate-executor"));
            let outcome = match args.action.as_str() {
                "install" => match args.profile.as_deref() {
                    Some(p) => service_install(&exe, p),
                    None => Err("service install requires --profile".into()),
                },
                "status" => service_status(),
                "restart" => service_restart(),
                "uninstall" => service_uninstall(),
                other => Err(format!("unknown service action: {other}")),
            };
            match outcome {
                Ok(msg) => {
                    println!("{msg}");
                    ExitCode::SUCCESS
                }
                Err(err) => {
                    error!("{err}");
                    ExitCode::FAILURE
                }
            }
        }
        Commands::SelfUpdate(args) => {
            let exe = match std::env::current_exe() {
                Ok(p) => p,
                Err(err) => {
                    error!("cannot resolve current_exe: {err}");
                    return ExitCode::FAILURE;
                }
            };
            match fetch_candidate_bytes(args.url.as_deref(), args.from_file.as_deref()).await {
                Ok(bytes) => match apply_binary_update(&exe, &bytes, &args.sha256) {
                    Ok((sha, backup)) => {
                        println!("updated {} (sha256={sha}, backup={})", exe.display(), backup.display());
                        ExitCode::SUCCESS
                    }
                    Err(err) => {
                        error!("{err}");
                        ExitCode::FAILURE
                    }
                },
                Err(err) => {
                    error!("{err}");
                    ExitCode::FAILURE
                }
            }
        }
        Commands::Version => {
            println!(
                "workgate-executor {} (protocol {}, {})",
                env!("CARGO_PKG_VERSION"),
                DEFAULT_WORKGATE_VERSION,
                runtime_platform()
            );
            ExitCode::SUCCESS
        }
        Commands::Pair(args) => {
            let client = match PairingClient::new(&args.control_url) {
                Ok(c) => c,
                Err(err) => {
                    error!("pairing client error: {err}");
                    return ExitCode::FAILURE;
                }
            };
            let req = PairStartRequest {
                requested_name: args.name,
                existing_executor_id: None,
                metadata: PairingExecutorMetadata {
                    hostname: std::env::var("HOSTNAME").ok(),
                    platform: Some(runtime_platform()),
                    build: Some(format!(
                        "rust-native-{}",
                        env!("CARGO_PKG_VERSION")
                    )),
                },
            };
            let started = match client.start(&req).await {
                Ok(s) => s,
                Err(err) => {
                    error!("pair start failed: {err}");
                    return ExitCode::FAILURE;
                }
            };
            println!(
                "Approve this executor at {} using code: {}",
                started.verification_uri, started.user_code
            );
            let deadline =
                Instant::now() + Duration::from_secs(started.expires_in);
            let poll_wait = Duration::from_secs(started.poll_interval.max(1));
            loop {
                if Instant::now() >= deadline {
                    error!("pairing timed out before owner approval");
                    return ExitCode::FAILURE;
                }
                tokio::time::sleep(poll_wait).await;
                match client.poll(&started.device_code).await {
                    Ok(PairPollOutcome::Pending) => continue,
                    Ok(PairPollOutcome::Approved(success)) => {
                        let profile = match ExecutorProfile::from_parts(
                            args.control_url.clone(),
                            success.executor_id.clone(),
                            success.credential,
                        ) {
                            Ok(p) => p,
                            Err(err) => {
                                error!("invalid paired profile: {err}");
                                return ExitCode::FAILURE;
                            }
                        };
                        if let Err(err) = profile.save_to_file(&args.profile) {
                            error!(
                                "failed to save profile {}: {err}",
                                args.profile.display()
                            );
                            return ExitCode::FAILURE;
                        }
                        info!(
                            executor_id = %profile.executor_id,
                            path = %args.profile.display(),
                            "pairing approved and profile saved"
                        );
                        return ExitCode::SUCCESS;
                    }
                    Ok(PairPollOutcome::Denied) => {
                        error!("pairing_denied: pairing was denied by owner");
                        return ExitCode::FAILURE;
                    }
                    Ok(PairPollOutcome::Expired) => {
                        error!("pairing code expired");
                        return ExitCode::FAILURE;
                    }
                    Err(err) if err.is_retryable() => continue,
                    Err(err) => {
                        error!("pair poll failed: {err}");
                        return ExitCode::FAILURE;
                    }
                }
            }
        }
        Commands::Validate(auth) => {
            let profile = match load_profile(&auth) {
                Ok(p) => p,
                Err(msg) => {
                    error!("{msg}");
                    return ExitCode::FAILURE;
                }
            };
            let client = match ControlClient::new(&profile) {
                Ok(c) => c,
                Err(err) => {
                    error!("client error: {err}");
                    return ExitCode::FAILURE;
                }
            };
            match client.validate().await {
                Ok(()) => {
                    info!(executor_id = %profile.executor_id, "profile validated");
                    ExitCode::SUCCESS
                }
                Err(err) => {
                    error!("validation failed: {err}");
                    ExitCode::FAILURE
                }
            }
        }
        Commands::Run(mut args) => {
            if let Some(cfg_path) = &args.config {
                if let Ok(raw) = std::fs::read_to_string(cfg_path) {
                    let mut cfg_map: std::collections::HashMap<String, String> = std::collections::HashMap::new();
                    if let Ok(serde_json::Value::Object(map)) = serde_json::from_str::<serde_json::Value>(&raw) {
                        for (k, v) in map {
                            if let Some(s) = v.as_str() { cfg_map.insert(k, s.to_string()); }
                        }
                    } else {
                        for line in raw.lines() {
                            let trimmed = line.trim();
                            if trimmed.is_empty() || trimmed.starts_with('#') { continue; }
                            if let Some((k, v)) = trimmed.split_once(':') {
                                let val = v.trim().trim_matches('"').trim_matches('\'').to_string();
                                if !val.is_empty() { cfg_map.insert(k.trim().to_string(), val); }
                            }
                        }
                    }
                    if let Some(sd) = cfg_map.get("state_dir") {
                        let state_dir = PathBuf::from(sd);
                        if args.auth.profile.is_none() {
                            args.auth.profile = Some(state_dir.join("executor").join("profile.json"));
                        }
                        if std::env::var_os("WORKGATE_STATE_DIR").is_none() {
                            unsafe { std::env::set_var("WORKGATE_STATE_DIR", sd) };
                        }
                    }
                    if args.default_workdir.is_none() {
                        if let Some(wd) = cfg_map.get("default_workdir") {
                            args.default_workdir = Some(PathBuf::from(wd));
                        }
                    }
                }
            } else if args.auth.profile.is_none() {
                if let Ok(sd) = std::env::var("WORKGATE_STATE_DIR") {
                    if !sd.trim().is_empty() {
                        args.auth.profile = Some(PathBuf::from(sd).join("executor").join("profile.json"));
                    }
                }
            }
            let profile = match load_profile(&args.auth) {
                Ok(p) => p,
                Err(msg) => {
                    error!("{msg}");
                    return ExitCode::FAILURE;
                }
            };
            let default_workdir = match args.default_workdir {
                Some(dir) => dir,
                None => match std::env::current_dir() {
                    Ok(cwd) => cwd,
                    Err(err) => {
                        error!("failed to determine current directory: {err}");
                        return ExitCode::FAILURE;
                    }
                },
            };

            let (shutdown_tx, shutdown_rx) = watch::channel(false);
            tokio::spawn(async move {
                let _ = tokio::signal::ctrl_c().await;
                info!("received Ctrl-C; shutting down");
                let _ = shutdown_tx.send(true);
            });

            match run_executor(
                profile,
                default_workdir,
                args.workgate_version,
                shutdown_rx,
            )
            .await
            {
                Ok(()) => ExitCode::SUCCESS,
                Err(err) => {
                    error!("executor exited with error: {err}");
                    ExitCode::FAILURE
                }
            }
        }
        Commands::StdioRpc(args) => {
            use std::io::{BufRead, Write};
            let default_workdir = args
                .default_workdir
                .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
            let dispatcher = Dispatcher::new(default_workdir);
            let dummy_profile = ExecutorProfile::from_parts(
                "http://127.0.0.1:1".into(),
                "exec_stdio".into(),
                "stdio".into(),
            )
            .expect("valid dummy profile");
            let stdin = std::io::stdin();
            let mut stdout = std::io::stdout();
            for line in stdin.lock().lines().map_while(Result::ok) {
                let trimmed = line.trim();
                if trimmed.is_empty() {
                    continue;
                }
                let res = match serde_json::from_str::<ExecutorCommand>(trimmed) {
                    Ok(cmd) if cmd.op == "rpc.hello" => {
                        let hello = build_hello_request(
                            &dummy_profile,
                            &dispatcher,
                            &args.workgate_version,
                        )
                        .await;
                        ExecutorResult::ok(
                            &cmd.id,
                            serde_json::to_value(hello).unwrap_or_default(),
                        )
                    }
                    Ok(cmd) => dispatcher.execute(&cmd).await,
                    Err(err) => ExecutorResult::err(
                        "parse_error",
                        "invalid_request",
                        format!("invalid command json: {err}"),
                    ),
                };
                if let Ok(mut out) = serde_json::to_string(&res) {
                    out.push('\n');
                    if stdout.write_all(out.as_bytes()).is_err()
                        || stdout.flush().is_err()
                    {
                        break;
                    }
                }
            }
            ExitCode::SUCCESS
        }
    }
}
