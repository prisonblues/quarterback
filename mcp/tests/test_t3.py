from unittest import TestCase
from unittest.mock import patch

from mcp_server.t3 import ThreadRegistry


class TestThreads(TestCase):
    def test_resume_and_handoff(self):
        registry = ThreadRegistry("env")
        session = registry.bind("thread", "codex", "one")
        self.assertEqual(session, registry.bind("thread", "claude", "two"))
        self.assertEqual(session, registry.resolve("codex", "one"))
        self.assertEqual(session, ThreadRegistry("env").session("thread"))
        self.assertIsNone(registry.resolve("claude", "one"))

    def test_distinct_threads_and_environments(self):
        registry = ThreadRegistry("env")
        session = registry.bind("parent", "codex", "one")
        self.assertNotEqual(session, registry.session("child"))
        self.assertNotEqual(session, ThreadRegistry("other").session("parent"))
        with self.assertRaises(ValueError):
            registry.bind("child", "codex", "one")
        self.assertEqual(session, registry.resolve("codex", "one"))
        with self.assertRaises(ValueError):
            registry.session(" ")

    @patch("mcp_server.t3.head_context")
    @patch("mcp_server.t3.repo_slug", return_value="org/project")
    def test_scoped_presence(self, slug, context):
        registry = ThreadRegistry("env")
        context.return_value = dict(toplevel="/tree", branch="topic", subject="private")
        for repos in (set(), {("org/other", "/tree")}, {("org/project", "/other")}):
            with self.assertRaises(PermissionError):
                registry.presence("thread", "host", "/tree", allowed_checkouts=repos)
        body = registry.presence(
            "thread", "host", "/tree", allowed_checkouts={("org/project", "/tree")}
        )
        self.assertEqual(
            body,
            dict(
                session=registry.session("thread"),
                device="host",
                cwd="/tree",
                repo="org/project",
                branch="topic",
                title="T3 Code",
            ),
        )


class TestBridge(TestCase):
    def test_lease_lifecycle(self):
        from unittest.mock import Mock

        from mcp_server.t3_bridge import reconcile

        client = Mock()
        client.lease.return_value = {"lease_id": "lease"}
        body = dict(session="thread", repo="org/project")
        lease = reconcile(client, body, None, ("running", False), None)
        self.assertEqual(lease, "lease")
        client.claims.assert_not_called()
        client.lease.assert_called_once_with(dict(body, ttl=120, state="working"))
        reconcile(client, body, None, ("waiting", True), lease)
        client.lease.assert_called_with(dict(body, ttl=120, state="input"))
        self.assertIsNone(reconcile(client, body, None, ("completed", False), lease))
        client.release_lease.assert_called_once_with("lease")
        client.claim.assert_not_called()

    @patch("mcp_server.t3_bridge.subprocess.run")
    def test_snapshot_filters_metadata(self, run):
        from mcp_server.t3_bridge import snapshot

        run.return_value.stdout = '[{"threadId":"id","status":"running","title":"private"}]'
        self.assertEqual(snapshot(".", "id"), ("running", False))
        with self.assertRaises(ValueError):
            snapshot(".", "other")

    @patch("sys.stderr")
    def test_conflict_is_visible(self, stderr):
        from unittest.mock import Mock

        from mcp_server.t3_bridge import reconcile

        client = Mock()
        client.claims.return_value = {"claims": [{"session": "other"}]}
        client.lease.return_value = {"lease_id": "lease"}
        reconcile(client, dict(session="id", repo="org/project"), 886, ("running", False), None)
        self.assertIn("Conflict on #886", str(stderr.write.call_args_list))
        client.claim.assert_not_called()

    def test_two_threads_use_distinct_board_keys(self):
        import json

        import httpx
        from mcp_server.client import QuarterbackClient
        from mcp_server.t3_bridge import reconcile

        keys = []

        def handle(request):
            key = request.headers["X-Agent-Key"]
            self.assertEqual(key, json.loads(request.content)["session"])
            self.assertLessEqual(len(key), 40)
            keys.append(key)
            return httpx.Response(200, json={"lease_id": key})

        for thread in ["one", "two", "one"]:
            session = ThreadRegistry("local").session(thread)
            client = QuarterbackClient(
                "https://board.invalid",
                "test",
                key=session,
                session=session,
                transport=httpx.MockTransport(handle),
            )
            try:
                reconcile(
                    client, dict(session=session, device="local"), None, ("running", False), None
                )
            finally:
                client.close()
        self.assertNotEqual(keys[0], keys[1])
        self.assertEqual(keys[0], keys[2])

    @patch("mcp_server.t3_bridge._read")
    def test_child_requires_parent_project_and_checkout(self, read):
        from mcp_server.t3_bridge import snapshot

        parents = [{"threadId": "p", "projectId": "local"}]
        row = dict(
            threadId="child",
            projectId="local",
            parentThreadId="p",
            relationshipToParent="subagent",
            worktreePath="/tree",
            status="running",
        )
        read.side_effect = [parents, {"thread": row}]
        self.assertEqual(snapshot(".", "child", parent="p", root="/tree"), ("running", False))
        read.assert_called_with("show", "--messages", "0", "child")
        for change in (
            dict(projectId="remote"),
            dict(parentThreadId="someone"),
            dict(worktreePath="/other"),
            dict(threadId="another"),
        ):
            read.side_effect = [parents, {"thread": {**row, **change}}]
            with self.assertRaises((PermissionError, ValueError)):
                snapshot(".", "child", parent="p", root="/tree")
