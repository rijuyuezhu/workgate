//! L1 native user-service management (systemd / launchd / Windows Task Scheduler).

use std::path::{Path, PathBuf};
use std::process::Command;

pub const LINUX_UNIT_NAME: &str = "workgate-executor.service";
pub const MACOS_LAUNCHD_LABEL: &str = "com.workgate.executor";
pub const WINDOWS_TASK_NAME: &str = "Workgate Executor";

fn home_dir() -> PathBuf {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
}

pub fn render_systemd_unit(exe: &Path, profile: &Path) -> String {
    format!(
        "# Managed by workgate-executor service install\n\
[Unit]\n\
Description=Workgate Native Rust Executor\n\
After=network-online.target\n\
Wants=network-online.target\n\
\n\
[Service]\n\
Type=simple\n\
ExecStart=\"{exe}\" run --profile \"{profile}\"\n\
Restart=on-failure\n\
RestartSec=3\n\
\n\
[Install]\n\
WantedBy=default.target\n",
        exe = exe.display(),
        profile = profile.display(),
    )
}

pub fn render_launchd_plist(exe: &Path, profile: &Path, log_path: &Path) -> String {
    format!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n\
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n\
<plist version=\"1.0\">\n\
<dict>\n\
  <key>Label</key>\n\
  <string>{label}</string>\n\
  <key>ProgramArguments</key>\n\
  <array>\n\
    <string>{exe}</string>\n\
    <string>run</string>\n\
    <string>--profile</string>\n\
    <string>{profile}</string>\n\
  </array>\n\
  <key>RunAtLoad</key>\n\
  <true/>\n\
  <key>KeepAlive</key>\n\
  <true/>\n\
  <key>StandardOutPath</key>\n\
  <string>{log}</string>\n\
  <key>StandardErrorPath</key>\n\
  <string>{log}</string>\n\
</dict>\n\
</plist>\n",
        label = MACOS_LAUNCHD_LABEL,
        exe = exe.display(),
        profile = profile.display(),
        log = log_path.display(),
    )
}

pub fn service_install(exe: &Path, profile: &Path) -> Result<String, String> {
    if cfg!(target_os = "linux") {
        let unit_dir = home_dir().join(".config/systemd/user");
        std::fs::create_dir_all(&unit_dir).map_err(|e| e.to_string())?;
        let unit_path = unit_dir.join(LINUX_UNIT_NAME);
        std::fs::write(&unit_path, render_systemd_unit(exe, profile))
            .map_err(|e| e.to_string())?;
        run_cmd("systemctl", &["--user", "daemon-reload"])?;
        run_cmd("systemctl", &["--user", "enable", "--now", LINUX_UNIT_NAME])?;
        Ok(format!("installed systemd user unit: {}", unit_path.display()))
    } else if cfg!(target_os = "macos") {
        let agents_dir = home_dir().join("Library/LaunchAgents");
        let log_dir = home_dir().join("Library/Logs/workgate");
        std::fs::create_dir_all(&agents_dir).map_err(|e| e.to_string())?;
        std::fs::create_dir_all(&log_dir).map_err(|e| e.to_string())?;
        let plist = agents_dir.join(format!("{MACOS_LAUNCHD_LABEL}.plist"));
        let log = log_dir.join("executor.log");
        std::fs::write(&plist, render_launchd_plist(exe, profile, &log))
            .map_err(|e| e.to_string())?;
        let _ = run_cmd("launchctl", &["unload", &plist.to_string_lossy()]);
        run_cmd("launchctl", &["load", "-w", &plist.to_string_lossy()])?;
        Ok(format!("installed launchd agent: {}", plist.display()))
    } else if cfg!(target_os = "windows") {
        let tr = format!("\"{}\" run --profile \"{}\"", exe.display(), profile.display());
        run_cmd(
            "schtasks",
            &["/Create", "/F", "/SC", "ONLOGON", "/TN", WINDOWS_TASK_NAME, "/TR", &tr],
        )?;
        Ok(format!("installed Windows scheduled task: {WINDOWS_TASK_NAME}"))
    } else {
        Err("unsupported OS for service install".into())
    }
}

pub fn service_status() -> Result<String, String> {
    if cfg!(target_os = "linux") {
        run_cmd_allow_nonzero("systemctl", &["--user", "status", "--no-pager", LINUX_UNIT_NAME])
    } else if cfg!(target_os = "macos") {
        run_cmd_allow_nonzero("launchctl", &["list", MACOS_LAUNCHD_LABEL])
    } else if cfg!(target_os = "windows") {
        run_cmd_allow_nonzero("schtasks", &["/Query", "/TN", WINDOWS_TASK_NAME])
    } else {
        Err("unsupported OS for service status".into())
    }
}

pub fn service_restart() -> Result<String, String> {
    if cfg!(target_os = "linux") {
        run_cmd("systemctl", &["--user", "restart", LINUX_UNIT_NAME])?;
        Ok(format!("restarted {LINUX_UNIT_NAME}"))
    } else if cfg!(target_os = "macos") {
        let plist = home_dir().join(format!("Library/LaunchAgents/{MACOS_LAUNCHD_LABEL}.plist"));
        let _ = run_cmd("launchctl", &["unload", &plist.to_string_lossy()]);
        run_cmd("launchctl", &["load", "-w", &plist.to_string_lossy()])?;
        Ok(format!("restarted {MACOS_LAUNCHD_LABEL}"))
    } else if cfg!(target_os = "windows") {
        let _ = run_cmd("schtasks", &["/End", "/TN", WINDOWS_TASK_NAME]);
        run_cmd("schtasks", &["/Run", "/TN", WINDOWS_TASK_NAME])?;
        Ok(format!("restarted {WINDOWS_TASK_NAME}"))
    } else {
        Err("unsupported OS for service restart".into())
    }
}

pub fn service_uninstall() -> Result<String, String> {
    if cfg!(target_os = "linux") {
        let _ = run_cmd("systemctl", &["--user", "disable", "--now", LINUX_UNIT_NAME]);
        let unit = home_dir().join(".config/systemd/user").join(LINUX_UNIT_NAME);
        let _ = std::fs::remove_file(&unit);
        let _ = run_cmd("systemctl", &["--user", "daemon-reload"]);
        Ok(format!("uninstalled {LINUX_UNIT_NAME}"))
    } else if cfg!(target_os = "macos") {
        let plist = home_dir().join(format!("Library/LaunchAgents/{MACOS_LAUNCHD_LABEL}.plist"));
        let _ = run_cmd("launchctl", &["unload", &plist.to_string_lossy()]);
        let _ = std::fs::remove_file(&plist);
        Ok(format!("uninstalled {MACOS_LAUNCHD_LABEL}"))
    } else if cfg!(target_os = "windows") {
        let _ = run_cmd("schtasks", &["/Delete", "/F", "/TN", WINDOWS_TASK_NAME]);
        Ok(format!("uninstalled {WINDOWS_TASK_NAME}"))
    } else {
        Err("unsupported OS for service uninstall".into())
    }
}

fn run_cmd(bin: &str, args: &[&str]) -> Result<String, String> {
    let out = Command::new(bin)
        .args(args)
        .output()
        .map_err(|e| format!("failed to run {bin}: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "{bin} failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

fn run_cmd_allow_nonzero(bin: &str, args: &[&str]) -> Result<String, String> {
    let out = Command::new(bin)
        .args(args)
        .output()
        .map_err(|e| format!("failed to run {bin}: {e}"))?;
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    Ok(combined)
}
