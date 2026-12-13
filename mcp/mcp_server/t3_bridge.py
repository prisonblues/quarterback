"""Poll one explicitly associated local T3 thread without reading messages."""

import argparse
import json
import os
import socket
import subprocess
import sys
import time

import httpx

from .client import QuarterbackClient
from .t3 import ThreadRegistry

LIVE = {"preparing", "queued", "starting", "running", "waiting"}
STOPPED = {"idle", "completed", "interrupted", "failed", "cancelled", "rolled_back"}


def _read(*args):
    result = subprocess.run(
        ["t3", "thread", *args, "--json"],
        env={k: v for k, v in os.environ.items() if not k.startswith("QUARTERBACK_")},
        capture_output=True,
        check=True,
        timeout=15,
    )
    return json.loads(result.stdout)


def snapshot(project, thread, *, parent=None, root=None):
    rows = _read("list", "--project", project)
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError("invalid thread list")
    if parent:
        # The list CLI omits subagents. Never follow an unscoped child ID
        # across projects, or use conversation content as a task association.
        parents = [r for r in rows if r.get("threadId") == parent]
        if len(parents) != 1 or not parents[0].get("projectId") or thread == parent:
            raise ValueError("unverified parent")
        data = _read("show", "--messages", "0", thread)
        row = data.get("thread") if isinstance(data, dict) else None
        if (
            not isinstance(row, dict)
            or row.get("projectId") != parents[0]["projectId"]
            or row.get("parentThreadId") != parent
            or row.get("relationshipToParent") not in ("fork", "subagent")
        ):
            raise ValueError("unverified child")
        path = row.get("worktreePath")
        if path is not None and (not isinstance(path, str) or os.path.realpath(path) != root):
            raise PermissionError("unexpected child checkout")
        rows = [row]
    matches = [r for r in rows if r.get("threadId") == thread]
    if len(matches) != 1:
        raise ValueError("missing or ambiguous thread")
    row = matches[0]
    status = row.get("status")
    if not isinstance(status, str) or status not in LIVE | STOPPED:
        raise ValueError("unknown state")
    return status, row.get("waitingForInput") is True


def reconcile(client, body, issue, state, lease_id):
    status, needs_input = state
    if status in STOPPED:
        if lease_id:
            client.release_lease(lease_id)
        return None
    if issue:
        claims = client.claims(dict(ref_kind="issue", ref_value=str(issue), repo=body["repo"]))
        if any(c.get("session") != body["session"] for c in claims["claims"]):
            print(f"Conflict on #{issue}. Check board claims before editing.", file=sys.stderr)
    activity = "input" if needs_input else "waiting" if status == "waiting" else "working"
    # POST /lease renews the same holder and refreshes branch and activity.
    return client.lease(dict(body, ttl=120, state=activity))["lease_id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    thread = os.getenv("T3CODE_THREAD_ID", "").strip()
    parser.add_argument("--thread", default=thread, required=not thread)
    parser.add_argument("--project", default=".")
    for name in ("environment", "repo", "worktree"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--parent", help="verify a child against this listed parent thread")
    parser.add_argument("--issue", type=int)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if os.getenv("QUARTERBACK_T3_DISABLED") == "1":
        print("T3 coordination disabled", file=sys.stderr)
        return 0
    url = os.getenv("QUARTERBACK_BASE_URL", "").strip()
    token = os.getenv("QUARTERBACK_TOKEN", "").strip()
    if not url or not token:
        print("T3 coordination unavailable. Missing local board configuration.", file=sys.stderr)
        return 1
    registry = ThreadRegistry(args.environment)
    session = registry.session(args.thread)
    root = os.path.realpath(args.worktree)
    client = QuarterbackClient(url, token, key=session, session=session)
    lease_id = None
    try:
        while True:
            try:
                state = snapshot(args.project, args.thread, parent=args.parent, root=root)
                body = registry.presence(
                    args.thread,
                    os.getenv("QUARTERBACK_AGENT") or socket.gethostname().split(".")[0],
                    root,
                    allowed_checkouts={(args.repo, root)},
                )
                if args.parent:
                    body["title"] = f"T3 Code · parent {registry.session(args.parent)}"
                lease_id = reconcile(client, body, args.issue, state, lease_id)
                if args.once:
                    return 0
            except (
                OSError,
                subprocess.SubprocessError,
                ValueError,
                httpx.HTTPError,
                KeyError,
            ) as exc:
                # No raw CLI output, URLs, or response bodies in diagnostics.
                print(f"T3 coordination degraded ({type(exc).__name__})", file=sys.stderr)
                if args.once:
                    return 1
            time.sleep(30)
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
