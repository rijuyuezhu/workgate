//! L1 lightweight host system telemetry (CPU, memory, disk, load average, uptime).

use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

fn read_linux_loadavg() -> Option<[f64; 3]> {
    let raw = std::fs::read_to_string("/proc/loadavg").ok()?;
    let mut parts = raw.split_whitespace();
    let l1 = parts.next()?.parse().ok()?;
    let l5 = parts.next()?.parse().ok()?;
    let l15 = parts.next()?.parse().ok()?;
    Some([l1, l5, l15])
}

fn read_linux_meminfo() -> Option<(u64, u64)> {
    let raw = std::fs::read_to_string("/proc/meminfo").ok()?;
    let mut total_kb = None;
    let mut avail_kb = None;
    for line in raw.lines() {
        if let Some(rest) = line.strip_prefix("MemTotal:") {
            total_kb = rest.split_whitespace().next().and_then(|s| s.parse::<u64>().ok());
        } else if let Some(rest) = line.strip_prefix("MemAvailable:") {
            avail_kb = rest.split_whitespace().next().and_then(|s| s.parse::<u64>().ok());
        }
    }
    Some((total_kb? * 1024, avail_kb? * 1024))
}

fn read_linux_uptime_s() -> Option<f64> {
    let raw = std::fs::read_to_string("/proc/uptime").ok()?;
    raw.split_whitespace().next()?.parse().ok()
}

#[cfg(unix)]
fn read_disk_usage(path: &Path) -> Option<(u64, u64)> {
    let out = std::process::Command::new("df")
        .arg("-kP")
        .arg(path)
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let line = text.lines().nth(1)?;
    let cols: Vec<&str> = line.split_whitespace().collect();
    if cols.len() < 4 {
        return None;
    }
    let total_kb = cols[1].parse::<u64>().ok()?;
    let used_kb = cols[2].parse::<u64>().ok()?;
    Some((used_kb.saturating_mul(1024), total_kb.saturating_mul(1024)))
}

#[cfg(not(unix))]
fn read_disk_usage(_path: &Path) -> Option<(u64, u64)> {
    None
}

pub fn collect_host_telemetry() -> Value {
    let cpu_count = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(1);
    let loadavg = if cfg!(target_os = "linux") {
        read_linux_loadavg()
    } else {
        None
    };
    let (mem_total, mem_available) = if cfg!(target_os = "linux") {
        read_linux_meminfo()
            .map(|(t, a)| (Some(t), Some(a)))
            .unwrap_or((None, None))
    } else {
        (None, None)
    };
    let uptime_s = if cfg!(target_os = "linux") {
        read_linux_uptime_s()
    } else {
        None
    };
    json!({
        "os": std::env::consts::OS,
        "arch": std::env::consts::ARCH,
        "cpu_count": cpu_count,
        "loadavg": loadavg,
        "memory_total_bytes": mem_total,
        "memory_available_bytes": mem_available,
        "uptime_s": uptime_s,
    })
}

pub fn collect_dashboard_system(workdir: &Path) -> Value {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let cpu_count = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(1);
    let loadavg = if cfg!(target_os = "linux") {
        read_linux_loadavg()
    } else {
        None
    };
    let load_1m = loadavg.map(|l| l[0]).unwrap_or(0.0);
    let cpu_percent = ((load_1m / cpu_count as f64) * 100.0).clamp(0.0, 100.0);
    let (mem_used, mem_total, mem_percent) = if cfg!(target_os = "linux") {
        match read_linux_meminfo() {
            Some((total, avail)) if total > 0 => {
                let used = total.saturating_sub(avail);
                let pct = ((used as f64 / total as f64) * 100.0).clamp(0.0, 100.0);
                (used, total, pct)
            }
            _ => (0, 0, 0.0),
        }
    } else {
        (0, 0, 0.0)
    };
    let (disk_used, disk_total, disk_percent) = match read_disk_usage(workdir) {
        Some((used, total)) if total > 0 => {
            let pct = ((used as f64 / total as f64) * 100.0).clamp(0.0, 100.0);
            (used, total, pct)
        }
        _ => (0, 0, 0.0),
    };
    let uptime_s = if cfg!(target_os = "linux") {
        read_linux_uptime_s().unwrap_or(0.0)
    } else {
        0.0
    };
    json!({
        "timestamp": now,
        "cpu_percent": cpu_percent,
        "cpu_count": cpu_count,
        "memory_percent": mem_percent,
        "memory_used_bytes": mem_used,
        "memory_total_bytes": mem_total,
        "disk_percent": disk_percent,
        "disk_used_bytes": disk_used,
        "disk_total_bytes": disk_total,
        "load_1m": load_1m,
        "network_rx_bps": 0.0,
        "network_tx_bps": 0.0,
        "uptime_s": uptime_s,
    })
}
