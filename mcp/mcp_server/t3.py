"""Local T3 identity and presence for an adapter scoped to one environment.

Only bind aliases from verified thread/session associations. A shared provider
process, working directory or connected UI client cannot identify a thread.
"""

import hashlib
import json
import os
from dataclasses import dataclass, field

from .gitctx import head_context, repo_slug


def _required(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing T3 identity component")
    return value


@dataclass
class ThreadRegistry:
    environment: str
    _aliases: dict[tuple[str, str], str] = field(default_factory=dict, init=False, repr=False)

    def session(self, thread: str) -> str:
        # Frame the two opaque IDs unambiguously and keep both local.
        key = json.dumps([_required(self.environment), _required(thread)])
        return "t3-" + hashlib.sha256(key.encode()).hexdigest()[:32]

    def bind(self, thread: str, provider: str, native_session: str) -> str:
        alias = (_required(provider), _required(native_session))
        session = self.session(thread)
        if self._aliases.setdefault(alias, session) != session:
            raise ValueError("native session already bound to another T3 thread")
        return session

    def resolve(self, provider: str, native_session: str) -> str | None:
        return self._aliases.get((provider, native_session))

    def presence(
        self, thread: str, device: str, cwd: str, *, allowed_checkouts: set[tuple[str, str]]
    ) -> dict:
        """Build a lease request only for a locally approved checkout.

        An empty allowlist disables reporting. The caller owns lease submission
        and renewal. Presence alone conveys no exclusive claim on a task.
        """
        if not allowed_checkouts:
            raise PermissionError("T3 coordination disabled")
        repo = repo_slug(cwd)
        if not repo:
            raise PermissionError("repository outside T3 coordination scope")
        context = head_context(cwd)
        if not context["toplevel"]:
            raise ValueError("missing T3 worktree")
        if (repo, context["toplevel"]) not in allowed_checkouts:
            raise PermissionError("worktree outside T3 coordination scope")
        return {
            "session": self.session(thread),
            "device": _required(device),
            "repo": repo,
            "cwd": context["toplevel"],
            "branch": context["branch"],
            "title": "T3 Code",
        }


def scoped_session() -> str | None:
    """Only set the environment name on a provider scoped to one T3 thread."""
    environment = os.getenv("QUARTERBACK_T3_ENVIRONMENT", "")
    thread = os.getenv("T3CODE_THREAD_ID", "")
    if not environment.strip() or not thread.strip() or os.getenv("QUARTERBACK_T3_DISABLED") == "1":
        return None
    return ThreadRegistry(environment).session(thread)
