//! L1 Chromium browser session manager, snapshot inspector, and action executor.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};
use tokio::sync::Mutex;

use crate::browser::cdp::{
    cdp_send, find_chromium_binary, launch_chromium, LaunchedChromium,
};
use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

static BROWSER_SEQ: AtomicU64 = AtomicU64::new(1);

struct ManagedBrowser {
    browser_session_id: String,
    session_id: String,
    launched: LaunchedChromium,
}

#[derive(Clone, Default)]
pub struct BrowserManager {
    sessions: Arc<Mutex<HashMap<String, ManagedBrowser>>>,
}

impl BrowserManager {
    pub fn new() -> Self {
        Self::default()
    }
}

fn validate_http_url(url: &str) -> Result<(), String> {
    let trimmed = url.trim();
    if trimmed.starts_with("http://") || trimmed.starts_with("https://") {
        Ok(())
    } else {
        Err(format!(
            "only http(s) URLs are allowed in browser tools: {trimmed}"
        ))
    }
}

fn browser_profiles_root() -> PathBuf {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
        .join(".local/state/workgate/browser-profiles")
}

pub async fn handle_browser_session(
    cmd: &ExecutorCommand,
    manager: &BrowserManager,
    workdir: &Path,
) -> ExecutorResult {
    let Some(action) = cmd.args.get("action").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "browser_session requires action",
        );
    };
    let owner_sid = cmd.session_id.clone().unwrap_or_default();
    match action {
        "list" => {
            let guard = manager.sessions.lock().await;
            let items: Vec<Value> = guard
                .values()
                .filter(|b| owner_sid.is_empty() || b.session_id == owner_sid)
                .map(|b| {
                    json!({
                        "browser_session_id": b.browser_session_id,
                        "session_id": b.session_id,
                        "cdp_port": b.launched.port,
                    })
                })
                .collect();
            ExecutorResult::ok(&cmd.id, json!({ "sessions": items }))
        }
        "start" => {
            let url = cmd.args.get("url").and_then(Value::as_str);
            if let Some(u) = url {
                if let Err(msg) = validate_http_url(u) {
                    return ExecutorResult::err(&cmd.id, "invalid_url", msg);
                }
            }
            let Some(bin) = find_chromium_binary() else {
                return ExecutorResult::err(
                    &cmd.id,
                    "browser_unavailable",
                    "no Chromium/Chrome binary found (set WORKGATE_CHROMIUM_BIN)",
                );
            };
            let headless = cmd
                .args
                .get("headless")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let width = cmd.args.get("width").and_then(Value::as_u64).unwrap_or(1440) as u32;
            let height = cmd.args.get("height").and_then(Value::as_u64).unwrap_or(1000) as u32;
            let bsid = format!(
                "browser_{}_{}",
                std::process::id(),
                BROWSER_SEQ.fetch_add(1, Ordering::Relaxed)
            );
            let has_profile = cmd
                .args
                .get("profile_id")
                .and_then(Value::as_str)
                .map(|s| !s.is_empty())
                .unwrap_or(false);
            let has_storage_state = cmd
                .args
                .get("storage_state_path")
                .and_then(Value::as_str)
                .map(|s| !s.is_empty())
                .unwrap_or(false);
            if has_profile && has_storage_state {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_args",
                    "profile_id and storage_state_path cannot be combined",
                );
            }
            let (profile_dir, ephemeral) =
                match cmd.args.get("profile_id").and_then(Value::as_str) {
                    Some(pid) if !pid.is_empty() => (browser_profiles_root().join(pid), false),
                    _ => (std::env::temp_dir().join(format!("wg_{bsid}")), true),
                };

            let launched = match launch_chromium(
                &bin,
                profile_dir,
                ephemeral,
                headless,
                width,
                height,
            )
            .await
            {
                Ok(l) => l,
                Err(msg) => return ExecutorResult::err(&cmd.id, "browser_launch_failed", msg),
            };
            let ws_url = launched.ws_url.clone();
            if let Some(state_rel) = cmd.args.get("storage_state_path").and_then(Value::as_str) {
                let state_path = resolve_path(workdir, state_rel);
                if let Ok(raw) = std::fs::read(&state_path) {
                    if let Ok(val) = serde_json::from_slice::<Value>(&raw) {
                        if let Some(cookies) = val.get("cookies").and_then(Value::as_array) {
                            let _ = cdp_send(&ws_url, "Network.setCookies", json!({ "cookies": cookies }), 10_000).await;
                        }
                    }
                }
            }
            if let Some(u) = url {
                if let Err(msg) = cdp_send(&ws_url, "Page.navigate", json!({ "url": u }), 30_000).await {
                    let mut l = launched;
                    let _ = l.child.kill().await;
                    return ExecutorResult::err(&cmd.id, "navigation_failed", msg);
                }
            }
            let port = launched.port;
            manager.sessions.lock().await.insert(
                bsid.clone(),
                ManagedBrowser {
                    browser_session_id: bsid.clone(),
                    session_id: owner_sid,
                    launched,
                },
            );
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "browser_session_id": bsid,
                    "cdp_port": port,
                    "url": url.unwrap_or("about:blank"),
                }),
            )
        }
        "close" => {
            let Some(bsid) = cmd.args.get("browser_session_id").and_then(Value::as_str) else {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_args",
                    "browser_session close requires browser_session_id",
                );
            };
            let removed = manager.sessions.lock().await.remove(bsid);
            if let Some(mut b) = removed {
                if let Some(save_rel) = cmd.args.get("save_storage_state_path").and_then(Value::as_str) {
                    if let Ok(res) = cdp_send(&b.launched.ws_url, "Network.getAllCookies", json!({}), 10_000).await {
                        let cookies = res.get("cookies").cloned().unwrap_or_else(|| json!([]));
                        let save_path = resolve_path(workdir, save_rel);
                        if let Some(parent) = save_path.parent() {
                            let _ = std::fs::create_dir_all(parent);
                        }
                        let payload = json!({ "cookies": cookies, "origins": [] });
                        let _ = std::fs::write(&save_path, serde_json::to_vec_pretty(&payload).unwrap_or_default());
                    }
                }
                let _ = b.launched.child.kill().await;
                if b.launched.ephemeral {
                    let _ = std::fs::remove_dir_all(&b.launched.user_data_dir);
                }
                ExecutorResult::ok(&cmd.id, json!({ "browser_session_id": bsid, "closed": true }))
            } else {
                ExecutorResult::err(&cmd.id, "not_found", format!("unknown browser_session_id: {bsid}"))
            }
        }
        other => ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            format!("unsupported browser_session action: {other}"),
        ),
    }
}

pub async fn handle_browser_snapshot(
    cmd: &ExecutorCommand,
    manager: &BrowserManager,
    workdir: &Path,
) -> ExecutorResult {
    let Some(bsid) = cmd.args.get("browser_session_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "browser_snapshot requires browser_session_id",
        );
    };
    let ws_url = match manager.sessions.lock().await.get(bsid) {
        Some(b) => b.launched.ws_url.clone(),
        None => {
            return ExecutorResult::err(
                &cmd.id,
                "not_found",
                format!("unknown browser_session_id: {bsid}"),
            )
        }
    };
    let max_elements = cmd
        .args
        .get("max_elements")
        .and_then(Value::as_u64)
        .unwrap_or(100)
        .clamp(1, 200);
    let max_text = cmd
        .args
        .get("max_text_chars")
        .and_then(Value::as_u64)
        .unwrap_or(100_000)
        .min(100_000);
    let js = format!(
        r#"(() => {{
            const nodes = Array.from(document.querySelectorAll('a,button,input,textarea,select,[role=button]')).slice(0, {max_elements});
            const els = nodes.map((el, i) => {{
                const ref = 'e' + (i + 1);
                el.setAttribute('data-wg-ref', ref);
                return {{ ref, tag: el.tagName.toLowerCase(), text: (el.innerText || el.value || '').slice(0, 120) }};
            }});
            return {{
                url: location.href,
                title: document.title,
                text: (document.body ? document.body.innerText : '').slice(0, {max_text}),
                elements: els,
            }};
        }})()"#
    );
    let eval_res = match cdp_send(
        &ws_url,
        "Runtime.evaluate",
        json!({ "expression": js, "returnByValue": true }),
        30_000,
    )
    .await
    {
        Ok(r) => r,
        Err(msg) => return ExecutorResult::err(&cmd.id, "cdp_error", msg),
    };
    let mut payload = eval_res
        .pointer("/result/value")
        .cloned()
        .unwrap_or_else(|| json!({}));

    let take_screenshot = cmd
        .args
        .get("screenshot")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    if take_screenshot {
        if let Some(rel) = cmd.args.get("screenshot_path").and_then(Value::as_str) {
            let target = resolve_path(workdir, rel);
            if target.exists() {
                return ExecutorResult::err(
                    &cmd.id,
                    "already_exists",
                    format!("screenshot_path already exists and will not be overwritten: {}", target.display()),
                );
            }
        }
        if let Ok(shot) = cdp_send(&ws_url, "Page.captureScreenshot", json!({ "format": "png" }), 30_000).await {
            if let Some(b64) = shot.get("data").and_then(Value::as_str) {
                if let Some(rel) = cmd.args.get("screenshot_path").and_then(Value::as_str) {
                    let target = resolve_path(workdir, rel);
                    if let Ok(raw) = BASE64.decode(b64) {
                        if let Some(p) = target.parent() {
                            let _ = std::fs::create_dir_all(p);
                        }
                        let _ = std::fs::write(&target, raw);
                        if let Some(obj) = payload.as_object_mut() {
                            obj.insert("screenshot_path".into(), json!(target.to_string_lossy()));
                        }
                    }
                } else if let Some(obj) = payload.as_object_mut() {
                    obj.insert("screenshot_b64".into(), json!(b64));
                }
            }
        }
    }
    ExecutorResult::ok(&cmd.id, payload)
}

pub async fn handle_browser_act(
    cmd: &ExecutorCommand,
    manager: &BrowserManager,
    workdir: &Path,
) -> ExecutorResult {
    let Some(bsid) = cmd.args.get("browser_session_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "browser_act requires browser_session_id",
        );
    };
    let Some(actions) = cmd.args.get("actions").and_then(Value::as_array) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "browser_act requires actions array",
        );
    };
    let timeout_ms = cmd
        .args
        .get("timeout_ms")
        .and_then(Value::as_u64)
        .unwrap_or(30_000);
    let ws_url = match manager.sessions.lock().await.get(bsid) {
        Some(b) => b.launched.ws_url.clone(),
        None => {
            return ExecutorResult::err(
                &cmd.id,
                "not_found",
                format!("unknown browser_session_id: {bsid}"),
            )
        }
    };

    let mut applied = 0usize;
    for action in actions {
        let kind = action
            .get("type")
            .or_else(|| action.get("action"))
            .and_then(Value::as_str)
            .unwrap_or("");
        match kind {
            "goto" | "navigate" => {
                let Some(u) = action.get("url").and_then(Value::as_str) else {
                    return ExecutorResult::err(&cmd.id, "invalid_args", "goto requires url");
                };
                if let Err(msg) = validate_http_url(u) {
                    return ExecutorResult::err(&cmd.id, "invalid_url", msg);
                }
                if let Err(msg) = cdp_send(&ws_url, "Page.navigate", json!({ "url": u }), timeout_ms).await {
                    return ExecutorResult::err(&cmd.id, "cdp_error", msg);
                }
            }
            "click" => {
                let sel = action_selector(action);
                let js = format!(
                    "(() => {{ const el = document.querySelector({sel}); if (!el) throw new Error('element not found'); el.click(); return true; }})()",
                    sel = serde_json::to_string(&sel).unwrap_or_default()
                );
                if let Err(msg) = cdp_send(&ws_url, "Runtime.evaluate", json!({ "expression": js, "returnByValue": true }), timeout_ms).await {
                    return ExecutorResult::err(&cmd.id, "cdp_error", msg);
                }
            }
            "fill" | "type" => {
                let sel = action_selector(action);
                let val = action.get("text").or_else(|| action.get("value")).and_then(Value::as_str).unwrap_or("");
                let js = format!(
                    "(() => {{ const el = document.querySelector({sel}); if (!el) throw new Error('element not found'); el.focus(); el.value = {val}; el.dispatchEvent(new Event('input', {{bubbles:true}})); return true; }})()",
                    sel = serde_json::to_string(&sel).unwrap_or_default(),
                    val = serde_json::to_string(val).unwrap_or_default(),
                );
                if let Err(msg) = cdp_send(&ws_url, "Runtime.evaluate", json!({ "expression": js, "returnByValue": true }), timeout_ms).await {
                    return ExecutorResult::err(&cmd.id, "cdp_error", msg);
                }
            }
            "press" => {
                let key = action.get("key").and_then(Value::as_str).unwrap_or("Enter");
                if action.get("selector").is_some() || action.get("ref").is_some() {
                    let sel = action_selector(action);
                    let js = format!(
                        "(() => {{ const el = document.querySelector({sel}); if (el) el.focus(); }})()",
                        sel = serde_json::to_string(&sel).unwrap_or_default()
                    );
                    let _ = cdp_send(&ws_url, "Runtime.evaluate", json!({ "expression": js }), timeout_ms).await;
                }
                for etype in ["keyDown", "keyUp"] {
                    if let Err(msg) = cdp_send(&ws_url, "Input.dispatchKeyEvent", json!({ "type": etype, "key": key }), timeout_ms).await {
                        return ExecutorResult::err(&cmd.id, "cdp_error", msg);
                    }
                }
            }
            "select" | "select_option" => {
                let sel = action_selector(action);
                let val = action.get("value").or_else(|| action.get("label")).and_then(Value::as_str).unwrap_or("");
                let js = format!(
                    "(() => {{ const el = document.querySelector({sel}); if (!el) throw new Error('element not found'); el.value = {val}; el.dispatchEvent(new Event('input', {{bubbles:true}})); el.dispatchEvent(new Event('change', {{bubbles:true}})); return el.value; }})()",
                    sel = serde_json::to_string(&sel).unwrap_or_default(),
                    val = serde_json::to_string(val).unwrap_or_default(),
                );
                if let Err(msg) = cdp_send(&ws_url, "Runtime.evaluate", json!({ "expression": js, "returnByValue": true }), timeout_ms).await {
                    return ExecutorResult::err(&cmd.id, "cdp_error", msg);
                }
            }
            "hover" => {
                let sel = action_selector(action);
                let js = format!(
                    "(() => {{ const el = document.querySelector({sel}); if (!el) throw new Error('element not found'); el.scrollIntoView({{block:'center'}}); el.dispatchEvent(new MouseEvent('mouseover', {{bubbles:true}})); el.dispatchEvent(new MouseEvent('mouseenter', {{bubbles:true}})); return true; }})()",
                    sel = serde_json::to_string(&sel).unwrap_or_default(),
                );
                if let Err(msg) = cdp_send(&ws_url, "Runtime.evaluate", json!({ "expression": js, "returnByValue": true }), timeout_ms).await {
                    return ExecutorResult::err(&cmd.id, "cdp_error", msg);
                }
            }
            "scroll" => {
                let dx = action.get("dx").or_else(|| action.get("x")).and_then(Value::as_i64).unwrap_or(0);
                let dy = action.get("dy").or_else(|| action.get("y")).and_then(Value::as_i64).unwrap_or(400);
                let js = format!("window.scrollBy({dx}, {dy}); true");
                if let Err(msg) = cdp_send(&ws_url, "Runtime.evaluate", json!({ "expression": js, "returnByValue": true }), timeout_ms).await {
                    return ExecutorResult::err(&cmd.id, "cdp_error", msg);
                }
            }
            "upload" | "upload_file" => {
                let sel = action_selector(action);
                let paths: Vec<String> = if let Some(arr) = action.get("paths").and_then(Value::as_array) {
                    arr.iter().filter_map(Value::as_str).map(|p| resolve_path(workdir, p).to_string_lossy().into_owned()).collect()
                } else if let Some(p) = action.get("path").and_then(Value::as_str) {
                    vec![resolve_path(workdir, p).to_string_lossy().into_owned()]
                } else {
                    return ExecutorResult::err(&cmd.id, "invalid_args", "upload_file requires path or paths");
                };
                let doc = match cdp_send(&ws_url, "DOM.getDocument", json!({ "depth": 0 }), timeout_ms).await {
                    Ok(v) => v,
                    Err(msg) => return ExecutorResult::err(&cmd.id, "cdp_error", msg),
                };
                let root_id = doc.pointer("/root/nodeId").and_then(Value::as_i64).unwrap_or(0);
                let node = match cdp_send(&ws_url, "DOM.querySelector", json!({ "nodeId": root_id, "selector": sel }), timeout_ms).await {
                    Ok(v) => v,
                    Err(msg) => return ExecutorResult::err(&cmd.id, "cdp_error", msg),
                };
                let node_id = node.get("nodeId").and_then(Value::as_i64).unwrap_or(0);
                if node_id == 0 {
                    return ExecutorResult::err(&cmd.id, "not_found", format!("upload target not found: {sel}"));
                }
                if let Err(msg) = cdp_send(&ws_url, "DOM.setFileInputFiles", json!({ "nodeId": node_id, "files": paths }), timeout_ms).await {
                    return ExecutorResult::err(&cmd.id, "cdp_error", msg);
                }
            }
            "wait" => {
                let ms = action.get("ms").and_then(Value::as_u64).unwrap_or(200).min(10_000);
                tokio::time::sleep(std::time::Duration::from_millis(ms)).await;
            }
            other => {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_args",
                    format!("unsupported browser action: {other}"),
                )
            }
        }
        applied += 1;
    }
    ExecutorResult::ok(&cmd.id, json!({ "browser_session_id": bsid, "actions_applied": applied }))
}

fn action_selector(action: &Value) -> String {
    if let Some(r) = action.get("ref").and_then(Value::as_str) {
        return format!("[data-wg-ref=\"{r}\"]");
    }
    action
        .get("selector")
        .and_then(Value::as_str)
        .unwrap_or("body")
        .to_string()
}
