//! L1 SessionStartOutput orientation builder matching workgate-protocol schemas.

use std::path::Path;
use std::process::Command;

use serde_json::{json, Value};

use crate::browser::find_chromium_binary;
use crate::gui::gui_available;
use crate::DEFAULT_WORKGATE_VERSION;

const INSTRUCTION_FILE_NAMES: &[&str] = &[
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "WORKGATE.md",
    ".workgate/AGENTS.md",
];

fn probe_tool(bin: &str) -> Value {
    let available = if cfg!(windows) {
        Command::new("where")
            .arg(bin)
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    } else {
        Command::new("which")
            .arg(bin)
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    };
    json!({
        "available": available,
        "status": if available { "available" } else { "missing" },
        "version": null,
        "source": if available { "system" } else { "missing" },
    })
}

fn discover_instruction_files(workdir: &Path) -> Vec<String> {
    let mut found = Vec::new();
    let mut cur = Some(workdir);
    let mut depth = 0;
    while let Some(dir) = cur {
        if depth > 12 {
            break;
        }
        for name in INSTRUCTION_FILE_NAMES {
            let candidate = dir.join(name);
            if candidate.is_file() {
                found.push(candidate.to_string_lossy().to_string());
            }
        }
        cur = dir.parent();
        depth += 1;
    }
    found
}

fn git_info(workdir: &Path) -> Value {
    let is_repo = Command::new("git")
        .args(["-C", &workdir.to_string_lossy(), "rev-parse", "--is-inside-work-tree"])
        .output()
        .map(|o| o.status.success() && String::from_utf8_lossy(&o.stdout).trim() == "true")
        .unwrap_or(false);
    if !is_repo {
        return json!({
            "is_repo": false,
            "root": null,
            "branch": null,
            "dirty": null,
        });
    }
    let root = Command::new("git")
        .args(["-C", &workdir.to_string_lossy(), "rev-parse", "--show-toplevel"])
        .output()
        .ok()
        .filter(|o| o.status.success())
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string());
    let branch = Command::new("git")
        .args(["-C", &workdir.to_string_lossy(), "rev-parse", "--abbrev-ref", "HEAD"])
        .output()
        .ok()
        .filter(|o| o.status.success())
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string());
    json!({
        "is_repo": true,
        "root": root,
        "branch": branch,
        "dirty": null,
    })
}

pub fn build_session_start_output(
    session_id: &str,
    workdir: &Path,
    default_workdir: &Path,
    label: Option<&str>,
    created_at: f64,
    updated_at: f64,
) -> Value {
    let shell_bin = if cfg!(windows) { "cmd" } else { "bash" };
    let bits: u8 = if cfg!(target_pointer_width = "64") { 64 } else { 32 };
    json!({
        "session_id": session_id,
        "workdir": workdir.to_string_lossy(),
        "default_workdir": default_workdir.to_string_lossy(),
        "created_at": created_at,
        "updated_at": updated_at,
        "last_active_at": updated_at,
        "label": label,
        "git": git_info(workdir),
        "instruction_files": discover_instruction_files(workdir),
        "environment": {
            "runtime": {
                "workgate_version": DEFAULT_WORKGATE_VERSION,
                "package_version": env!("CARGO_PKG_VERSION"),
                "python_implementation": "rust-native",
                "python_version": "0.0.0",
                "runtime_kind": "frozen",
                "os": std::env::consts::OS,
                "release": std::env::consts::OS,
                "architecture": std::env::consts::ARCH,
                "process_bits": bits,
            },
            "tools": {
                "shell": probe_tool(shell_bin),
                "git": probe_tool("git"),
                "ripgrep": probe_tool("rg"),
                "tmux": probe_tool("tmux"),
            },
            "capabilities": {
                "raw_pty": true,
                "browser": find_chromium_binary().is_some(),
                "gui": gui_available(),
            },
            "limits": {
                "shell_default_timeout_s": 60,
                "shell_max_timeout_s": 600,
                "max_output_bytes": 262144,
                "max_jobs": 256,
                "max_job_log_bytes": 4194304,
                "max_session_snapshots": 256,
                "max_session_snapshot_bytes": 4194304,
                "max_file_read_bytes": 2097152,
                "max_file_write_bytes": 4194304,
                "max_view_image_bytes": 10485760,
                "max_search_results": 200,
                "max_glob_results": 500,
                "max_tree_entries": 500,
                "max_directory_entries": 500,
                "max_concurrent_commands": 64,
                "max_persistent_shells": 32,
                "max_transfer_archive_entries": 10000,
                "max_transfer_unpacked_bytes": 536870912,
            },
        },
        "message": "Use this session_id in subsequent machine-facing tool calls.",
    })
}
