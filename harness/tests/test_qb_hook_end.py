"""`qb-hook`'s ending: what the board is told when a session stops (#277).

The lifecycle hook is where "the session is over" is *observed*, and until now the
only thing it did about that was hand off a transcript. Two consequences, both
measured on real fleets rather than reasoned about:

* **The release rode on the upload.** `handoff` is what released the lease, and it
  ran only when a blob had been pushed — so a session with no readable
  transcript, or a 45s upload timing out on a huge JSONL, never released anything
  and sat on the board as a live agent until its TTL ran out.
* **`/clear` said nothing at all.** Claude Code fires `SessionEnd` with
  `reason: clear` and then `SessionStart` with a NEW session id, and the hook
  treated that exactly like a normal exit — so the claims the previous
  conversation took stayed live under a conversation with no memory of them
  (#263).

These drive the real script as a subprocess against a stub `qb-env` and a stub
`curl`, which is the only way to see what it would have SENT. The alternative —
asserting on the text of the file — is what `test_claude_wiring.py` does for the
dispatch switch, and it cannot tell a branch that is present from one that runs.

Run: pytest harness/tests
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _path_sandbox  # noqa: E402

BIN = Path(__file__).resolve().parents[1] / "bin"
HOOK = BIN / "qb-hook"

#: What `qb-hook` shells out to — the list `test_qb_hook_shared_tree.py` already
#: keeps, for the same reason it keeps one: symlinked by name, so that a `qb-*`
#: this hook can reach is reachable only when a test put it there.
HOOK_TOOLS = ("jq", "curl", "git", "timeout", "sed", "grep", "sort", "tr", "cat",
              "date", "stat", "basename", "dirname", "cut", "sha256sum", "bash",
              "sh", "mktemp", "tail", "head", "python3", "rm", "mkdir", "mv",
              "printf", "env", "uname", "wc", "awk", "id", "readlink", "paste")

# jq and curl are not incidental: the hook exits 0 without either, so a sandbox
# missing one would run every test below against a hook that no-op'd and report
# green. The flake's `worktree-tests` installs both for exactly this reason.
pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="qb-hook is bash and parses its payload with jq",
)


class Hooked:
    """A copy of `qb-hook` with a stub board beside it and a stub curl in front."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.bin = tmp_path / "hookbin"
        self.bin.mkdir()
        (self.bin / "qb-hook").write_bytes(HOOK.read_bytes())
        (self.bin / "qb-hook").chmod(0o755)
        # `qb-env` is found BESIDE the script — the hook walks the symlink chain
        # one link at a time looking for it — so a copy in a directory of our own
        # is the seam that decides which board it thinks it has.
        (self.bin / "qb-env").write_text(
            "qb_load_config() {\n"
            "  QUARTERBACK_BASE_URL=http://board.test\n"
            "  QUARTERBACK_AGENT=testbox\n"
            "}\n"
            "qb_resolve_token() { QUARTERBACK_TOKEN=tok-test; return 0; }\n"
        )

        self.stub = tmp_path / "stub"
        self.stub.mkdir()
        self.calls = tmp_path / "curl.log"
        # One line per call, arguments NUL-free and whitespace-joined: every
        # assertion below is a substring test on a URL or a JSON body, and the
        # hook never puts a newline in either.
        (self.stub / "curl").write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> {self.calls}\n'
            "exit 0\n"
        )
        (self.stub / "curl").chmod(0o755)

        # `qb-mode`, silent, stubbed for EVERY fixture here rather than by the
        # tests that care — `test_qb_hook_shared_tree.py`'s `Guarded` learned this
        # the hard way (#473): without it, whether a composed note carries #178's
        # mode line is decided by whether the box running the suite has `qb-mode`
        # installed. The PATH below now makes the installed one absent, so a hook
        # that starts consulting it reads a silent answer rather than the host's.
        (self.stub / "qb-mode").write_text('#!/bin/sh\nprintf \'{"label":null}\'\n')
        (self.stub / "qb-mode").chmod(0o755)

        # A cwd that is deliberately not a git checkout: `repo` and `branch` then
        # stay empty and the hook makes no git subprocesses, which is one less
        # thing between the payload and the call under test.
        self.cwd = tmp_path / "notarepo"
        self.cwd.mkdir()
        self.run_dir = tmp_path / "run"
        self.run_dir.mkdir()

    def env(self, **over) -> dict:
        """The hook's whole environment, built where the other half is (#528).

        The `PATH` used to be `self.stub` followed by whatever the developer had,
        which made `test_no_qb_catchup_on_path_is_not_an_error` a test of the
        opposite of its name: `command -v qb-catchup` found the INSTALLED one and
        ran it — measured, one real invocation per run — so the fail-open branch
        it is named for was never taken. The stub directory plus a toolbox of
        named binaries makes the absence real, and `${0%/*}/qb-catchup` cannot
        put it back because the hook under test is a copy in `hookbin/`.

        `HOME` was already pointed here, which is why this file made no board
        calls; the rest of the credential surface (`$XDG_CONFIG_HOME`,
        `$QUARTERBACK_*` inherited from the shell) was not, and `qb-env` resolves
        `${QUARTERBACK_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/…}`.
        """
        over.setdefault("XDG_RUNTIME_DIR", str(self.run_dir))
        env = _path_sandbox.sandbox_env(
            self.root, self.stub, tools=HOOK_TOOLS, **over)
        # The developer's own multiplexer, out — unless a test asked for one.
        # "There is no tmux here" is a state several of these assert on.
        for pane in ("TMUX", "TMUX_PANE"):
            if pane not in over:
                env.pop(pane, None)
        return env

    def fire(self, event: str, env: dict | None = None, **payload):
        body = {"session_id": "sid-1", "cwd": str(self.cwd),
                "transcript_path": "", **payload}
        got = subprocess.run([str(self.bin / "qb-hook"), event],
                             input=json.dumps(body), capture_output=True, text=True,
                             env=env or self.env(), timeout=60)
        assert got.returncode == 0, got.stderr  # fail-open, by contract
        return got

    def sent(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def to(self, path: str) -> list[str]:
        return [c for c in self.sent() if f"http://board.test{path}" in c]

    def wait_for(self, predicate, seconds: float = 5.0) -> bool:
        """Backgrounded work — the hook fires and forgets some calls, and a test
        that read the log once would be racing it."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False


@pytest.fixture
def hook(tmp_path):
    return Hooked(tmp_path)


# ------------------------------------------------------------------ SessionEnd


def test_a_session_that_ends_is_ended_on_the_board(hook):
    hook.fire("SessionEnd", reason="other")
    ended = hook.to("/session/end")
    assert len(ended) == 1, hook.sent()
    assert '"session":"sid-1"' in ended[0]
    assert '"reason":"finished"' in ended[0]


def test_a_clear_is_reported_as_a_context_reset(hook):
    """#263. `/clear` gives the pane a fresh conversation with no memory of the
    previous one, and the previous one's claims used to stay live. The hook is
    the only thing that sees this happen — Claude Code names the reason, and the
    session id in the payload is still the OLD one, which is exactly the key the
    claims were taken under."""
    hook.fire("SessionEnd", reason="clear")
    ended = hook.to("/session/end")
    assert len(ended) == 1, hook.sent()
    assert '"reason":"context_reset"' in ended[0]
    assert '"session":"sid-1"' in ended[0]


def test_a_reason_the_board_does_not_know_is_not_forwarded(hook):
    """The board's vocabulary is closed, and this hook is fail-open — so a 422 it
    swallowed would leave the session unended for the sake of a label. Anything
    that is not `clear` is the session going away, which is `finished`."""
    hook.fire("SessionEnd", reason="some-future-reason")
    assert '"reason":"finished"' in hook.to("/session/end")[0]


def test_a_claude_code_that_sends_no_reason_still_ends_the_session(hook):
    hook.fire("SessionEnd")
    assert '"reason":"finished"' in hook.to("/session/end")[0]


def test_the_ending_does_not_ride_on_the_transcript_upload(hook):
    """The bug the swap from `handoff` to `snapshot` fixes. `transcript_path` is
    empty here — no blob, nothing to hand off — and that used to mean the lease
    was never released at all and the pane read as a live agent for its whole
    TTL. The two facts are independent and are now two calls."""
    hook.fire("SessionEnd", reason="other", transcript_path="")
    assert hook.to("/handoff") == []
    assert len(hook.to("/session/end")) == 1


def test_the_presence_post_names_an_unusual_ending_and_not_an_ordinary_one(hook):
    """A parenthesis on every session's last line would be the noisiest thing on
    the board; a `/clear` that reads like a finish is a wrong one."""
    hook.fire("SessionEnd", reason="clear")
    assert any("context_reset" in c for c in hook.to("/post"))

    second = hook.root / "second"
    second.mkdir()
    other = Hooked(second)
    other.fire("SessionEnd", reason="other")
    posts = other.to("/post")
    assert posts and not any("finished" in c for c in posts)


# ---------------------------------------------------------------- SessionStart


def test_a_new_conversation_in_the_same_pane_ends_the_one_before_it(hook):
    """The backstop for the endings nothing observed — a killed pane, a crashed
    CLI, a hook that could not reach the board at the time. Keyed on the INSTANCE
    because that is what a seat keeps across a restart: "the seat is the identity;
    the conversation is the worker"."""
    env = hook.env(QUARTERBACK_INSTANCE="seat-4")
    hook.fire("SessionStart", env=env, session_id="sid-old")
    assert hook.to("/session/end") == []  # nothing was there before it

    hook.fire("SessionStart", env=env, session_id="sid-new")
    ended = hook.to("/session/end")
    assert len(ended) == 1, hook.sent()
    assert '"session":"sid-old"' in ended[0]
    # `superseded`, not `context_reset`: all this knows is that a different
    # conversation is now in this pane. SessionEnd knows why, and fires first.
    assert '"reason":"superseded"' in ended[0]


def test_the_same_session_starting_again_ends_nothing(hook):
    """A resume, or a second SessionStart for one conversation. Ending the
    session that is starting would release the claims it is about to rely on."""
    env = hook.env(QUARTERBACK_INSTANCE="seat-5")
    hook.fire("SessionStart", env=env, session_id="sid-same")
    hook.fire("SessionStart", env=env, session_id="sid-same")
    assert hook.to("/session/end") == []


def test_a_session_with_no_instance_never_supersedes_anything(hook):
    """Without QUARTERBACK_INSTANCE the instance IS the session-id prefix, so the
    record is per-session and can never hold a different one. Nothing on this
    fleet sets the variable — `qb-seats` unsets it (#540) — so this is the case
    every session is in, and it is why #263's release still only reaches a pane
    somebody pinned by hand. Inventing a pane identity where the environment
    offers none would let two unrelated sessions end each other, which is worse
    than the bug: see the INSTANCE block in `qb-hook` for the two environment
    values that look like a pane and are not."""
    hook.fire("SessionStart", session_id="aaaaaaaa-1")
    hook.fire("SessionStart", session_id="bbbbbbbb-2")
    assert hook.to("/session/end") == []


def test_the_pane_is_stamped_with_its_session_so_a_button_can_end_it(hook):
    """Nothing stamped a pane with its session id, which #266 names as the honest
    limit of what a fleet view can act on. `qb-seat-click`'s ✕ reads this stamp to
    end the agent before it kills the pane."""
    tmux_log = hook.root / "tmux.log"
    (hook.stub / "tmux").write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {tmux_log}\n'
        "exit 0\n")
    (hook.stub / "tmux").chmod(0o755)

    hook.fire("SessionStart", env=hook.env(TMUX="/tmp/sock,1,0", TMUX_PANE="%7"),
              session_id="sid-pane")
    assert hook.wait_for(
        lambda: tmux_log.exists() and "@qb_session sid-pane" in tmux_log.read_text()
    ), tmux_log.read_text() if tmux_log.exists() else "tmux was never called"


# ---------------------------------------------------------------------------
# Acting on the origin-moved signal (#83)
#
# A merge through the forge is the one route that leaves the MERGING agent
# stale: `gh pr merge` creates the commit server-side and runs no local push, so
# nothing local moves and the session that landed the work is the one behind.
# The hook already watches Bash calls for `git push`; this is the same seam.


def stub_catchup(h: Hooked, text: str = "  ✓ proj (main) — fast-forwarded 4 commit(s)") -> Path:
    """A qb-catchup on PATH that prints and records that it ran."""
    log = h.root / "catchup.calls"
    (h.stub / "qb-catchup").write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {log}\n'
        f'printf "%s\\n" {json.dumps(text)}\n')
    (h.stub / "qb-catchup").chmod(0o755)
    return log


def merged(h: Hooked, env=None, command="gh pr merge 428 --repo o/r --merge"):
    return h.fire("PostToolUse", env=env, tool_name="Bash",
                  tool_input={"command": command})


def test_a_merge_through_the_forge_catches_this_machine_up(tmp_path):
    """The trigger this issue is actually about. `git push` already had a reflex
    here; a forge-side merge had none, and it is the common route."""
    h = Hooked(tmp_path)
    log = stub_catchup(h)
    got = merged(h)

    assert log.exists(), "a merge did not run the catch-up"
    assert "-C" in log.read_text(), "the catch-up was not told which checkout"
    assert "a merge landed" in got.stdout, got.stdout
    assert "fast-forwarded 4 commit(s)" in got.stdout, "the report is the point"


def test_the_report_is_one_json_document_and_not_two(tmp_path):
    """`hookSpecificOutput` is a stream specified to carry ONE object, and the
    courier already wrote to this stdout. Emitting a second alongside it drops
    one silently, and only when both fire in the same tool call — so the notes
    are accumulated and written once."""
    h = Hooked(tmp_path)
    stub_catchup(h)
    got = merged(h)

    assert got.stdout.strip(), "nothing was written at all"
    parsed = json.loads(got.stdout)          # raises if a second object follows
    assert parsed["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "a merge landed" in parsed["hookSpecificOutput"]["additionalContext"]


def test_an_ordinary_bash_call_catches_nothing_up(tmp_path):
    """This runs on every tool call in every session. A sweep that fired on
    unrelated commands would be a git fetch per `ls`."""
    h = Hooked(tmp_path)
    log = stub_catchup(h)
    got = h.fire("PostToolUse", tool_name="Bash", tool_input={"command": "ls -la"})

    assert not log.exists(), "an unrelated command ran the catch-up"
    assert got.stdout.strip() == "", got.stdout


def test_a_merge_of_something_else_is_not_a_pr_merge(tmp_path):
    """`git merge` is a local operation that moves nothing on the remote, and
    the matcher has to tell it from `gh pr merge`."""
    h = Hooked(tmp_path)
    log = stub_catchup(h)
    h.fire("PostToolUse", tool_name="Bash", tool_input={"command": "git merge origin/main"})
    assert not log.exists(), "a local git merge was mistaken for a forge merge"


def test_the_knob_turns_the_catch_up_off(tmp_path):
    """It rewrites checkouts, so it has to be refusable — and the refusal must
    leave the rest of the hook working."""
    h = Hooked(tmp_path)
    log = stub_catchup(h)
    got = merged(h, env=h.env(QB_CATCHUP="0"))

    assert not log.exists(), "QB_CATCHUP=0 still ran it"
    assert got.stdout.strip() == "", got.stdout


def test_a_catch_up_that_says_nothing_adds_no_note(tmp_path):
    """A sweep where every worktree was already current has nothing to report,
    and an empty advisory is worse than none."""
    h = Hooked(tmp_path)
    (h.stub / "qb-catchup").write_text("#!/bin/sh\nexit 0\n")
    (h.stub / "qb-catchup").chmod(0o755)
    got = merged(h)
    assert got.stdout.strip() == "", got.stdout


def test_no_qb_catchup_on_path_is_not_an_error(tmp_path):
    """A fleet member on an older harness has no such command, and the hook is
    fail-open by contract — #422's shape is a remedy the stale thing cannot
    perform."""
    h = Hooked(tmp_path)
    got = merged(h)                      # no stub installed
    assert got.returncode == 0
    assert got.stdout.strip() == "", got.stdout


# --------------------------------------------- SessionStart's `source` (#263)
#
# The hook never read it. `grep -n source` over the script found only comments,
# which is #263's item 1 — so every start looked alike, including the two that
# are opposites: a `clear` is a conversation that remembers nothing of the one
# before it, and a `resume` is the same conversation continuing.


def test_a_clearing_start_reports_the_ending_as_a_context_reset(hook):
    """`superseded` says only that something else is here now. When Claude Code
    has told us it was a `/clear` we can say the truer thing, and the board keeps
    the two apart on the lease it stamps."""
    env = hook.env(QUARTERBACK_INSTANCE="seat-6")
    hook.fire("SessionStart", env=env, session_id="sid-old", source="startup")
    hook.fire("SessionStart", env=env, session_id="sid-new", source="clear")

    ended = hook.to("/session/end")
    assert len(ended) == 1, hook.sent()
    assert '"session":"sid-old"' in ended[0]
    assert '"reason":"context_reset"' in ended[0]


def test_a_source_the_hook_does_not_know_still_supersedes(hook):
    """`compact` and `fork` both carry memory forward, and an older Claude Code
    sends no source at all. None of them is a context reset, and every one of
    them still means a different conversation is in this pane — which is exactly
    what `superseded` claims and all it claims."""
    for source in ("compact", "fork", None):
        root = hook.root / f"case-{source}"
        root.mkdir()
        h = Hooked(root)
        env = h.env(QUARTERBACK_INSTANCE="seat-7")
        h.fire("SessionStart", env=env, session_id="sid-old", source="startup")
        payload = {} if source is None else {"source": source}
        h.fire("SessionStart", env=env, session_id="sid-new", **payload)
        ended = h.to("/session/end")
        assert len(ended) == 1, (source, h.sent())
        assert '"reason":"superseded"' in ended[0], source


def test_a_resume_hands_nothing_back(hook):
    """The cure that would be worse than the disease. Releasing a resumed
    session's claims is #263 with the sign flipped, and it is refused twice
    over: the source says `resume`, and a resume reuses the session id."""
    env = hook.env(QUARTERBACK_INSTANCE="seat-8")
    hook.fire("SessionStart", env=env, session_id="sid-same", source="startup")
    hook.fire("SessionStart", env=env, session_id="sid-same", source="resume")
    assert hook.to("/session/end") == []


def test_the_child_session_marker_is_not_a_sub_agent_marker(hook):
    """This test used to assert the opposite, and it was WRONG in the direction
    that matters (#146).

    It read `CLAUDE_CODE_CHILD_SESSION` as "a Task sub-agent is starting" and
    required the supersede to be refused for it. That variable is set on EVERY
    hook Claude Code runs — measured 2026-09-06 on 2.1.258 by starting a CLI with
    the entire parent environment stripped and reading what its SessionStart hook
    was handed: a session with no parent at all, and the variable is `1`. It
    means "spawned by Claude Code". A hook that refuses on it refuses every event
    there is, which is what the first cut of the pane mechanism shipped: the pane
    file was never written and #146 and #263 stayed open with a green suite.

    What actually protects a sub-agent's parent is that a sub-agent does not fire
    `SessionStart` at all (measured: one launched produced one SessionStart, the
    main session's, and one SubagentStop carrying the same id), and that if one
    did it would carry the PARENT's session id and fail the `prev != sid`
    comparison. `test_qb_hook_pane.py` pins both."""
    env = hook.env(QUARTERBACK_INSTANCE="seat-9", CLAUDE_CODE_CHILD_SESSION="1")
    hook.fire("SessionStart", env=env, session_id="sid-parent", source="startup")
    hook.fire("SessionStart", env=env, session_id="sid-new", source="clear")

    ended = hook.to("/session/end")
    assert len(ended) == 1, hook.sent()
    assert '"reason":"context_reset"' in ended[0]


def test_t3_thread_owns_identity_and_history(hook):
    import hashlib

    thread = "thread-α"
    wire = json.dumps(["zeus", thread]).encode()
    session = "t3-" + hashlib.sha256(wire).hexdigest()[:32]
    env = hook.env(T3CODE_THREAD_ID=thread, QUARTERBACK_T3_ENVIRONMENT="zeus",
                   QUARTERBACK_INSTANCE="shared")
    transcript = hook.root / "private.jsonl"
    transcript.write_text('{"type":"ai-title","aiTitle":"private subject"}\n')
    for native in ("claude-one", "claude-two"):
        for event in ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd"):
            hook.fire(event, env, session_id=native, transcript_path=str(transcript),
                      prompt="Implement the new private subject feature")
    leases = hook.to("/lease")
    assert leases
    for line in leases:
        assert f"X-Agent-Instance: {session}" in line
        assert f'"session":"{session}"' in line
        assert '"ttl":120' in line
    assert not hook.to("/blob")
    assert not hook.to("/session/end")
    assert not any("private" in call for call in hook.sent())


def test_disabled_t3_does_not_post(hook):
    hook.fire("SessionStart", hook.env(T3CODE_THREAD_ID="thread", QUARTERBACK_T3_DISABLED="1"))
    assert not hook.sent()
