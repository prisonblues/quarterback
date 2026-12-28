# `harness/agy/` — the Antigravity (`agy`) configuration the harness owns

Two files, mirroring `harness/claude/`:

- **`hooks-fragment.json`** — the Antigravity lifecycle hook spec (`quarterback` top-level
  key) that wires `qb-hook --format agy` into `~/.gemini/config/hooks.json` and any T3 Code
  Antigravity provider directories (`~/.t3/userdata/providers/antigravity/*/config/hooks.json`).
  `qb-agy-setup` merges it idempotently; `qb-agy-setup --print-fragment` prints it with
  `@QB_HOOK@` resolved.
- **`quarterback-workflow.md`** — Antigravity skill (`SKILL.md` with YAML frontmatter)
  teaching the agent how to use the board. `programs.quarterback-harness.agy.workflowDoc`
  links it into `~/.gemini/config/skills/quarterback/SKILL.md`, which both direct `agy` and
  T3 Code's Antigravity provider (`skills.json` inherits `~/.gemini/config/skills`) discover.

## Why T3 Code needs `hooks.json` wired too

T3 Code launches `agy acp` with `--gemini-dir ~/.t3/userdata/providers/antigravity/<hash>`.
T3 already symlinks `<gemini-dir>/config/mcp_config.json` to `~/.gemini/config/mcp_config.json`
and inherits `~/.gemini/config/skills`, so MCP and skills work in both modes from one copy.
T3 does not symlink `hooks.json`, so `qb-agy-setup` links (or merges, if a regular file with
other hooks already exists) `hooks.json` into each T3 Antigravity provider config directory.
