"""`heavy-slot` (#874), run for real against a fake meminfo and a private queue. What runs is a copy
that reads its host config and its process group from a folder of ours: this host's config would
beat the settings below, and an agent running these tests would be the agent of every job.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pwd
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

_folder = tempfile.TemporaryDirectory(prefix="heavy-slot-test-")
HOST_CONFIG, GROUP_FILE = (Path(_folder.name) / name for name in ("host.conf", "cgroup"))
SCRIPT = Path(_folder.name) / "heavy-slot"
_text = (Path(__file__).resolve().parents[1] / "bin" / "heavy-slot").read_text(encoding="utf-8")
for _real, _ours in (("/etc/heavy-slot.conf", HOST_CONFIG), ("/proc/self/cgroup", GROUP_FILE)):
    assert _text.count(f'= "{_real}"') == 1
    _text = _text.replace(f'= "{_real}"', f'= "{_ours}"')
SCRIPT.write_text(_text, encoding="utf-8")
_loader = importlib.machinery.SourceFileLoader("heavy_slot", str(SCRIPT))
_spec = importlib.util.spec_from_loader("heavy_slot", _loader)
hs = importlib.util.module_from_spec(_spec)
sys.modules["heavy_slot"] = hs
_loader.exec_module(hs)

G = 1 << 30


@pytest.fixture(autouse=True)
def _no_host_config_or_group():
    yield
    HOST_CONFIG.unlink(missing_ok=True)
    GROUP_FILE.unlink(missing_ok=True)


@pytest.fixture
def box(tmp_path):
    """A 12G budget on a box with 12G available and a 2G floor."""
    meminfo = tmp_path / "meminfo"

    def set_mem(total_g: float, avail_g: float) -> None:
        meminfo.write_text(f"MemTotal: {int(total_g * 1048576)} kB\n"
                           f"MemAvailable: {int(avail_g * 1048576)} kB\n")

    set_mem(16, 12)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("HEAVY_SLOT_") and k not in hs.AGENT_KEYS}
    pinned = {"dir": str(tmp_path / "q"), "budget": "12G", "reserve": "4G", "min_free": "2G",
              "quick_reserve": "0", "quick_free": "", "quick_users": "", "agent_max": ""}
    env.update({f"HEAVY_SLOT_{k.upper()}": v for k, v in pinned.items()},
               HEAVY_SLOT_MEMINFO=str(meminfo), HOME=str(tmp_path))
    assert set(pinned) == set(hs.DEFAULTS), "pin every config key, or a default leaks in"
    return env, set_mem, tmp_path


def run(env, *args, timeout=20):
    return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True,
                          text=True, timeout=timeout)


def spawn(env, *args, **kw):
    return subprocess.Popen([sys.executable, str(SCRIPT), *args], env=env, **kw)


def hold(env, *args):
    """Start a holder; returns (process, grant) once it has been granted."""
    p = spawn(env, "hold", *args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
              stderr=subprocess.PIPE, text=True)
    line = p.stdout.readline()
    assert line, p.stderr.read()
    return p, json.loads(line)


def release(p):
    p.stdin.close()
    p.wait(timeout=10)


def queued(tmp) -> list[str]:
    return [f for f in os.listdir(tmp / "q") if f.startswith("wait-")]


def reserved(env) -> int:
    return json.loads(run(env, "status", "--json").stdout)["reserved"]


def wait_for(predicate, what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


def test_a_lone_job_gets_its_max_in_whole_units_and_sees_the_grant(box):
    env, _, _ = box
    r = run(env, "run", "--min", "2G", "--max", "7G", "--unit", "2G", "--",
            "sh", "-c", "echo $HEAVY_SLOT_GRANT_BYTES $HEAVY_SLOT_UNITS")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == [str(6 * G), "3"]


def test_the_grant_is_what_is_left_of_the_budget(box):
    env, _, _ = box
    first, _ = hold(env, "--min", "8G")
    second, grant = hold(env, "--min", "2G", "--max", "10G", "--unit", "1G")
    release(second)
    release(first)
    assert grant == {"grant_bytes": 4 * G, "units": 4}


def test_a_job_whose_min_does_not_fit_waits_says_so_once_and_runs_when_room_frees(box):
    env, _, tmp = box
    first, _ = hold(env, "--min", "10G")
    done = tmp / "done"
    waiter = spawn(env, "run", "--min", "4G", "--label", "suite", "--", "touch", str(done),
                   stderr=subprocess.PIPE, text=True)
    wait_for(lambda: len(queued(tmp)) == 1, "the run to queue")
    assert not done.exists()
    release(first)
    assert waiter.wait(timeout=15) == 0 and done.exists()
    said = waiter.stderr.read()
    assert said.count("waiting") == 1 and "suite waiting for 4.0G" in said


def test_a_small_job_does_not_overtake_a_big_one_already_waiting(box):
    env, _, tmp = box
    first, _ = hold(env, "--min", "8G", "--label", "first")
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
    big = spawn(env, "hold", "--min", "6G", "--label", "big", **pipes)
    wait_for(lambda: len(queued(tmp)) == 1, "big to queue")
    small = spawn(env, "hold", "--min", "2G", "--label", "small", **pipes)
    wait_for(lambda: len(queued(tmp)) == 2, "small to queue behind big")
    time.sleep(2 * hs.POLL_SECONDS + 0.5)  # two polls in which small could have gone
    held = [h["label"] for h in json.loads(run(env, "status", "--json").stdout)["holders"]]
    assert held == ["first"], "4G was free and small wanted 2G, but it must wait behind big"
    release(first)
    big.stdout.readline(), small.stdout.readline()
    release(big), release(small)


def test_low_memavailable_holds_a_job_back_even_inside_the_budget(box):
    env, set_mem, _ = box
    set_mem(16, 3)  # the budget is untouched, but only 3 - 2 = 1G is really free
    r = run(env, "run", "--min", "2G", "--timeout", "0.05", "--", "true")
    assert r.returncode == hs.EXIT_TIMEOUT and "MemAvailable 3.0G" in r.stderr


def test_run_becomes_its_command_which_holds_the_reservation_until_it_exits(box):
    env, _, tmp = box
    pidfile = tmp / "pid"
    job = spawn(env, "run", "--min", "4G", "--", "sh", "-c", f"echo $$ > {pidfile}; exec sleep 30")
    wait_for(lambda: pidfile.exists() and pidfile.read_text().strip(), "the command to start")
    assert int(pidfile.read_text()) == job.pid  # no wrapper: the run's pid IS the command
    assert reserved(env) == 4 * G
    job.kill()
    job.wait(timeout=10)
    assert reserved(env) == 0


@pytest.mark.parametrize(("cmd", "status"), [
    (["sh", "-c", "kill -TERM $$"], -signal.SIGTERM),
    (["sh", "-c", "exit 7"], 7),
    (["/nonexistent/tool"], 127),
])
def test_run_exits_as_its_command_does_and_leaves_no_reservation(box, cmd, status):
    env, _, tmp = box
    assert run(env, "run", "--min", "1G", "--", *cmd).returncode == status
    assert reserved(env) == 0  # a failed exec removes its file; the others end with CMD


@pytest.mark.parametrize(("budget", "want", "cap"), [
    ("12G", "13G", "12.0G"),
    ("40G", "15G", "14.0G"),  # above the box: MemTotal 16G - min_free 2G is the most ever free
])
def test_a_min_the_host_can_never_grant_is_refused_at_once(box, budget, want, cap):
    env, _, _ = box
    env["HEAVY_SLOT_BUDGET"] = budget
    r = run(env, "run", "--min", want, "--timeout", "0.05", "--", "true", timeout=5)
    assert r.returncode == hs.EXIT_NEVER and f"can ever grant ({cap})" in r.stderr


@pytest.fixture
def lanes(box):
    """The box with 4G of its 12G kept for quick jobs: (normal env, quick env, set_mem, tmp)."""
    env, set_mem, tmp = box
    env["HEAVY_SLOT_QUICK_RESERVE"] = "4G"
    set_mem(16, 14)
    return env, {**env, "HEAVY_SLOT_LANE": "quick"}, set_mem, tmp


def test_a_quick_job_gets_the_kept_memory_past_a_waiting_queue(lanes):
    env, quick, _, tmp = lanes
    first, grant = hold(env, "--min", "2G", "--max", "12G")
    assert grant["grant_bytes"] == 8 * G, "the long job must leave the kept 4G"
    waiter = spawn(env, "run", "--min", "2G", "--", "true", stderr=subprocess.DEVNULL)
    wait_for(lambda: len(queued(tmp)) == 1, "the long job to queue")
    second, grant = hold(quick, "--min", "2G", "--max", "9G")
    assert grant["grant_bytes"] == 4 * G and waiter.poll() is None
    release(second)
    release(first)
    assert waiter.wait(timeout=15) == 0


def test_quick_jobs_use_a_free_box_but_only_the_kept_memory_while_others_wait(lanes):
    env, quick, _, tmp = lanes
    first, grant = hold(quick, "--min", "2G", "--max", "10G")
    assert grant["grant_bytes"] == 10 * G, "nobody waits, so the lane may borrow"
    long = spawn(env, "run", "--min", "6G", "--", "true", stderr=subprocess.DEVNULL)
    wait_for(lambda: len(queued(tmp)) == 1, "the long job to queue")
    r = run(quick, "run", "--min", "2G", "--timeout", "0.05", "--", "true")
    assert r.returncode == hs.EXIT_TIMEOUT, "2G is free, and it belongs to the long job's turn"
    release(first)
    assert long.wait(timeout=15) == 0


def test_the_kept_memory_is_kept_in_real_free_memory_too(lanes):
    env, quick, set_mem, _ = lanes
    set_mem(16, 7)  # 7 - 2 = 5G is really free, 4G of it kept
    refused = run(env, "run", "--min", "2G", "--timeout", "0.05", "--", "true")
    assert refused.returncode == hs.EXIT_TIMEOUT and "4.0G kept for quick jobs" in refused.stderr
    assert run(quick, "run", "--min", "2G", "--timeout", "0.05", "--", "true").returncode == 0


def test_a_host_can_keep_less_real_free_memory_than_the_quick_reserve(lanes):
    env, quick, set_mem, _ = lanes
    env["HEAVY_SLOT_QUICK_FREE"] = "2G"
    set_mem(16, 7)  # 7 - 2 = 5G is really free, only 2G of it kept
    held, grant = hold(env, "--min", "1G", "--max", "12G")
    assert grant["grant_bytes"] == 3 * G
    release(held)
    set_mem(16, 14)
    held, grant = hold(env, "--min", "1G", "--max", "12G")
    assert grant["grant_bytes"] == 8 * G, "the budget still keeps the whole 4G"
    release(held)


def test_a_running_quick_job_counts_towards_the_real_memory_kept(lanes):
    env, quick, set_mem, _ = lanes
    env["HEAVY_SLOT_QUICK_FREE"] = "2G"
    first, _ = hold(quick, "--min", "2G")
    set_mem(16, 5)  # 5 - 2 = 3G is really free, and the quick job has its 2G
    second, grant = hold(env, "--min", "1G", "--max", "12G")
    assert grant["grant_bytes"] == 3 * G
    release(second)
    release(first)


def test_a_quick_job_too_big_for_the_lane_takes_its_turn_with_the_rest(lanes):
    _, quick, _, _ = lanes
    held, _ = hold(quick, "--min", "5G", "--max", "12G")
    assert reserved(quick) == 8 * G
    release(held)


def test_a_job_that_only_fits_in_the_kept_memory_is_refused_at_once(lanes):
    env, _, _, _ = lanes
    r = run(env, "run", "--min", "9G", "--", "true", timeout=5)
    assert r.returncode == hs.EXIT_NEVER and "can ever grant (8.0G)" in r.stderr


def test_a_host_that_keeps_nothing_has_one_queue(box):
    env, _, tmp = box
    first, _ = hold(env, "--min", "10G")
    waiter = spawn(env, "run", "--min", "4G", "--", "true", stderr=subprocess.DEVNULL)
    wait_for(lambda: len(queued(tmp)) == 1, "the first job to queue")
    r = run({**env, "HEAVY_SLOT_LANE": "quick"}, "run", "--min", "1G", "--timeout", "0.05",
            "--", "true")
    assert r.returncode == hs.EXIT_TIMEOUT
    release(first)
    assert waiter.wait(timeout=15) == 0


def test_only_the_named_users_may_ask_for_the_quick_lane(lanes):
    env, quick, _, _ = lanes
    long, _ = hold(env, "--min", "8G")
    me = pwd.getpwuid(os.getuid()).pw_name
    ask = ("run", "--min", "2G", "--timeout", "0.05", "--", "true")
    for users, code in ((f"ci, {me}", 0), ("someone-else", hs.EXIT_TIMEOUT)):
        assert run({**quick, "HEAVY_SLOT_QUICK_USERS": users}, *ask).returncode == code
    release(long)


@pytest.fixture
def agents(box):
    """The 12G box where one agent may hold 6G: (agent a's env, agent b's env, CI's env, tmp)."""
    env, _, tmp = box
    env["HEAVY_SLOT_AGENT_MAX"] = "6G"
    a, b = ({**env, "T3CODE_THREAD_ID": name} for name in ("thread-a", "thread-b"))
    return a, b, env, tmp


def test_one_agents_jobs_together_get_no_more_than_its_limit(agents):
    a, _, ci, _ = agents
    first, grant = hold(a, "--min", "2G", "--max", "4G")
    assert grant["grant_bytes"] == 4 * G
    second, grant = hold(a, "--min", "1G", "--max", "12G")
    assert grant["grant_bytes"] == 2 * G
    r = run(a, "run", "--min", "1G", "--timeout", "0.05", "--", "true")
    assert r.returncode == hs.EXIT_TIMEOUT and "this agent's other jobs hold all" in r.stderr
    third, grant = hold(ci, "--min", "1G", "--max", "12G")
    assert grant["grant_bytes"] == 6 * G, "a job that belongs to no agent has no such limit"
    for p in (first, second, third):
        release(p)


@pytest.mark.parametrize(("scope", "agent"), [
    ("t3code-claude-61c24c4b", "t3code-claude-61c24c4b"),
    ("t3code-codex-0a1b2c3d", "t3code-codex-0a1b2c3d"),
    ("t3code-acp-0a1b2c3d", "t3code-acp-0a1b2c3d"),
    ("t3code-terminal-0a1b2c3d", ""),
    ("app-ghostty-surface-transient-8851", ""),
])
def test_an_agent_that_names_no_thread_is_known_by_the_group_t3_started_it_in(scope, agent):
    GROUP_FILE.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                          f"app-t3code.slice/app-t3code-agents.slice/{scope}.scope\n")
    assert hs.agent_of({}) == agent
    assert hs.agent_of({"T3CODE_THREAD_ID": "thread-a"}) == "thread-a"


def test_an_agent_at_its_limit_holds_up_only_itself(agents):
    a, b, _, tmp = agents
    first, _ = hold(a, "--min", "6G")
    own = spawn(a, "run", "--min", "2G", "--", "true", stderr=subprocess.DEVNULL)
    wait_for(lambda: len(queued(tmp)) == 1, "the agent's second job to queue")
    other, grant = hold(b, "--min", "2G")
    assert grant["grant_bytes"] == 2 * G and own.poll() is None
    release(first)
    assert own.wait(timeout=15) == 0
    release(other)


def test_a_job_bigger_than_the_limit_runs_when_its_agent_holds_nothing_else(agents):
    a, _, _, tmp = agents
    small, _ = hold(a, "--min", "1G")
    big = spawn(a, "run", "--min", "8G", "--max", "12G", "--", "sh", "-c",
                'test "$HEAVY_SLOT_GRANT_BYTES" = "$0"', str(8 * G), stderr=subprocess.DEVNULL)
    wait_for(lambda: len(queued(tmp)) == 1, "the big job to queue")
    assert big.poll() is None
    release(small)
    assert big.wait(timeout=15) == 0, "it gets its min, never more"


def test_status_says_which_agent_a_job_belongs_to(agents):
    a, _, _, _ = agents
    held, _ = hold(a, "--min", "1G")
    assert "agent thread-a" in run(a, "status").stdout
    release(held)


def test_status_names_the_quick_jobs_and_what_is_kept(lanes):
    env, quick, _, _ = lanes
    held, _ = hold(quick, "--min", "1G", "--label", "guards")
    said = run(env, "status").stdout
    release(held)
    assert "grantable 8.0G  kept for quick jobs 3.0G" in said
    assert [line for line in said.splitlines() if "guards" in line and line.endswith("  quick")]


def test_a_timed_out_waiter_leaves_no_queue_entry_behind(box):
    env, _, tmp = box
    first, _ = hold(env, "--min", "10G")
    r = run(env, "run", "--min", "4G", "--timeout", "0.05", "--", "true")
    release(first)
    assert r.returncode == hs.EXIT_TIMEOUT and queued(tmp) == []


def test_queue_files_are_readable_by_other_users_whatever_the_umask(box):
    env, _, tmp = box
    old = os.umask(0o077)
    try:
        first, _ = hold(env, "--min", "2G")
    finally:
        os.umask(old)
    modes = {f: os.stat(tmp / "q" / f).st_mode & 0o777 for f in os.listdir(tmp / "q")}
    release(first)
    assert modes and set(modes.values()) == {0o644}, modes


@pytest.mark.parametrize("args", [
    ["run", "--min", "lots", "--", "true"],
    ["run", "--min", "4G", "--max", "2G", "--", "true"],
    ["run", "--min", "1G", "--"],
    ["run", "--min", "1G", "--timeout", "nan", "--", "true"],
    ["run", "--min", "1e999G", "--", "true"],
])
def test_bad_requests_are_usage_errors(box, args):
    env, _, _ = box
    assert run(env, *args, timeout=5).returncode == hs.EXIT_USAGE


def test_an_unreadable_meminfo_is_a_usage_error_not_a_traceback(box):
    env, _, tmp = box
    env["HEAVY_SLOT_MEMINFO"] = str(tmp / "missing")
    r = run(env, "run", "--min", "1G", "--", "true")
    assert r.returncode == hs.EXIT_USAGE and "cannot read MemTotal" in r.stderr


def test_a_min_is_rounded_up_to_whole_units(box):
    env, _, _ = box
    # 11G fits the 12G budget, but 11G in 5G units is 15G, which never can: refused at
    # once. Unrounded, it would wait (the grant floors to 10G) until the timeout instead.
    r = run(env, "run", "--min", "11G", "--unit", "5G", "--timeout", "0.05", "--", "true")
    assert r.returncode == hs.EXIT_NEVER


def test_the_environment_beats_the_users_file_and_the_hosts_file_beats_both(
        tmp_path, monkeypatch):
    user = tmp_path / "user.conf"
    user.write_text("reserve=8G\nmin_free=5G\nagent_max=60G\n")
    HOST_CONFIG.write_text("budget = 40G  # whole box\nagent_max = 8G\nbogus = 1\n")
    monkeypatch.setattr(hs, "USER_CONFIG", str(user))
    cfg = hs.load_config({"HEAVY_SLOT_MIN_FREE": "3G", "HEAVY_SLOT_AGENT_MAX": "60G"})
    assert (cfg["budget"], cfg["reserve"], cfg["min_free"]) == ("40G", "8G", "3G")
    assert cfg["agent_max"] == "8G", "or an agent lifts its own limit"
    assert "bogus" not in cfg


def test_the_budget_defaults_to_memtotal_minus_the_reserve():
    assert hs.budget_of({"budget": "", "reserve": "12G"}, 61 * G) == 49 * G
    assert hs.budget_of({"budget": "30G", "reserve": "12G"}, 61 * G) == 30 * G


def _signal_masks(cmd, env, ignore_int):
    def setup():
        signal.signal(signal.SIGINT, signal.SIG_IGN if ignore_int else signal.SIG_DFL)
    out = subprocess.run(cmd, env=env, capture_output=True, text=True, preexec_fn=setup,
                         timeout=20).stdout
    return [line for line in out.splitlines() if line.startswith(("SigIgn", "SigCgt"))]


@pytest.mark.parametrize("ignore_int", [False, True])
def test_the_command_gets_the_signal_dispositions_a_plain_launch_would(box, ignore_int):
    """`run` is as transparent as subprocess: what the caller ignored stays ignored, and the
    two signals CPython ignores at start-up go back to default."""
    env, _, _ = box
    probe = ["grep", "^Sig\\(Ign\\|Cgt\\)", "/proc/self/status"]
    via_run = _signal_masks([sys.executable, str(SCRIPT), "run", "--min", "1G", "--", *probe],
                            env, ignore_int)
    assert via_run and via_run == _signal_masks(probe, env, ignore_int)


def test_a_caller_that_closed_stderr_still_gets_its_place_and_its_grant(box):
    """With fd 2 closed, sys.stderr is None, and the "waiting" message must not go to
    stdout, which is where the caller reads the grant."""
    env, _, tmp = box
    first, _ = hold(env, "--min", "10G")
    waiter = spawn(env, "hold", "--min", "4G", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                   preexec_fn=lambda: os.close(2))
    wait_for(lambda: len(queued(tmp)) == 1, "the waiter to queue")
    time.sleep(hs.POLL_SECONDS + 0.5)  # past its "waiting" message
    release(first)
    assert json.loads(waiter.stdout.readline())["grant_bytes"] == 4 * G
    release(waiter)
