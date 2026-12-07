//! L1 Tailscale trusted overlay discovery (`hello.overlay`).

use std::net::Ipv4Addr;
use std::process::Command;

use serde_json::Value;

use crate::protocol::TrustedOverlay;

fn is_cgnat_ipv4(ip: &str) -> bool {
    let Ok(addr) = ip.parse::<Ipv4Addr>() else {
        return false;
    };
    let octets = addr.octets();
    octets[0] == 100 && (64..=127).contains(&octets[1])
}

/// Parses `tailscale status --json` output into a `TrustedOverlay` if online.
pub fn parse_tailscale_status_json(raw: &[u8]) -> Option<TrustedOverlay> {
    let val: Value = serde_json::from_slice(raw).ok()?;
    if val.get("BackendState").and_then(Value::as_str) != Some("Running") {
        return None;
    }
    let tailnet_id = val
        .get("CurrentTailnet")
        .and_then(|t| t.get("Name"))
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())?
        .to_string();
    let ips = val
        .get("Self")
        .and_then(|s| s.get("TailscaleIPs"))
        .and_then(Value::as_array)?;
    let ipv4 = ips
        .iter()
        .filter_map(Value::as_str)
        .find(|ip| is_cgnat_ipv4(ip))?
        .to_string();
    Some(TrustedOverlay {
        provider: "tailscale".to_string(),
        tailnet_id,
        ipv4,
    })
}

pub fn discover_trusted_overlay() -> Option<TrustedOverlay> {
    let out = Command::new("tailscale")
        .args(["status", "--json"])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    parse_tailscale_status_json(&out.stdout)
}
