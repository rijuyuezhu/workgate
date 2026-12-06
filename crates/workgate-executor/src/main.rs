//! CLI entrypoint for the Workgate native Rust executor.

use std::path::PathBuf;
use std::process::ExitCode;

use clap::{Args, Parser, Subcommand};
use tokio::sync::watch;
use tracing::{error, info};
use tracing_subscriber::EnvFilter;

use workgate_executor::client::ControlClient;
use workgate_executor::profile::ExecutorProfile;
use workgate_executor::{
    run_executor, runtime_platform, DEFAULT_WORKGATE_VERSION,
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
    /// Validate an executor profile or bearer credential against Control.
    Validate(AuthArgs),
    /// Print native executor version and platform metadata.
    Version,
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
        .with_target(false)
        .init();

    let cli = Cli::parse();
    match cli.command {
        Commands::Version => {
            println!(
                "workgate-executor {} (protocol {}, {})",
                env!("CARGO_PKG_VERSION"),
                DEFAULT_WORKGATE_VERSION,
                runtime_platform()
            );
            ExitCode::SUCCESS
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
        Commands::Run(args) => {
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
    }
}
