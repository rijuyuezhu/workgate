//! L1 direct Chrome DevTools Protocol (CDP) loopback WebSocket client.

use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use tokio::process::{Child, Command};
use tokio::time::timeout;
use tokio_tungstenite::tungstenite::Message;

static CDP_MSG_ID: AtomicU64 = AtomicU64::new(1);

pub fn find_chromium_binary() -> Option<PathBuf> {
    if let Ok(custom) = std::env::var("WORKGATE_CHROMIUM_BIN") {
        let p = PathBuf::from(custom);
        if p.is_file() {
            return Some(p);
        }
    }
    let candidates: &[&str] = if cfg!(target_os = "macos") {
        &[
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "chromium",
            "google-chrome",
        ]
    } else if cfg!(target_os = "windows") {
        &[
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            "chrome.exe",
            "msedge.exe",
        ]
    } else {
        &[
            "chromium",
            "chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/google-chrome",
        ]
    };
    for cand in candidates {
        let p = Path::new(cand);
        if p.is_absolute() && p.is_file() {
            return Some(p.to_path_buf());
        }
        if let Ok(out) = std::process::Command::new(if cfg!(windows) { "where" } else { "which" })
            .arg(cand)
            .output()
        {
            if out.status.success() {
                let first = String::from_utf8_lossy(&out.stdout)
                    .lines()
                    .next()
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if !first.is_empty() {
                    return Some(PathBuf::from(first));
                }
            }
        }
    }
    find_playwright_chromium()
}

fn find_playwright_chromium() -> Option<PathBuf> {
    let cache_root = if let Ok(p) = std::env::var("PLAYWRIGHT_BROWSERS_PATH") {
        PathBuf::from(p)
    } else if cfg!(target_os = "macos") {
        PathBuf::from(std::env::var_os("HOME")?).join("Library/Caches/ms-playwright")
    } else if cfg!(target_os = "windows") {
        PathBuf::from(std::env::var_os("LOCALAPPDATA")?).join("ms-playwright")
    } else {
        PathBuf::from(std::env::var_os("HOME")?).join(".cache/ms-playwright")
    };
    let entries = std::fs::read_dir(&cache_root).ok()?;
    let mut dirs: Vec<PathBuf> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|p| {
            p.is_dir()
                && p.file_name()
                    .and_then(|n| n.to_str())
                    .map(|n| n.starts_with("chromium-"))
                    .unwrap_or(false)
        })
        .collect();
    dirs.sort();
    for dir in dirs.into_iter().rev() {
        let rels: &[&str] = if cfg!(target_os = "macos") {
            &[
                "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
                "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
            ]
        } else if cfg!(target_os = "windows") {
            &["chrome-win64/chrome.exe", "chrome-win/chrome.exe"]
        } else {
            &["chrome-linux64/chrome", "chrome-linux/chrome"]
        };
        for rel in rels {
            let cand = dir.join(rel);
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    None
}

pub fn pick_free_port() -> Result<u16, String> {
    let listener = TcpListener::bind("127.0.0.1:0")
        .map_err(|e| format!("failed to bind ephemeral CDP port: {e}"))?;
    listener
        .local_addr()
        .map(|a| a.port())
        .map_err(|e| format!("failed to read local port: {e}"))
}

pub struct LaunchedChromium {
    pub child: Child,
    pub port: u16,
    pub ws_url: String,
    pub user_data_dir: PathBuf,
    pub ephemeral: bool,
}

pub async fn launch_chromium(
    bin: &Path,
    user_data_dir: PathBuf,
    ephemeral: bool,
    headless: bool,
    width: u32,
    height: u32,
) -> Result<LaunchedChromium, String> {
    std::fs::create_dir_all(&user_data_dir)
        .map_err(|e| format!("failed to create browser user-data-dir: {e}"))?;
    let port = pick_free_port()?;
    let mut cmd = Command::new(bin);
    cmd.arg(format!("--remote-debugging-port={port}"))
        .arg("--remote-debugging-address=127.0.0.1")
        .arg(format!("--user-data-dir={}", user_data_dir.display()))
        .arg(format!("--window-size={width},{height}"))
        .arg("--no-first-run")
        .arg("--no-default-browser-check")
        .arg("--disable-gpu")
        .arg("--disable-dev-shm-usage")
        .arg("--use-mock-keychain")
        .arg("--password-store=basic")
        .arg("--disable-background-networking")
        .arg("--disable-extensions")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    if headless {
        cmd.arg("--headless=new");
        if cfg!(target_os = "linux") {
            cmd.arg("--no-sandbox").arg("--disable-setuid-sandbox");
        }
    }
    cmd.arg("about:blank");
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("failed to spawn Chromium {}: {e}", bin.display()))?;

    let list_url = format!("http://127.0.0.1:{port}/json/list");
    let client = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap_or_else(|_| reqwest::Client::new());
    let new_url = format!("http://127.0.0.1:{port}/json/new?about:blank");
    let mut ws_url = None;
    for attempt in 0..300 {
        if let Ok(Some(status)) = child.try_wait() {
            return Err(format!(
                "Chromium ({}) exited early with {status}",
                bin.display()
            ));
        }
        if let Ok(resp) = client.get(&list_url).send().await {
            if let Ok(targets) = resp.json::<Vec<Value>>().await {
                if let Some(found) = targets.iter().find_map(|t| {
                    if t.get("type").and_then(Value::as_str) == Some("page") {
                        t.get("webSocketDebuggerUrl")
                            .and_then(Value::as_str)
                            .map(ToOwned::to_owned)
                    } else {
                        None
                    }
                }) {
                    ws_url = Some(found);
                    break;
                }
                if targets.is_empty() && attempt >= 5 {
                    if let Ok(nr) = client.put(&new_url).send().await {
                        if let Ok(tv) = nr.json::<Value>().await {
                            if let Some(u) =
                                tv.get("webSocketDebuggerUrl").and_then(Value::as_str)
                            {
                                ws_url = Some(u.to_string());
                                break;
                            }
                        }
                    }
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }

    let Some(ws_url) = ws_url else {
        let _ = child.kill().await;
        return Err(format!("Chromium did not expose CDP target on port {port}"));
    };
    Ok(LaunchedChromium {
        child,
        port,
        ws_url,
        user_data_dir,
        ephemeral,
    })
}

pub async fn cdp_send(
    ws_url: &str,
    method: &str,
    params: Value,
    timeout_ms: u64,
) -> Result<Value, String> {
    let fut = async {
        let (mut ws, _) = tokio_tungstenite::connect_async(ws_url)
            .await
            .map_err(|e| format!("CDP WebSocket connect failed: {e}"))?;
        let id = CDP_MSG_ID.fetch_add(1, Ordering::Relaxed);
        let payload = json!({ "id": id, "method": method, "params": params });
        ws.send(Message::Text(payload.to_string().into()))
            .await
            .map_err(|e| format!("CDP send failed: {e}"))?;
        while let Some(msg) = ws.next().await {
            let msg = msg.map_err(|e| format!("CDP recv failed: {e}"))?;
            if let Message::Text(txt) = msg {
                if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                    if val.get("id").and_then(Value::as_u64) == Some(id) {
                        if let Some(err) = val.get("error") {
                            return Err(format!("CDP error for {method}: {err}"));
                        }
                        return Ok(val.get("result").cloned().unwrap_or(Value::Null));
                    }
                }
            }
        }
        Err(format!("CDP WebSocket closed before response for {method}"))
    };
    timeout(Duration::from_millis(timeout_ms.clamp(1000, 120_000)), fut)
        .await
        .map_err(|_| format!("CDP call {method} timed out after {timeout_ms}ms"))?
}

/// Runs DOM.getDocument -> DOM.querySelector -> DOM.setFileInputFiles on ONE CDP WebSocket
/// so Chromium keeps DOM nodeIds valid across the 3-step upload sequence.
pub async fn cdp_upload_files(
    ws_url: &str,
    selector: &str,
    files: &[String],
    timeout_ms: u64,
) -> Result<(), String> {
    async fn rpc(
        ws: &mut tokio_tungstenite::WebSocketStream<
            tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>,
        >,
        method: &str,
        params: Value,
    ) -> Result<Value, String> {
        let id = CDP_MSG_ID.fetch_add(1, Ordering::Relaxed);
        let payload = json!({ "id": id, "method": method, "params": params });
        ws.send(Message::Text(payload.to_string().into()))
            .await
            .map_err(|e| format!("CDP send failed: {e}"))?;
        while let Some(msg) = ws.next().await {
            let msg = msg.map_err(|e| format!("CDP recv failed: {e}"))?;
            if let Message::Text(txt) = msg {
                if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                    if val.get("id").and_then(Value::as_u64) == Some(id) {
                        if let Some(err) = val.get("error") {
                            return Err(format!("CDP error for {method}: {err}"));
                        }
                        return Ok(val.get("result").cloned().unwrap_or(Value::Null));
                    }
                }
            }
        }
        Err(format!("CDP WebSocket closed before response for {method}"))
    }
    let fut = async {
        let (mut ws, _) = tokio_tungstenite::connect_async(ws_url)
            .await
            .map_err(|e| format!("CDP WebSocket connect failed: {e}"))?;
        let doc = rpc(&mut ws, "DOM.getDocument", json!({ "depth": 0 })).await?;
        let root_id = doc.pointer("/root/nodeId").and_then(Value::as_i64).unwrap_or(0);
        let node = rpc(
            &mut ws,
            "DOM.querySelector",
            json!({ "nodeId": root_id, "selector": selector }),
        )
        .await?;
        let node_id = node.get("nodeId").and_then(Value::as_i64).unwrap_or(0);
        if node_id == 0 {
            return Err(format!("upload target not found: {selector}"));
        }
        rpc(
            &mut ws,
            "DOM.setFileInputFiles",
            json!({ "nodeId": node_id, "files": files }),
        )
        .await?;
        Ok(())
    };
    timeout(Duration::from_millis(timeout_ms.clamp(1000, 120_000)), fut)
        .await
        .map_err(|_| format!("CDP upload_file timed out after {timeout_ms}ms"))?
}
