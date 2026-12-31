import json
from pathlib import Path

import pytest
from mcp_server.t3 import ThreadRegistry
from mcp_server.t3_host import Host, environment_name, is_agent, titled, verdict


def thread(id="t1", **over):
    return {
        "id": id, "projectId": "p", "title": "Fix the parser", "status": "completed",
        "providerInstanceId": "codex", "latestRunId": "run", "lineage": {}, **over,
    }


def post(id=10, type="ask", to="zeus/amber-otter", **over):
    return {"id": id, "type": type, "to": to, "from": "zeus/coral-lynx",
            "summary": "which parser?", "re": None, "has_detail": False, **over}


class FakeT3:
    def __init__(self, *threads):
        self.threads, self.renames, self.sent, self.broken = list(threads), [], [], False

    def snapshot(self):
        return {"projects": [{"id": "p", "workspaceRoot": None}], "threads": self.threads}

    def rename(self, id, title):
        self.renames.append((id, title))
        next(t for t in self.threads if t["id"] == id)["title"] = title

    def send(self, id, text):
        if self.broken:
            raise OSError("down")
        self.sent.append((id, text))


class FakeBoard:
    """One board shared by every client `board(session)` hands out."""

    def __init__(self, names):
        self.names, self.posts, self.leases = names, [post(id=1, to=None, type="note")], []

    def __call__(self, session):
        self.session = session
        return self

    def whoami(self):
        return {"name": self.names[self.session]}

    def lease(self, body):
        self.leases.append(body)
        return {"holder": f"zeus/{self.names[body['session']]}"}

    def board(self, params):
        if "since" not in params:
            return self.posts[-1:]
        return [p for p in self.posts if p["id"] > params["since"] and p["to"]]

    def get_post(self, id):
        return next(p for p in self.posts if p["id"] == id)


@pytest.fixture
def make(tmp_path):
    def build(*threads, names=("amber-otter", "coral-lynx")):
        key = ThreadRegistry("zeus").session
        board = FakeBoard({key(t["id"]): n for t, n in zip(threads, names, strict=False)})
        t3 = FakeT3(*threads)
        host = Host(t3, board, "zeus", "zeus", tmp_path / "state.json", tmp_path)
        host.tick()
        return host, t3, board
    return build


def test_every_provider_gets_its_name_in_the_title(make):
    _, t3, board = make(thread(), thread("t2", providerInstanceId="antigravity", status="running"))
    assert [t["title"] for t in t3.threads] == [
        "amber-otter · Fix the parser", "coral-lynx · Fix the parser"]
    assert [lease["state"] for lease in board.leases] == ["working"]


def test_a_settled_title_is_not_rewritten_every_pass(make):
    host, t3, _ = make(thread())
    host.tick()
    assert len(t3.renames) == 1


def test_a_new_name_replaces_the_old_one_and_keeps_the_users_title():
    known = {"amber-otter"}
    assert titled("amber-otter · Fix it", "coral-lynx", known) == "coral-lynx · Fix it"
    assert titled("Phase 2 · Fix it", "coral-lynx", known) == "coral-lynx · Phase 2 · Fix it"


def test_renaming_waits_for_t3_to_generate_the_title(make):
    pending = thread(titleRegeneration={"requestId": "r"})
    host, t3, _ = make(pending)
    assert t3.renames == []
    pending |= {"titleRegeneration": None, "title": "Generated"}
    host.tick()
    assert t3.renames == [("t1", "amber-otter · Generated")]


def test_native_subagents_are_not_named_but_delegated_threads_are():
    child = {"relationshipToParent": "subagent"}
    assert not is_agent(thread("native", lineage=child))
    assert is_agent(thread("thread:delegated-task:x", lineage=child))


def test_an_ask_wakes_an_idle_thread_once(make):
    host, t3, board = make(thread())
    board.posts.append(post())
    host.tick()
    host.tick()
    assert [id for id, _ in t3.sent] == ["t1"]
    assert "zeus/coral-lynx" in t3.sent[0][1] and "which parser?" in t3.sent[0][1]


def test_mail_for_a_finished_delegate_waits_until_the_thread_is_open_again(make):
    host, t3, board = make(thread())
    finished, t3.threads = t3.threads, []
    board.posts.append(post())
    host.tick()
    assert t3.sent == [] and len(host.state["mail"]) == 1
    t3.threads = finished
    host.tick()
    assert [id for id, _ in t3.sent] == ["t1"]


def test_an_ask_the_hook_already_showed_is_not_sent_again(make):
    host, t3, board = make(thread(providerInstanceId="claudeAgent", status="running"))
    board.posts.append(post())
    host.tick()
    assert t3.sent == [] and len(host.state["mail"]) == 1
    host._mark("t1").write_text("10")  # what qb-hook writes
    t3.threads[0]["status"] = "completed"
    host.tick()
    assert t3.sent == [] and host.state["mail"] == []


def test_delivery_moves_the_cursor_the_hook_reads(make):
    host, _, board = make(thread())
    board.posts.append(post())
    host.tick()
    assert host._mark("t1").read_text() == "10"


def test_a_failed_send_puts_the_cursor_back_and_is_retried(make):
    host, t3, board = make(thread())
    board.posts.append(post())
    t3.broken = True
    host.tick()
    assert host._read(host._mark("t1")) == 0
    t3.broken = False
    host.tick()
    assert len(t3.sent) == 1


def test_mail_never_answers_a_question_meant_for_the_user():
    asking = thread(pendingRuntimeRequest={"kind": "question"})
    assert verdict(post(), asking, 0, False) == "wait"


def test_a_settled_thread_is_not_woken():
    assert verdict(post(), thread(settledAt="2026-12-31"), 0, False) == "wait"


def test_a_busy_thread_without_hooks_is_sent_its_mail():
    assert verdict(post(), thread(status="running"), 0, False) == "send"


def test_a_reply_wakes_only_the_agent_that_asked(make):
    host, t3, board = make(thread())
    board.posts += [
        {**post(id=10, to="zeus/coral-lynx"), "from": "zeus/amber-otter"},
        post(id=11, type="ack", re=10, summary="the new one"),
        post(id=12, type="ack", re=11, summary="thanks"),
    ]
    host.tick()
    assert len(t3.sent) == 1 and "the new one" in t3.sent[0][1]
    assert host.state["mail"] == []


def test_a_reply_is_left_to_the_agents_own_watcher():
    watching = thread(pendingBackgroundTasks=[{"command": "qb-watch-board --re 10"}])
    assert verdict(post(type="ack"), watching, 0, True) == "drop"


def test_a_thread_is_woken_at_most_four_times_in_the_window(make):
    host, t3, board = make(thread())
    board.posts += [post(id=i) for i in range(10, 16)]
    host.tick()
    assert len(t3.sent) == 4 and len(host.state["mail"]) == 2


def test_mail_from_before_the_first_pass_is_not_replayed(tmp_path):
    key = ThreadRegistry("zeus").session("t1")
    board, t3 = FakeBoard({key: "amber-otter"}), FakeT3(thread())
    board.posts.append(post())
    host = Host(t3, board, "zeus", "zeus", tmp_path / "s.json", tmp_path)
    host.tick()
    host.tick()
    assert t3.sent == []


def test_waiting_mail_survives_a_restart(make, tmp_path):
    host, t3, board = make(thread(pendingRuntimeRequest={"kind": "question"}))
    board.posts.append(post())
    host.tick()
    assert len(json.loads((tmp_path / "state.json").read_text())["mail"]) == 1
    t3.threads[0]["pendingRuntimeRequest"] = None
    Host(t3, board, "zeus", "zeus", tmp_path / "state.json", tmp_path).tick()
    assert len(t3.sent) == 1


def test_one_broken_thread_does_not_stop_the_others(make):
    _, t3, _ = make(thread("unknown"), thread("t2"), names=("amber-otter",))
    assert t3.renames == [("unknown", "amber-otter · Fix the parser")]


def test_the_environment_name_comes_from_the_site_file(tmp_path, monkeypatch):
    monkeypatch.delenv("QUARTERBACK_T3_ENVIRONMENT", raising=False)
    site = tmp_path / "config"
    site.write_text("QUARTERBACK_T3_ENVIRONMENT='zeus'\n")
    assert environment_name(site) == "zeus"
    assert environment_name(tmp_path / "absent") == ""


def test_the_cursor_file_is_the_one_qb_hook_uses(make):
    hook = Path(__file__).parents[2] / "harness/bin/qb-hook"
    assert 'mark="${XDG_RUNTIME_DIR:-/tmp}/qb-asks-$AGENT-$INSTANCE"' in hook.read_text()
    host, _, _ = make(thread())
    session = ThreadRegistry("zeus").session("t1")
    assert host._mark("t1").name == f"qb-asks-zeus-{session}"
