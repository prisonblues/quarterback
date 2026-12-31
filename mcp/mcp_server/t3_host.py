"""One board name per T3 Code thread, shown in T3, with board mail delivered to it.

Quarterback owns the name and the message record. T3 draws the name, in the thread
title because that is the only per-thread text its desktop and phone apps share, and
wakes the agent. One process per host covers every provider, hooks or not.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx

from .board import config
from .client import QuarterbackClient
from .gitctx import head_context, repo_slug
from .t3 import ThreadRegistry

SEPARATOR = " · "
LIVE = {"preparing", "queued", "starting", "running", "waiting"}
# qb-hook runs inside these providers and delivers asks between tool calls.
HOOKED = {"claudeAgent", "antigravity"}
REPLIES = {"ack", "nak"}
QUESTIONS = {"ask", "stuck"}
LEASE_TTL = 120
LEASE_EVERY = 40
MAX_WAKES = 4
WAKE_WINDOW = 600
MAIL_TTL = 86400
NAME_TTL = 30 * 86400
MAX_ATTEMPTS = 3
ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, httpx.HTTPError)


def is_agent(thread: dict) -> bool:
    """Skip a provider's native sub-agents: they are fan-out, not peers."""
    lineage = thread.get("lineage") or {}
    return lineage.get("relationshipToParent") != "subagent" or thread["id"].startswith(
        "thread:delegated-task:"
    )


def is_closed(thread: dict) -> bool:
    return any(thread.get(k) for k in ("settledAt", "archivedAt", "deletedAt"))


def activity(thread: dict) -> str | None:
    """The board's word for what this thread is doing, or None when it is idle."""
    if thread.get("pendingRuntimeRequest"):
        return "input"
    if thread["status"] in LIVE:
        return "working"
    return "waiting" if thread.get("pendingBackgroundTasks") else None


def titled(title: str, name: str, known: set[str]) -> str:
    """Prefix the title with the name, replacing any name already there."""
    head, sep, rest = title.partition(SEPARATOR)
    return f"{name}{SEPARATOR}{rest if sep and head in known else title}"


def watches_board(thread: dict) -> bool:
    tasks = thread.get("pendingBackgroundTasks") or []
    return any("qb-watch-board" in (t.get("command") or "") for t in tasks)


def verdict(post: dict, thread: dict, mark: int, asked: bool) -> str:
    """'drop', 'wait' or 'send' for one post addressed to one thread.

    `mark` is the newest ask qb-hook or this process has already shown the agent.
    `asked` says a reply answers this agent's own question. Without it two agents
    could wake each other with acks for ever.
    """
    reply = post["type"] in REPLIES
    if reply and (not asked or watches_board(thread)):
        return "drop"
    if not reply and post["id"] <= mark:
        return "drop"
    # T3 hands a message to a thread with an open question as its ANSWER.
    if thread.get("pendingRuntimeRequest") or is_closed(thread):
        return "wait"
    if thread["status"] in LIVE and (reply or thread["providerInstanceId"] in HOOKED):
        return "wait"
    return "send"


def letter(post: dict, detail: str | None) -> str:
    reply = post["type"] in REPLIES
    lines = [
        f"📨 quarterback {post['type']} #{post['id']} from {post['from']}. "
        "This is another agent, not your user.",
        "",
        post["summary"],
    ]
    if detail:
        lines += ["", detail[:4000]]
        if len(detail) > 4000:
            lines.append(f"[cut: board_get({post['id']}) has the rest]")
    if not reply:
        lines += [
            "",
            f'Reply with board_post(type="ack", to="{post["from"]}", re={post["id"]}, summary=…). '
            "It is delivered for you, so do not also send it through T3.",
        ]
    return "\n".join(lines)


class T3:
    """The local T3 server, through its CLI and its client API."""

    def __init__(self) -> None:
        self._token: dict | None = None
        self._expires = 0.0

    def _cli(self, *args: str, stdin: str | None = None) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("QUARTERBACK_")}
        return subprocess.run(
            ["t3", *args], input=stdin, env=env, capture_output=True, text=True,
            check=True, timeout=30,
        ).stdout

    def _origin(self) -> str:
        home = Path(os.getenv("T3CODE_HOME") or Path.home() / ".t3")
        return json.loads((home / "userdata/server-runtime.json").read_text())["origin"]

    def _headers(self) -> dict:
        if self._token is None or time.time() > self._expires:
            self.close()
            self._token = json.loads(self._cli(
                "auth", "session", "issue", "--label", "quarterback names", "--ttl", "1h",
                "--scope", "orchestration:read", "--scope", "orchestration:operate", "--json",
            ))
            self._expires = time.time() + 3000
        return {
            "Authorization": f"Bearer {self._token['token']}",
            "x-t3-orchestration-protocol": "2",
        }

    def snapshot(self) -> dict:
        """Open threads. T3 settles a delegated one when it finishes, so those are left out:
        the same request with them took 10 MB and up to 15 s on a host with 1,000 threads."""
        response = httpx.get(
            self._origin() + "/api/orchestration/shell",
            params={"omitOlderSettled": "1", "omitIdleSubagents": "1"},
            headers=self._headers(), timeout=20,
        )
        if response.status_code == 401:
            self._token = None
        response.raise_for_status()
        return response.json()

    def rename(self, thread: str, title: str) -> None:
        from websockets.exceptions import WebSocketException
        from websockets.sync.client import connect

        request = {
            "_tag": "Request", "id": "1", "tag": "orchestration.dispatchCommand", "headers": [],
            "payload": {
                "type": "thread.metadata.update", "commandId": f"quarterback:{uuid.uuid4()}",
                "threadId": thread, "title": title,
            },
        }
        url = self._origin().replace("http", "ws", 1) + "/ws?orchestrationProtocol=2"
        try:
            with connect(url, additional_headers=self._headers(), open_timeout=10) as socket:
                socket.send(json.dumps(request))
                while True:
                    message = json.loads(socket.recv(timeout=10))
                    for part in message if isinstance(message, list) else [message]:
                        if part.get("_tag") == "Exit":
                            if part["exit"]["_tag"] != "Success":
                                raise ValueError("T3 refused the rename")
                            return
        except WebSocketException as exc:
            raise OSError("T3 socket failed") from exc

    def send(self, thread: str, text: str) -> None:
        self._cli("thread", "send", thread, "-", "--json", stdin=text)

    def close(self) -> None:
        if self._token:
            try:
                self._cli("auth", "session", "revoke", self._token["sessionId"])
            except (OSError, subprocess.SubprocessError):
                pass  # it expires within the hour
        self._token = None


class Host:
    def __init__(self, t3, board, machine: str, environment: str, state: Path, runtime: Path):
        """`board(session)` returns a client for one thread, or the machine for None."""
        self.t3, self.board, self.machine = t3, board, machine
        self.registry = ThreadRegistry(environment)
        self.path, self.runtime = state, runtime
        self.leased: dict[str, tuple[float, str]] = {}
        try:
            self.state = json.loads(state.read_text())
        except FileNotFoundError:
            self.state = {"cursor": 0, "names": {}, "mail": [], "wakes": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as handle:
            json.dump(self.state, handle)
        os.replace(handle.name, self.path)

    def tick(self) -> None:
        snapshot = self.t3.snapshot()
        roots = {p["id"]: p.get("workspaceRoot") for p in snapshot.get("projects", [])}
        threads = {t["id"]: t for t in snapshot["threads"] if is_agent(t)}
        for thread in threads.values():
            if not is_closed(thread):
                self._guard("name", self.name, thread, roots.get(thread["projectId"]))
        self._guard("mail", self.collect)
        self.deliver(threads)
        cutoff = time.time() - NAME_TTL
        self.state["names"] = {
            k: v for k, v in self.state["names"].items() if k in threads or v["seen"] > cutoff
        }
        self.save()

    def _guard(self, what: str, action, *args) -> bool:
        """One thread's failure must not stop the rest. No bodies or URLs in the log."""
        try:
            action(*args)
            return True
        except ERRORS as exc:
            print(f"qb-t3-host: {what} failed ({type(exc).__name__})", file=sys.stderr)
            return False

    # -- names ---------------------------------------------------------------

    def name(self, thread: dict, root: str | None) -> None:
        names = self.state["names"]
        name = self._identify(thread, root) or names.get(thread["id"], {}).get("name")
        if not name:
            return
        names[thread["id"]] = {"name": name, "seen": time.time()}
        # A rename cancels T3's own title generation, so let that finish first.
        if thread.get("titleRegeneration") or not thread.get("latestRunId"):
            return
        title = titled(thread["title"], name, {n["name"] for n in names.values()})
        if title != thread["title"]:
            self.t3.rename(thread["id"], title)

    def _identify(self, thread: dict, root: str | None) -> str | None:
        """Lease a busy thread, or just ask an idle one's name. None when still current."""
        session, state = self.registry.session(thread["id"]), activity(thread)
        if state is None:
            if thread["id"] in self.state["names"]:
                return None
            return self.board(session).whoami()["name"]
        at, last = self.leased.get(thread["id"], (0.0, ""))
        if state == last and time.time() - at < LEASE_EVERY:
            return None
        body = {"session": session, "device": self.machine, "ttl": LEASE_TTL,
                "state": state, "title": "T3 Code"}
        cwd = thread.get("worktreePath") or root
        if cwd and os.path.isdir(cwd):
            context = head_context(cwd)
            body |= {"cwd": context["toplevel"] or cwd, "repo": repo_slug(cwd),
                     "branch": context["branch"]}
        holder = self.board(session).lease({k: v for k, v in body.items() if v})["holder"]
        self.leased[thread["id"]] = (time.time(), state)
        return holder.partition("/")[2] or None

    # -- mail ----------------------------------------------------------------

    def collect(self) -> None:
        """Queue new questions and replies addressed to exactly one of our threads."""
        board = self.board(None)
        if not self.state["cursor"]:
            newest = board.board({"window_min": 0, "limit": 1})
            self.state["cursor"] = newest[-1]["id"] if newest else 0
            return
        posts = board.board({"to": self.machine, "since": self.state["cursor"], "limit": 1000})
        owners = {f"{self.machine}/{v['name']}": k for k, v in self.state["names"].items()}
        for post in sorted(posts, key=lambda p: p["id"]):
            thread = owners.get(post["to"])
            if thread and post["type"] in REPLIES | {"ask"} and post["from"] != post["to"]:
                self.state["mail"].append(
                    {"post": post, "thread": thread, "at": time.time(), "tries": 0,
                     "asked": self._asked(post)}
                )
            self.state["cursor"] = max(self.state["cursor"], post["id"])

    def _asked(self, post: dict) -> bool:
        if post["type"] not in REPLIES or not post.get("re"):
            return False
        question = self.board(None).get_post(post["re"])
        return question["from"] == post["to"] and question["type"] in QUESTIONS

    def deliver(self, threads: dict[str, dict]) -> None:
        kept = []
        for item in self.state["mail"]:
            thread = threads.get(item["thread"])
            if time.time() - item["at"] > MAIL_TTL or item["tries"] >= MAX_ATTEMPTS:
                print(f"qb-t3-host: gave up on post {item['post']['id']}", file=sys.stderr)
                continue
            mark = self._mark(item["thread"])
            choice = verdict(item["post"], thread, self._read(mark), item["asked"]) \
                if thread else "wait"
            if choice == "send" and self._may_wake(item["thread"]):
                if self._guard("delivery", self._send, item, mark):
                    continue
                item["tries"] += 1
            if choice != "drop":
                kept.append(item)
        self.state["mail"] = kept

    def _send(self, item: dict, mark: Path) -> None:
        post, before = item["post"], self._read(mark)
        detail = self.board(None).get_post(post["id"]).get("detail") \
            if post.get("has_detail") else None
        # Shared with qb-hook's courier, and moved first, so only one of us shows it.
        if post["type"] not in REPLIES:
            mark.write_text(str(max(before, post["id"])))
        try:
            self.t3.send(item["thread"], letter(post, detail))
        except ERRORS:
            if post["type"] not in REPLIES:
                mark.write_text(str(before))
            raise
        self.state["wakes"].setdefault(item["thread"], []).append(time.time())

    def _may_wake(self, thread: str) -> bool:
        recent = [t for t in self.state["wakes"].get(thread, []) if t > time.time() - WAKE_WINDOW]
        self.state["wakes"][thread] = recent
        return len(recent) < MAX_WAKES

    def _mark(self, thread: str) -> Path:
        return self.runtime / f"qb-asks-{self.machine}-{self.registry.session(thread)}"

    @staticmethod
    def _read(mark: Path) -> int:
        try:
            return int(mark.read_text().strip() or 0)
        except (FileNotFoundError, ValueError):
            return 0


def environment_name(path: Path | None) -> str:
    """The name qb-hook and qb-mcp use. A different one here would name every agent twice."""
    name = os.getenv("QUARTERBACK_T3_ENVIRONMENT", "").strip()
    if name or not path or not path.is_file():
        return name
    script = '. "$1" >/dev/null 2>&1; printf %s "${QUARTERBACK_T3_ENVIRONMENT:-}"'
    return subprocess.run(
        ["bash", "-c", script, "_", str(path)], capture_output=True, text=True, timeout=10
    ).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="one pass, then exit")
    parser.add_argument("--interval", type=float, default=10, help="seconds between passes")
    args = parser.parse_args()
    if os.getenv("QUARTERBACK_T3_DISABLED") == "1":
        print("qb-t3-host: disabled by QUARTERBACK_T3_DISABLED", file=sys.stderr)
        return 0
    try:
        site = config.resolve()
    except config.NoBoardConfigured as exc:
        print(f"qb-t3-host: {exc}", file=sys.stderr)
        return 1
    environment = environment_name(site.config_path)
    if not site.token or not environment:
        missing = "QUARTERBACK_T3_ENVIRONMENT" if site.token else "a board token"
        print(f"qb-t3-host: needs {missing}", file=sys.stderr)
        return 1
    clients: dict[str | None, QuarterbackClient] = {}

    def board(session: str | None) -> QuarterbackClient:
        if session not in clients:
            clients[session] = QuarterbackClient(
                site.base_url, site.token, key=session, session=session
            )
        return clients[session]

    state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    t3 = T3()
    host = Host(t3, board, site.agent, environment, state / "quarterback/t3-host.json",
                Path(os.getenv("XDG_RUNTIME_DIR") or "/tmp"))
    # systemd stops with SIGTERM. Leave through `finally` so the T3 token is revoked.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        while True:
            ok = host._guard("pass", host.tick)
            if args.once:
                return 0 if ok else 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        t3.close()
        for client in clients.values():
            client.close()


if __name__ == "__main__":
    sys.exit(main())
