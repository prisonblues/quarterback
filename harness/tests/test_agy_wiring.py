"""Antigravity (`agy`) direct + T3 Code wiring, hook dialect, and session parity.

Covers:
1. `harness/agy/hooks-fragment.json` contract and `qb-agy-setup` merging / `--check`
   for both direct `agy` (`~/.gemini/config/`) and T3 Code provider dirs
   (`~/.t3/userdata/providers/antigravity/*/config/`).
2. `qb-hook --format agy` (and camelCase payload auto-detection): strict protojson
   outputs (`injectSteps`, `decision: "deny"`, `{}`), `PostToolUse` -> `PreInvocation`
   mid-turn note spooling, `run_command` shared-tree refusal, `invoke_subagent`
   tracking, and unified T3 thread identity.
3. `qb-mcp` exporting `QUARTERBACK_T3_ENVIRONMENT`, `qbdata.default_session()`, and
   `worktree-lock --enter` accepting `ANTIGRAVITY_CONVERSATION_ID` and T3 sessions.
4. Nix package / Home Manager module / `flake.nix` sandbox coupling.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _flake_sandbox  # noqa: E402
from test_qb_hook_end import Hooked  # noqa: E402

HARNESS = Path(__file__).resolve().parent.parent
REPO_ROOT = HARNESS.parent
BIN = HARNESS / "bin"
SETUP = BIN / "qb-agy-setup"
HOOK = BIN / "qb-hook"
FRAGMENT = HARNESS / "agy" / "hooks-fragment.json"
WORKFLOW_DOC = HARNESS / "agy" / "quarterback-workflow.md"
HM_MODULE = HARNESS / "hm-module.nix"
PACKAGE_NIX = HARNESS / "package.nix"
FLAKE = REPO_ROOT / "flake.nix"
PLACEHOLDER = "@QB_HOOK@"

jq_required = pytest.mark.skipif(
    subprocess.run(["sh", "-c", "command -v jq"], capture_output=True).returncode != 0,
    reason="jq is not on PATH — qb-agy-setup and qb-hook parse JSON with it",
)


# --------------------------------------------------------------- fragment & setup


def test_fragment_has_valid_antigravity_shape_and_no_hardcoded_paths():
    text = FRAGMENT.read_text(encoding="utf-8")
    assert PLACEHOLDER in text
    assert "/nix/store" not in text
    assert "/home/" not in text

    frag = json.loads(text)
    assert list(frag.keys()) == ["quarterback"]
    qb = frag["quarterback"]
    assert set(qb.keys()) == {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"}

    # Flat handler arrays for lifecycle events
    for ev in ("SessionStart", "PreInvocation", "Stop"):
        assert isinstance(qb[ev], list) and len(qb[ev]) == 1
        assert qb[ev][0]["command"] == f"{PLACEHOLDER} --format agy {ev}"

    # Grouped matcher arrays for tool events
    assert qb["PreToolUse"][0]["matcher"] == "run_command|invoke_subagent"
    assert qb["PreToolUse"][0]["hooks"][0]["command"] == f"{PLACEHOLDER} --format agy PreToolUse"
    assert qb["PostToolUse"][0]["matcher"] == "*"
    assert qb["PostToolUse"][0]["hooks"][0]["command"] == f"{PLACEHOLDER} --format agy PostToolUse"


def test_workflow_skill_has_valid_frontmatter():
    text = WORKFLOW_DOC.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "name: quarterback\n" in text
    assert "description:" in text


@pytest.fixture
def agy_home(tmp_path):
    h = tmp_path / "home"
    (h / ".gemini" / "config").mkdir(parents=True)

    def run(*args, **env_extra):
        env = {
            **os.environ,
            "HOME": str(h),
            "XDG_CONFIG_HOME": str(h / ".config"),
            "QUARTERBACK_CONFIG": str(h / ".config" / "quarterback" / "config"),
            "QB_T3_DIR": str(h / ".t3"),
            **env_extra,
        }
        env.pop("QUARTERBACK_REPO", None)
        env.pop("GEMINI_CONFIG_DIR", None)
        return subprocess.run([str(SETUP), *args], env=env, capture_output=True, text=True)

    run.home = h
    run.hooks = h / ".gemini" / "config" / "hooks.json"
    run.mcp = h / ".gemini" / "config" / "mcp_config.json"
    run.t3 = h / ".t3"
    return run


@jq_required
def test_print_fragment_resolves_placeholder(agy_home):
    res = agy_home("--print-fragment")
    assert res.returncode == 0, res.stderr
    assert PLACEHOLDER not in res.stdout
    frag = json.loads(res.stdout)
    assert frag["quarterback"]["SessionStart"][0]["command"] == f"{HOOK} --format agy SessionStart"


@jq_required
def test_wiring_creates_hooks_and_handles_zero_byte_mcp_config(agy_home):
    # Antigravity initializes mcp_config.json as a 0-byte file.
    agy_home.mcp.write_text("")
    res = agy_home("--mcp", "always")
    assert res.returncode == 0, res.stderr
    hooks = json.loads(agy_home.hooks.read_text())
    assert "quarterback" in hooks
    mcp = json.loads(agy_home.mcp.read_text())
    assert mcp["mcpServers"]["quarterback"]["command"] == str(BIN / "qb-mcp")
    assert agy_home("--check").returncode == 0


@jq_required
def test_wiring_preserves_foreign_hooks_and_mcp_servers_and_is_idempotent(agy_home):
    agy_home.hooks.write_text(json.dumps({
        "my-linter": {"PostToolUse": [{"matcher": "run_command",
                                       "hooks": [{"type": "command", "command": "lint.sh"}]}]},
    }))
    agy_home.mcp.write_text(json.dumps({
        "mcpServers": {"other": {"command": "other-mcp", "args": []}},
    }))
    assert agy_home("--mcp", "always").returncode == 0
    hooks = json.loads(agy_home.hooks.read_text())
    assert "my-linter" in hooks and "quarterback" in hooks
    mcp = json.loads(agy_home.mcp.read_text())
    assert "other" in mcp["mcpServers"] and "quarterback" in mcp["mcpServers"]

    first_h = agy_home.hooks.read_bytes()
    first_m = agy_home.mcp.read_bytes()
    second = agy_home("--mcp", "always")
    assert second.returncode == 0
    assert second.stdout == ""
    assert agy_home.hooks.read_bytes() == first_h
    assert agy_home.mcp.read_bytes() == first_m


@jq_required
def test_wiring_links_t3_provider_dir_and_merges_existing_regular_hooks(agy_home):
    p1 = agy_home.t3 / "userdata" / "providers" / "antigravity" / "aaaa1111bbbb2222" / "config"
    p2 = agy_home.t3 / "userdata" / "providers" / "antigravity" / "cccc3333dddd4444" / "config"
    p1.mkdir(parents=True)
    p2.mkdir(parents=True)
    (p2 / "hooks.json").write_text(json.dumps({
        "custom": {"Stop": [{"type": "command", "command": "custom-stop.sh"}]},
    }))

    assert agy_home("--mcp", "always").returncode == 0
    # p1 had no hooks.json -> symlinked to ~/.gemini/config/hooks.json
    assert (p1 / "hooks.json").is_symlink()
    assert os.readlink(p1 / "hooks.json") == str(agy_home.hooks)
    assert (p1 / "mcp_config.json").is_symlink()
    # p2 had a regular hooks.json -> merged without clobbering `custom`
    assert not (p2 / "hooks.json").is_symlink()
    p2_data = json.loads((p2 / "hooks.json").read_text())
    assert "custom" in p2_data and "quarterback" in p2_data
    # --check validates both direct agy and both T3 provider dirs
    chk = agy_home("--check")
    assert chk.returncode == 0, chk.stdout
    assert "t3:aaaa1111/SessionStart" in chk.stdout
    assert "t3:cccc3333/SessionStart" in chk.stdout


@jq_required
def test_check_detects_missing_t3_hooks_disabled_entry_and_skew(agy_home):
    p1 = agy_home.t3 / "userdata" / "providers" / "antigravity" / "deadbeef00001111" / "config"
    p1.mkdir(parents=True)
    assert agy_home("--mcp", "never").returncode == 0

    # Removing T3 symlink makes --check fail with MISSING
    (p1 / "hooks.json").unlink()
    res = agy_home("--check")
    assert res.returncode == 1
    assert "MISSING" in res.stdout and "t3:deadbeef" in res.stdout

    # Restoring it passes again
    assert agy_home("--mcp", "never").returncode == 0
    assert agy_home("--check").returncode == 0

    # Disabling quarterback in hooks.json counts as MISSING
    data = json.loads(agy_home.hooks.read_text())
    data["quarterback"]["enabled"] = False
    agy_home.hooks.write_text(json.dumps(data))
    assert agy_home("--check").returncode == 1

    # Wrong hook path counts as SKEW (exit 2)
    data["quarterback"]["enabled"] = True
    data["quarterback"]["Stop"][0]["command"] = "/elsewhere/qb-hook --format agy Stop"
    agy_home.hooks.write_text(json.dumps(data))
    skew = agy_home("--check")
    assert skew.returncode == 2
    assert "SKEW" in skew.stdout


@jq_required
def test_mcp_auto_declines_without_venv_and_registers_once_venv_exists(agy_home):
    cfg = agy_home.home / ".config" / "quarterback" / "config"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(f'QUARTERBACK_REPO="{agy_home.home}/checkout"\n')
    res = agy_home("--mcp", "auto")
    assert res.returncode == 0
    assert "mcp/.venv/bin/python" in res.stderr
    assert not agy_home.mcp.exists()

    venv = agy_home.home / "checkout" / "mcp" / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text("#!/bin/sh\n")
    (venv / "python").chmod(0o755)
    assert agy_home("--mcp", "auto").returncode == 0
    assert json.loads(agy_home.mcp.read_text())["mcpServers"]["quarterback"]["command"] \
        == str(BIN / "qb-mcp")


def test_bad_arguments_and_help(agy_home):
    assert agy_home("--unknown").returncode == 64
    assert agy_home("--mcp", "maybe").returncode == 64
    assert agy_home("--t3-dir").returncode == 64
    help_res = agy_home("--help")
    assert help_res.returncode == 0
    assert "qb-agy-setup --check" in help_res.stdout


# --------------------------------------------------------------- qb-hook agy dialect


def _fire_agy(h: Hooked, event: str, payload: dict, *, env: dict | None = None,
              explicit_flag: bool = True):
    argv = [str(h.bin / "qb-hook")]
    if explicit_flag:
        argv += ["--format", "agy"]
    argv.append(event)
    body = {"conversationId": "agy-conv-1234", "cwd": str(h.cwd), **payload}
    got = subprocess.run(argv, input=json.dumps(body), capture_output=True, text=True,
                         env=env or h.env(), timeout=60)
    assert got.returncode == 0, got.stderr
    return got


@jq_required
def test_agy_session_start_injects_strict_protojson_and_leases(tmp_path):
    h = Hooked(tmp_path)
    (h.stub / "qb-mode").write_text(
        '#!/bin/sh\nprintf \'{"label":"CLEANROOM","glyph":"H","how":"own worktree"}\'\n'
    )
    (h.stub / "qb-mode").chmod(0o755)

    # Auto-detect format without --format flag too
    got = _fire_agy(h, "SessionStart", {"modelName": "gemini-4-neon"}, explicit_flag=False)
    out = json.loads(got.stdout)
    assert "hookSpecificOutput" not in out
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "CLEANROOM" in msg

    leases = h.to("/lease")
    assert len(leases) == 1
    assert '"session":"agy-conv-1234"' in leases[0]
    assert '"model":"gemini-4-neon"' in leases[0]


@jq_required
def test_agy_pre_invocation_claims_at_turn_start_and_pops_post_tool_notes_midturn(tmp_path):
    h = Hooked(tmp_path)
    (h.stub / "qb-catchup").write_text('#!/bin/sh\nprintf "  ok repo (main) — fast-forwarded 2 commit(s)\\n"\n')
    (h.stub / "qb-catchup").chmod(0o755)

    # Turn start (invocationNum: 0) posts a status claim and leases with recap
    got0 = _fire_agy(h, "PreInvocation", {
        "invocationNum": 0,
        "lastUserInput": "Investigate and fix the broken agy integration hook",
    })
    assert json.loads(got0.stdout) == {}
    posts = h.to("/post")
    assert any("Investigate and fix" in p for p in posts), posts

    # PostToolUse on `gh pr merge` must NOT emit overwriteResult/additionalContext;
    # it emits `{}` and spools the catch-up note for the next PreInvocation.
    pt = _fire_agy(h, "PostToolUse", {
        "toolCall": {"id": "call_1", "name": "run_command",
                     "args": {"CommandLine": "gh pr merge 42 --merge"}},
    })
    assert json.loads(pt.stdout) == {}

    # Next mid-turn PreInvocation (invocationNum: 1) pops the note with zero curl calls!
    calls_before = len(h.sent())
    got1 = _fire_agy(h, "PreInvocation", {"invocationNum": 1})
    out1 = json.loads(got1.stdout)
    msg = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "a merge landed" in msg and "fast-forwarded 2 commit(s)" in msg
    assert len(h.sent()) == calls_before, "mid-turn PreInvocation made unexpected board calls"

    # Second mid-turn PreInvocation sees nothing pending and returns `{}`
    got2 = _fire_agy(h, "PreInvocation", {"invocationNum": 2})
    assert json.loads(got2.stdout) == {}


@jq_required
def test_agy_pre_tool_use_denies_destructive_git_in_shared_tree_with_protojson(tmp_path):
    h = Hooked(tmp_path)
    # Copy real classifier next to qb-hook
    (h.bin / "qb-classify-command").write_bytes((BIN / "qb-classify-command").read_bytes())
    (h.bin / "qb-classify-command").chmod(0o755)

    # Create a real dirty git repo
    repo = tmp_path / "shared-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("base\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    (repo / "a.txt").write_text("peer edit\n")

    # Stub curl returns a live peer on /active
    (h.stub / "curl").write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {h.calls}\n'
        'case "$*" in *"/active"*) printf \'{"agents":[{"holder":"zeus/amber-otter"}]}\' ;; esac\n'
        "exit 0\n"
    )
    (h.stub / "curl").chmod(0o755)

    # Non-git command escapes fast with `{}` and zero curl calls
    safe = _fire_agy(h, "PreToolUse", {
        "cwd": str(repo),
        "toolCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
    })
    assert json.loads(safe.stdout) == {}
    assert h.sent() == []

    # Destructive git command is denied in Antigravity protojson schema
    denied = _fire_agy(h, "PreToolUse", {
        "cwd": str(repo),
        "toolCall": {"id": "c2", "name": "run_command", "args": {"CommandLine": "git reset --hard"}},
    })
    out = json.loads(denied.stdout)
    assert out["decision"] == "deny"
    assert "zeus/amber-otter" in out["reason"]
    assert "hookSpecificOutput" not in out


@jq_required
def test_agy_subagent_tracking_and_stop(tmp_path):
    h = Hooked(tmp_path)
    pre = _fire_agy(h, "PreToolUse", {
        "toolCall": {"id": "sub_call_99", "name": "invoke_subagent",
                     "args": {"TypeName": "research", "Role": "Codebase Researcher"}},
    })
    assert json.loads(pre.stdout) == {}
    assert h.wait_for(lambda: any("/subagent" in c and "/subagent/end" not in c for c in h.sent()))
    sub_call = [c for c in h.sent() if "/subagent" in c and "/subagent/end" not in c][0]
    assert '"agent_id":"sub_call_99"' in sub_call
    assert '"label":"research: Codebase Researcher"' in sub_call

    post = _fire_agy(h, "PostToolUse", {
        "toolCall": {"id": "sub_call_99", "name": "invoke_subagent", "args": {}},
    })
    assert json.loads(post.stdout) == {}
    assert h.wait_for(lambda: any("/subagent/end" in c for c in h.sent()))
    end_call = [c for c in h.sent() if "/subagent/end" in c][0]
    assert '"agent_id":"sub_call_99"' in end_call

    stop = _fire_agy(h, "Stop", {"terminationReason": "NO_TOOL_CALL"})
    assert json.loads(stop.stdout) == {}


@jq_required
def test_agy_under_t3_shares_thread_identity_and_hides_private_prompts(tmp_path):
    h = Hooked(tmp_path)
    thread = "4630b322-ca6a-4046-8261-3f884e2dac7e"
    expected = "t3-" + hashlib.sha256(json.dumps(["zeus", thread]).encode()).hexdigest()[:32]
    env = h.env(T3CODE_THREAD_ID=thread, QUARTERBACK_T3_ENVIRONMENT="zeus")

    for ev, extra in (
        ("SessionStart", {}),
        ("PreInvocation", {"invocationNum": 0, "lastUserInput": "Secret customer issue details"}),
        ("Stop", {"terminationReason": "NO_TOOL_CALL"}),
    ):
        _fire_agy(h, ev, extra, env=env)

    leases = h.to("/lease")
    assert leases
    for line in leases:
        assert f"X-Agent-Instance: {expected}" in line
        assert f'"session":"{expected}"' in line
        assert '"ttl":120' in line
    assert not any("Secret customer" in c for c in h.sent())


def test_qb_mcp_exports_t3_environment_from_site_config(tmp_path):
    repo = tmp_path / "repo"
    (repo / "mcp" / ".venv" / "bin").mkdir(parents=True)
    py = repo / "mcp" / ".venv" / "bin" / "python"
    py.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "sys.stdout.write(os.environ.get('QUARTERBACK_T3_ENVIRONMENT', ''))\n",
        encoding="utf-8",
    )
    py.chmod(0o755)

    cfg = tmp_path / "config"
    cfg.write_text(
        "QUARTERBACK_BASE_URL='http://127.0.0.1:1'\n"
        "QUARTERBACK_TOKEN='tok'\n"
        "QUARTERBACK_T3_ENVIRONMENT='zeus'\n",
        encoding="utf-8",
    )
    env = {**os.environ, "QUARTERBACK_CONFIG": str(cfg), "QUARTERBACK_REPO": str(repo)}
    env.pop("QUARTERBACK_T3_ENVIRONMENT", None)
    done = subprocess.run([str(BIN / "qb-mcp")], capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "zeus"


def test_worktree_lock_accepts_antigravity_and_t3_session_ids(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    markers = tmp_path / "markers"

    # Direct agy via ANTIGRAVITY_CONVERSATION_ID
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE_", "T3CODE_", "QUARTERBACK_", "ANTIGRAVITY_"))}
    env["QB_SESSION_CWD_DIR"] = str(markers)
    env["ANTIGRAVITY_CONVERSATION_ID"] = "agy-conv-9876"
    res = subprocess.run([str(BIN / "worktree-lock"), "--enter", str(repo)],
                         capture_output=True, text=True, env=env, timeout=30)
    assert res.returncode == 0, res.stderr
    assert (markers / "agy-conv-9876").read_text() == str(repo)

    # T3 scoped session takes precedence over ANTIGRAVITY_CONVERSATION_ID
    env["T3CODE_THREAD_ID"] = "t3-thread-1"
    env["QUARTERBACK_T3_ENVIRONMENT"] = "zeus"
    expected = "t3-" + hashlib.sha256(json.dumps(["zeus", "t3-thread-1"]).encode()).hexdigest()[:32]
    res2 = subprocess.run([str(BIN / "worktree-lock"), "--enter", str(repo)],
                          capture_output=True, text=True, env=env, timeout=30)
    assert res2.returncode == 0, res2.stderr
    assert (markers / expected).read_text() == str(repo)


def test_qbdata_default_session_precedence(monkeypatch):
    sys.path.insert(0, str(BIN))
    import qbdata

    for k in ("CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
              "T3CODE_THREAD_ID", "QUARTERBACK_T3_ENVIRONMENT", "QUARTERBACK_T3_DISABLED"):
        monkeypatch.delenv(k, raising=False)

    assert qbdata.default_session() is None

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-1")
    assert qbdata.default_session() == "agy-1"

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-1")
    assert qbdata.default_session() == "claude-1"

    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-1")
    monkeypatch.setenv("QUARTERBACK_T3_ENVIRONMENT", "zeus")
    expected = "t3-" + hashlib.sha256(json.dumps(["zeus", "thread-1"]).encode()).hexdigest()[:32]
    assert qbdata.default_session() == expected
    assert qbdata.instance_key() == expected


# --------------------------------------------------------------- nix & sandbox coupling


def test_package_and_module_ship_agy_wiring():
    assert (BIN / "qb-agy-setup").exists()
    pkg = PACKAGE_NIX.read_text(encoding="utf-8")
    assert re.search(r"cp -r agy \$out/share/quarterback-harness/", pkg)

    mod = HM_MODULE.read_text(encoding="utf-8")
    assert "${cfg.package}/bin/qb-agy-setup" in mod
    assert re.search(r"^\s*home\.activation\.quarterbackAgyWiring =", mod, re.MULTILINE)
    assert '(noSingleQuote "board.t3Environment" board.t3Environment)' in mod


READS = (
    "harness/agy",
    "harness/hm-module.nix",
    "harness/package.nix",
    "flake.nix",
)
CHECK_NAME = "worktree-tests"


@pytest.mark.parametrize("path", READS)
def test_worktree_flake_check_supplies_agy_reads(path: str):
    region = _flake_sandbox.check_region(FLAKE.read_text(encoding="utf-8"), CHECK_NAME)
    pairs = _flake_sandbox.copies(region)
    assert not _flake_sandbox.misdirected(pairs, prefix=""), _flake_sandbox.misdirected(pairs, prefix="")
    assert _flake_sandbox.supplied_by(path, set(pairs)), (
        f"flake.nix's {CHECK_NAME} sandbox does not supply {path}"
    )
