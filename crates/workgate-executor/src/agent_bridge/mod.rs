//! L1 Agent Bridge domain services (Skills + stdio MCP).

pub mod mcp;
pub mod skills;
pub mod ui_admin;

pub use mcp::{
    handle_mcp_call_tool, handle_mcp_list_servers, handle_mcp_list_tools,
    handle_mcp_manage, StdioMcpRegistry,
};
pub use skills::{
    handle_activate_agent_skill, handle_list_agent_skills,
    handle_manage_agent_skill, handle_read_agent_skill_file,
};
pub use ui_admin::{handle_ui_mcp_auth, handle_ui_mcp_test, handle_ui_skill_files};
