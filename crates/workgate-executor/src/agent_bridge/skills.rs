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

fn sha256_short(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    format!("{:x}", h.finalize())[..16].to_string()
}

fn managed_skills_root() -> PathBuf {
    if let Ok(custom) = std::env::var("WORKGATE_MANAGED_SKILLS_DIR") {
        if !custom.trim().is_empty() {
            return PathBuf::from(custom);
        }
    }
    if let Ok(agent_dir) = std::env::var("WORKGATE_AGENT_CONFIG_DIR") {
        if !agent_dir.trim().is_empty() {
            return PathBuf::from(agent_dir).join("skills");
        }
    }
    if let Ok(state_dir) = std::env::var("WORKGATE_STATE_DIR") {
        if !state_dir.trim().is_empty() {
            return PathBuf::from(state_dir).join("skills");
        }
    }
    dirs_home()
        .join(".local")
        .join("state")
        .join("workgate")
        .join("skills")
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
    let mut name = None;
    let mut desc = None;
    for line in lines {
        if line.trim() == "---" {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            let val = v.trim().trim_matches('"').trim_matches('\'').to_string();
            match k.trim() {
                "name" if !val.is_empty() => name = Some(val),
                "description" if !val.is_empty() => desc = Some(val),
                _ => {}
            }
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
        let enabled = !dir.join(".disabled").exists();
        out.push(DiscoveredSkill {
            name: fm_name.unwrap_or(fallback_name),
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

pub async fn handle_manage_agent_skill(
    cmd: &ExecutorCommand,
    _workdir: &Path,
) -> ExecutorResult {
    let Some(action) = cmd.args.get("action").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "agent_skill.manage requires action",
        );
    };
    let root = managed_skills_root();
    match action {
        "list" => {
            let rows: Vec<Value> = scan_root(&root, "managed")
                .into_iter()
                .map(|s| {
                    json!({
                        "name": s.name,
                        "description": s.description,
                        "enabled": s.enabled,
                        "revision": s.revision,
                    })
                })
                .collect();
            ExecutorResult::ok(&cmd.id, json!({ "skills": rows }))
        }
        "validate" => {
            let content = cmd
                .args
                .get("content")
                .and_then(Value::as_str)
                .unwrap_or("");
            let (name, desc) = parse_frontmatter(content);
            let valid = name.is_some() && desc.is_some();
            ExecutorResult::ok(
                &cmd.id,
                json!({ "valid": valid, "name": name, "description": desc }),
            )
        }
        "get" | "create" | "update" | "enable" | "disable" | "delete" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_args",
                    format!("agent_skill.manage action '{action}' requires name"),
                );
            };
            if let Err(msg) = validate_skill_name(name) {
                return ExecutorResult::err(&cmd.id, "invalid_args", msg);
            }
            let dir = root.join(name);
            let skill_md = dir.join("SKILL.md");
            match action {
                "get" => match std::fs::read_to_string(&skill_md) {
                    Ok(content) => ExecutorResult::ok(
                        &cmd.id,
                        json!({
                            "name": name,
                            "enabled": !dir.join(".disabled").exists(),
                            "revision": sha256_short(content.as_bytes()),
                            "content": content,
                        }),
                    ),
                    Err(_) => ExecutorResult::err(
                        &cmd.id,
                        "skill_not_found",
                        format!("managed skill not found: {name}"),
                    ),
                },
                "create" => {
                    if skill_md.exists() {
                        return ExecutorResult::err(
                            &cmd.id,
                            "already_exists",
                            format!("managed skill already exists: {name}"),
                        );
                    }
                    let Some(content) = cmd.args.get("content").and_then(Value::as_str) else {
                        return ExecutorResult::err(&cmd.id, "invalid_args", "create requires content");
                    };
                    if let Err(err) = std::fs::create_dir_all(&dir)
                        .and_then(|_| std::fs::write(&skill_md, content))
                    {
                        return ExecutorResult::err(&cmd.id, "io_error", err.to_string());
                    }
                    ExecutorResult::ok(
                        &cmd.id,
                        json!({
                            "name": name,
                            "status": "created",
                            "revision": sha256_short(content.as_bytes()),
                        }),
                    )
                }
                "update" => {
                    let Ok(existing) = std::fs::read_to_string(&skill_md) else {
                        return ExecutorResult::err(
                            &cmd.id,
                            "skill_not_found",
                            format!("managed skill not found: {name}"),
                        );
                    };
                    let cur_rev = sha256_short(existing.as_bytes());
                    if let Some(exp) = cmd.args.get("expected_revision").and_then(Value::as_str) {
                        if exp != cur_rev {
                            return ExecutorResult::err(
                                &cmd.id,
                                "revision_mismatch",
                                format!("expected revision {exp}, current is {cur_rev}"),
                            );
                        }
                    }
                    let Some(content) = cmd.args.get("content").and_then(Value::as_str) else {
                        return ExecutorResult::err(&cmd.id, "invalid_args", "update requires content");
                    };
                    if let Err(err) = std::fs::write(&skill_md, content) {
                        return ExecutorResult::err(&cmd.id, "io_error", err.to_string());
                    }
                    ExecutorResult::ok(
                        &cmd.id,
                        json!({
                            "name": name,
                            "status": "updated",
                            "revision": sha256_short(content.as_bytes()),
                        }),
                    )
                }
                "enable" => {
                    let _ = std::fs::remove_file(dir.join(".disabled"));
                    ExecutorResult::ok(&cmd.id, json!({ "name": name, "enabled": true }))
                }
                "disable" => {
                    let _ = std::fs::write(dir.join(".disabled"), b"");
                    ExecutorResult::ok(&cmd.id, json!({ "name": name, "enabled": false }))
                }
                "delete" => {
                    let _ = std::fs::remove_dir_all(&dir);
                    ExecutorResult::ok(&cmd.id, json!({ "name": name, "deleted": true }))
                }
                _ => unreachable!(),
            }
        }
        other => {
            let _ = HashSet::<&str>::new();
            ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                format!("unsupported agent_skill.manage action: {other}"),
            )
        }
    }
}
