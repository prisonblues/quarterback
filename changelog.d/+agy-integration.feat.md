# Wire Antigravity (`agy`) into quarterback directly and via T3 Code

Antigravity (`agy`) previously had no hook dialect, no MCP/hook wiring script, and no
default session-id resolution in harness CLI tools — leaving direct `agy` and T3 Code's
Antigravity provider invisible to the board unless configured by hand.

### What changed

- **`qb-hook --format agy`**: Added Antigravity protojson hook support (`SessionStart`,
  `PreInvocation` turn-start and mid-turn pending-note delivery, `PreToolUse` shared-tree
  and shared-stash guards on `run_command` plus `invoke_subagent` tracking, `PostToolUse`
  heartbeat/ask courier/push publish/merge catch-up, and `Stop`). Mid-turn `PostToolUse`
  notes spool to a per-session runtime file and inject on the next `PreInvocation` so tool
  results are never clobbered.
- **`qb-agy-setup` & `harness/agy/`**: Added `hooks-fragment.json`, an Antigravity
  `quarterback` workflow skill (`quarterback-workflow.md`), and `qb-agy-setup` (`--check`,
  `--print-fragment`, `--mcp auto|always|never`) that wires `~/.gemini/config/hooks.json`,
  `~/.gemini/config/mcp_config.json`, and T3 Code's per-provider
  `~/.t3/userdata/providers/antigravity/*/config/hooks.json`.
- **Unified T3 & Antigravity identity**: Exported `QUARTERBACK_T3_ENVIRONMENT` from
  `qb-mcp` (and added `board.t3Environment` + `agy.*` options in `harness/hm-module.nix`),
  added `ANTIGRAVITY_CONVERSATION_ID` fallback in `mcp_server.server.resolve_session()`,
  and updated `qbdata.py`, `worktree-lock`, `worktree-holder`, `qb-stage`, and the claim/
  status CLI tools to resolve T3 scoped sessions and `ANTIGRAVITY_CONVERSATION_ID`.
