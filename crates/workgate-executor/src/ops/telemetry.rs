//! L1 lightweight host system telemetry (CPU, memory, load average, uptime).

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
