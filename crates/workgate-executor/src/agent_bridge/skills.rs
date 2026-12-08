//! L1 Agent Skills discovery, activation, related-file reads, and managed CRUD.

use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use walkdir::WalkDir;

use crate::protocol::{ExecutorCommand, ExecutorResult};

const MAX_RELATED_FILE_BYTES: usize = 512 * 1024;

#[derive(Debug, Clone)]
struct DiscoveredSkill {
    name: String,
    description: String,
    source: &'static str,
    dir: PathBuf,
    enabled: bool,
    revision: String,
    content: String,
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    format!("{:x}", h.finalize())
}

pub fn sha256_short(bytes: &[u8]) -> String {
    sha256_hex(bytes)[..16].to_string()
}

pub fn agent_config_root() -> PathBuf {
    if let Ok(agent_dir) = std::env::var("WORKGATE_AGENT_CONFIG_DIR") {
        if !agent_dir.trim().is_empty() {
            return PathBuf::from(agent_dir);
        }
    }
    if let Ok(xdg) = std::env::var("XDG_CONFIG_HOME") {
        if !xdg.trim().is_empty() {
            return PathBuf::from(xdg).join("workgate").join("executor").join("agent");
        }
    }
    if let Ok(state_dir) = std::env::var("WORKGATE_STATE_DIR") {
        if !state_dir.trim().is_empty() {
            return PathBuf::from(state_dir).join("agent");
        }
    }
    dirs_home().join(".config").join("workgate").join("executor").join("agent")
}

pub fn managed_skills_root() -> PathBuf {
    if let Ok(custom) = std::env::var("WORKGATE_MANAGED_SKILLS_DIR") {
        if !custom.trim().is_empty() {
            return PathBuf::from(custom);
        }
    }
    agent_config_root().join("skills")
}

fn global_skills_root() -> PathBuf {
    if let Ok(xdg) = std::env::var("XDG_CONFIG_HOME") {
        if !xdg.trim().is_empty() {
            return PathBuf::from(xdg).join("agents").join("skills");
        }
    }
    dirs_home().join(".config").join("agents").join("skills")
}

fn dirs_home() -> PathBuf {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
}

fn parse_frontmatter(content: &str) -> (Option<String>, Option<String>) {
    let mut lines = content.lines();
    if lines.next().map(str::trim) != Some("---") {
        return (None, None);
    }
    let mut yaml_lines = Vec::new();
    let mut closed = false;
    for line in lines {
        if line.trim() == "---" {
            closed = true;
            break;
        }
        yaml_lines.push(line);
    }
    if !closed {
        return (None, None);
    }
    let (mut name, mut desc) = (None, None);
    for line in yaml_lines {
        let t = line.trim();
        if t.is_empty() || t.starts_with('#') {
            continue;
        }
        let Some((k, v)) = t.split_once(':') else {
            return (None, None);
        };
        let raw_v = v.trim();
        if raw_v.starts_with('[') || raw_v.starts_with('{') {
            return (None, None);
        }
        let val = raw_v.trim_matches('"').trim_matches('\'').to_string();
        match k.trim() {
            "name" if !val.is_empty() => name = Some(val),
            "description" if !val.is_empty() => desc = Some(val),
            _ => {}
        }
    }
    (name, desc)
}

fn scan_root(root: &Path, source: &'static str) -> Vec<DiscoveredSkill> {
    let mut out = Vec::new();
    let Ok(entries) = std::fs::read_dir(root) else {
        return out;
    };
    for entry in entries.flatten() {
        let dir = entry.path();
        if !dir.is_dir() {
            continue;
        }
        let skill_md = dir.join("SKILL.md");
        if !skill_md.is_file() {
            continue;
        }
        let Ok(content) = std::fs::read_to_string(&skill_md) else {
            continue;
        };
        let (fm_name, fm_desc) = parse_frontmatter(&content);
        let fallback_name = dir
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("unnamed")
            .to_string();
        let skill_name = fm_name.unwrap_or(fallback_name);
        let disabled_in_cfg = source == "managed" && load_disabled_skills().contains(&skill_name);
        let enabled = !disabled_in_cfg && !dir.join(".disabled").exists();
        out.push(DiscoveredSkill {
            name: skill_name,
            description: fm_desc.unwrap_or_default(),
            source,
            dir,
            enabled,
            revision: sha256_short(content.as_bytes()),
            content,
        });
    }
    out
}

fn discover_all(workdir: &Path) -> BTreeMap<String, DiscoveredSkill> {
    let mut by_name: BTreeMap<String, DiscoveredSkill> = BTreeMap::new();
    let roots = [
        (workdir.join(".agents").join("skills"), "project"),
        (managed_skills_root(), "managed"),
        (global_skills_root(), "global"),
    ];
    for (root, source) in roots {
        for skill in scan_root(&root, source) {
            by_name.entry(skill.name.clone()).or_insert(skill);
        }
    }
    by_name
}

fn collect_related_files(dir: &Path) -> Vec<String> {
    let mut files = Vec::new();
    for entry in WalkDir::new(dir).max_depth(4).into_iter().flatten() {
        if !entry.file_type().is_file() {
            continue;
        }
        let Ok(rel) = entry.path().strip_prefix(dir) else {
            continue;
        };
        let rel_str = rel.to_string_lossy().replace('\\', "/");
        if rel_str == "SKILL.md" || rel_str.starts_with('.') {
            continue;
        }
        files.push(rel_str);
    }
    files.sort();
    files
}

fn validate_skill_name(name: &str) -> Result<(), String> {
    if name.is_empty()
        || name.len() > 80
        || name.contains('/')
        || name.contains('\\')
        || name.contains("..")
    {
        return Err(format!("invalid skill name: {name}"));
    }
    Ok(())
}

fn skill_entry_path(s: &DiscoveredSkill) -> String {
    let dir_name = s
        .dir
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or(&s.name);
    if s.source == "project" {
        format!(".agents/skills/{dir_name}/SKILL.md")
    } else {
        format!("skills/{dir_name}/SKILL.md")
    }
}

pub async fn handle_list_agent_skills(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let skills: Vec<Value> = discover_all(workdir)
        .into_values()
        .filter(|s| s.enabled)
        .map(|s| {
            let entry_path = skill_entry_path(&s);
            let related_files = collect_related_files(&s.dir);
            json!({
                "name": s.name,
                "description": s.description,
                "source": s.source,
                "entry_path": entry_path,
                "related_files": related_files,
                "enabled": s.enabled,
                "revision": s.revision,
            })
        })
        .collect();
    let sources = vec![
        json!({ "source": "project", "path": workdir.join(".agents").join("skills").to_string_lossy() }),
        json!({ "source": "managed", "path": managed_skills_root().to_string_lossy() }),
        json!({ "source": "global", "path": global_skills_root().to_string_lossy() }),
    ];
    ExecutorResult::ok(
        &cmd.id,
        json!({ "sources": sources, "skills": skills, "warnings": [] }),
    )
}

pub async fn handle_activate_agent_skill(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "activate_agent_skill requires name",
        );
    };
    let all = discover_all(workdir);
    let Some(skill) = all.get(name) else {
        return ExecutorResult::err(
            &cmd.id,
            "skill_not_found",
            format!("skill not found: {name}"),
        );
    };
    if !skill.enabled {
        return ExecutorResult::err(
            &cmd.id,
            "skill_disabled",
            format!("skill is disabled: {name}"),
        );
    }
    let related = collect_related_files(&skill.dir);
    let source_path = skill
        .dir
        .parent()
        .unwrap_or(&skill.dir)
        .to_string_lossy()
        .to_string();
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "name": skill.name,
            "description": skill.description,
            "source": skill.source,
            "source_path": source_path,
            "entry_path": skill_entry_path(skill),
            "revision": skill.revision,
            "content": skill.content,
            "bytes": skill.content.len(),
            "related_files": related,
        }),
    )
}

pub async fn handle_read_agent_skill_file(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "read_agent_skill_file requires name",
        );
    };
    let Some(rel) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "read_agent_skill_file requires path",
        );
    };
    if rel.starts_with('/') || rel.split(['/', '\\']).any(|c| c == "..") {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_path",
            "related skill file path must stay within the skill directory",
        );
    }
    let all = discover_all(workdir);
    let Some(skill) = all.get(name) else {
        return ExecutorResult::err(
            &cmd.id,
            "skill_not_found",
            format!("skill not found: {name}"),
        );
    };
    let full = skill.dir.join(rel);
    match std::fs::read(&full) {
        Ok(bytes) => {
            let truncated = bytes.len() > MAX_RELATED_FILE_BYTES;
            let slice = &bytes[..bytes.len().min(MAX_RELATED_FILE_BYTES)];
            let source_path = skill
                .dir
                .parent()
                .unwrap_or(&skill.dir)
                .to_string_lossy()
                .to_string();
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "name": skill.name,
                    "source": skill.source,
                    "source_path": source_path,
                    "path": rel,
                    "content": String::from_utf8_lossy(slice),
                    "bytes": bytes.len(),
                    "truncated": truncated,
                }),
            )
        }
        Err(err) => ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to read skill file {rel}: {err}"),
        ),
    }
}

fn load_disabled_skills() -> HashSet<String> {
    std::fs::read_to_string(agent_config_root().join("config.json"))
        .ok()
        .and_then(|raw| serde_json::from_str::<Value>(&raw).ok())
        .and_then(|v| v.get("skills")?.get("disabled")?.as_array().cloned())
        .map(|arr| arr.into_iter().filter_map(|v| v.as_str().map(str::to_string)).collect())
        .unwrap_or_default()
}

fn save_disabled_skills(disabled: &HashSet<String>) {
    let cfg_dir = agent_config_root();
    let _ = std::fs::create_dir_all(&cfg_dir);
    let cfg_path = cfg_dir.join("config.json");
    let mut val: Value = std::fs::read_to_string(&cfg_path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_else(|| json!({ "version": 1 }));
    let mut sorted: Vec<String> = disabled.iter().cloned().collect();
    sorted.sort();
    if let Some(obj) = val.as_object_mut() {
        obj.entry("version").or_insert(json!(1));
        if let Some(so) = obj.entry("skills").or_insert_with(|| json!({})).as_object_mut() {
            so.insert("disabled".into(), json!(sorted));
        }
    }
    if let Ok(text) = serde_json::to_string_pretty(&val) {
        let _ = std::fs::write(&cfg_path, format!("{text}\n"));
    }
}

fn skill_revision(content: &str, enabled: bool) -> String {
    let prefix = if enabled { b"enabled\0".as_slice() } else { b"disabled\0".as_slice() };
    let mut h = Sha256::new();
    h.update(prefix);
    h.update(content.as_bytes());
    format!("{:x}", h.finalize())
}

fn build_managed_skill_row(name: &str, dir: &Path, content: &str, disabled: &HashSet<String>) -> Value {
    let configured = !disabled.contains(name) && !dir.join(".disabled").exists();
    let global_on = std::fs::read_to_string(agent_config_root().join("config.json"))
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v.get("skills")?.get("enabled")?.as_bool())
        .unwrap_or(true);
    let enabled = global_on && configured;
    let (_, desc) = parse_frontmatter(content);
    let related = collect_related_files(dir);
    let rev = skill_revision(content, configured);
    json!({
        "name": name,
        "description": desc.unwrap_or_default(),
        "source": "managed",
        "enabled": enabled,
        "configured_enabled": configured,
        "revision": rev,
        "content": content,
        "entry_path": format!("skills/{name}/SKILL.md"),
        "related_files": related,
        "has_assets": !related.is_empty(),
    })
}

pub async fn handle_manage_agent_skill(
    cmd: &ExecutorCommand,
    _workdir: &Path,
) -> ExecutorResult {
    if cmd.op == "ui.skill.manage" && cmd.session_id.is_some() {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", "ui.skill.manage must not include session_id");
    }
    let Some(action) = cmd.args.get("action").and_then(Value::as_str) else {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", "agent_skill.manage requires action");
    };
    let root = managed_skills_root();
    let mut disabled = load_disabled_skills();
    match action {
        "list" => {
            let rows: Vec<Value> = scan_root(&root, "managed")
                .into_iter()
                .map(|s| build_managed_skill_row(&s.name, &s.dir, &s.content, &disabled))
                .collect();
            ExecutorResult::ok(&cmd.id, json!({ "skills": rows, "invalid_entries": 0, "truncated": false }))
        }
        "validate" => {
            let content = cmd.args.get("content").and_then(Value::as_str).unwrap_or("");
            let (name, desc) = parse_frontmatter(content);
            let valid = desc.is_some();
            ExecutorResult::ok(&cmd.id, json!({ "valid": valid, "name": name, "description": desc }))
        }
        "get" | "create" | "stage" | "update" | "enable" | "disable" | "delete" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("action '{action}' requires name"));
            };
            if let Err(msg) = validate_skill_name(name) {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", msg);
            }
            let dir = root.join(name);
            let skill_md = dir.join("SKILL.md");
            match action {
                "get" => match std::fs::read_to_string(&skill_md) {
                    Ok(content) => {
                        let row = build_managed_skill_row(name, &dir, &content, &disabled);
                        ExecutorResult::ok(&cmd.id, json!({ "name": name, "enabled": row["enabled"], "revision": row["revision"], "content": content, "skill": row }))
                    }
                    Err(_) => ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", format!("managed skill not found: {name}")),
                },
                "create" | "stage" => {
                    if dir.exists() || skill_md.exists() {
                        return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("Managed Skill already exists: {name}"));
                    }
                    let Some(content) = cmd.args.get("content").and_then(Value::as_str) else {
                        return ExecutorResult::err_typed(&cmd.id, "ValueError", "create requires content");
                    };
                    if parse_frontmatter(content).1.is_none() {
                        return ExecutorResult::err_typed(&cmd.id, "ValueError", "SKILL.md requires valid frontmatter with description");
                    }
                    if action == "stage" {
                        if disabled.contains(name) {
                            return ExecutorResult::err_typed(&cmd.id, "ValueError", "Target Skill has an existing disabled setting");
                        }
                        disabled.insert(name.to_string());
                        save_disabled_skills(&disabled);
                    }
                    if let Err(err) = std::fs::create_dir_all(&dir).and_then(|_| std::fs::write(&skill_md, content)) {
                        return ExecutorResult::err(&cmd.id, "io_error", err.to_string());
                    }
                    let row = build_managed_skill_row(name, &dir, content, &disabled);
                    ExecutorResult::ok(&cmd.id, json!({ "action": action, "name": name, "status": "created", "revision": row["revision"], "skill": row }))
                }
                _ => {
                    let Ok(existing) = std::fs::read_to_string(&skill_md) else {
                        return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", format!("managed skill not found: {name}"));
                    };
                    let prev_row = build_managed_skill_row(name, &dir, &existing, &disabled);
                    if let Some(exp) = cmd.args.get("expected_revision").and_then(Value::as_str) {
                        if exp != prev_row["revision"].as_str().unwrap_or("") {
                            return ExecutorResult::err_typed(&cmd.id, "ValueError", "Skill changed; reload before editing");
                        }
                    }
                    match action {
                        "update" => {
                            let Some(content) = cmd.args.get("content").and_then(Value::as_str) else {
                                return ExecutorResult::err_typed(&cmd.id, "ValueError", "update requires content");
                            };
                            if parse_frontmatter(content).1.is_none() {
                                return ExecutorResult::err_typed(&cmd.id, "ValueError", "SKILL.md requires valid frontmatter with description");
                            }
                            if let Err(err) = std::fs::write(&skill_md, content) {
                                return ExecutorResult::err(&cmd.id, "io_error", err.to_string());
                            }
                            let row = build_managed_skill_row(name, &dir, content, &disabled);
                            ExecutorResult::ok(&cmd.id, json!({ "action": "update", "name": name, "status": "updated", "revision": row["revision"], "skill": row }))
                        }
                        "enable" | "disable" => {
                            if action == "disable" { disabled.insert(name.to_string()); } else { disabled.remove(name); let _ = std::fs::remove_file(dir.join(".disabled")); }
                            save_disabled_skills(&disabled);
                            let row = build_managed_skill_row(name, &dir, &existing, &disabled);
                            ExecutorResult::ok(&cmd.id, json!({ "action": action, "name": name, "enabled": row["enabled"], "revision": row["revision"], "skill": row }))
                        }
                        "delete" => {
                            if cmd.args.get("entry_only").and_then(Value::as_bool).unwrap_or(false) && !collect_related_files(&dir).is_empty() {
                                return ExecutorResult::err_typed(&cmd.id, "ValueError", "Skill has auxiliary files; refusing entry_only delete");
                            }
                            let _ = std::fs::remove_dir_all(&dir);
                            if disabled.remove(name) { save_disabled_skills(&disabled); }
                            ExecutorResult::ok(&cmd.id, json!({ "action": "delete", "name": name, "deleted": true }))
                        }
                        _ => unreachable!(),
                    }
                }
            }
        }
        other => ExecutorResult::err_typed(&cmd.id, "ValueError", format!("unsupported agent_skill.manage action: {other}")),
    }
}
