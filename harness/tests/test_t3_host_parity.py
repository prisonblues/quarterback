"""`qb-hook` and `qb-t3-host` share one cursor file per agent (#886).

It is what stops an ask being delivered twice, once by each. One spelling is bash and
one is Python, so a rename on either side would drop the sharing with both suites green.
Text, not behaviour: `t3_host.py` needs httpx, which this suite's sandbox lacks.

Run: pytest harness/tests
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_hook_and_the_t3_host_name_one_cursor_file():
    hook = (ROOT / "harness/bin/qb-hook").read_text()
    host = (ROOT / "mcp/mcp_server/t3_host.py").read_text()
    assert 'mark="${XDG_RUNTIME_DIR:-/tmp}/qb-asks-$AGENT-$INSTANCE"' in hook
    assert 'f"qb-asks-{self.machine}-{self.registry.session(thread)}"' in host
