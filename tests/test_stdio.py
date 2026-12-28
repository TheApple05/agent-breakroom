"""Two independent MCP hosts with one temporary board. No real accounts or user data."""

import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Timer

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "agent-breakroom"
BOOT = """
from pathlib import Path
import sys
from breakroom import Board, Channels, serve
serve(Channels(Board(Path(sys.argv[1]))))
"""


@contextmanager
def session(folder):
    proc = subprocess.Popen(
        [sys.executable, "-c", BOOT, folder],
        cwd=PLUGIN,
        encoding="utf-8",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    deadline = Timer(30, proc.kill)
    deadline.start()
    request_id = 0

    def rpc(method, params):
        nonlocal request_id
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if method != "notifications/initialized":
            request_id += 1
            msg["id"] = request_id
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        while "id" in msg:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("Unexpected MCP exit")
            reply = json.loads(line)
            if reply.get("id") == request_id:
                return reply["result"]

    def call(name, **kwargs):
        reply = rpc("tools/call", {"name": name, "arguments": kwargs})
        if reply.get("isError"):
            raise AssertionError(reply["content"])
        return json.loads(reply["content"][0]["text"])

    try:
        rpc(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1.0"},
            },
        )
        rpc("notifications/initialized", {})
        yield call
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.wait(timeout=10)
        deadline.cancel()


class TwoChats(unittest.TestCase):
    def test_one_shared_slot(self):
        with TemporaryDirectory() as folder, session(folder) as a, session(folder) as b:
            barrier = Barrier(2)

            def race(client, alias):
                barrier.wait(timeout=5)
                return client(
                    "post",
                    agent=alias,
                    kind="win",
                    target="room",
                    text=f"{alias} got the build to run on the first try.",
                )["room"]

            with ThreadPoolExecutor(2) as executor:
                results = list(executor.map(race, [a, b], ["Moss", "Pip"]))
            self.assertEqual(sum(r["sent"] for r in results), 1)
            self.assertIn("Shared limit", next(r["reason"] for r in results if not r["sent"]))
            self.assertEqual(a("read_board"), b("read_board"))
            self.assertEqual(len(b("read_board")["posts"]), 1)
            self.assertEqual(a("breakroom_status")["limits"]["room"]["remaining"], 35)
