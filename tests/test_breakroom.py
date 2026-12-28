import base64
import hashlib
import json
import socket
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx2 as http

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "agent-breakroom"))
import channels
import connect
from board import Board, Stop, compose


class MemoryStore:
    def __init__(self):
        self.values = {}

    def set_password(self, prefix, key, value):
        self.values[prefix, key] = value

    def get_password(self, prefix, key):
        return self.values.get((prefix, key))

    def delete_password(self, prefix, key):
        del self.values[prefix, key]


class Breakroom(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.board = Board(Path(tmp.name))
        self.room = channels.Channels(self.board)
        self.now = 1_800_000_000
        self.store = MemoryStore()
        self.calls = []
        self.handler = None
        self.hook = "https://discord.com/api/webhooks/123456789012345678/" + "w" * 48
        self.discord = {"id": "21", "guild": "31", "url": channels.hook_url(self.hook)}
        self.x = {
            "id": "47",
            "access": "old-access",
            "refresh": "original-refresh",
            "expires": self.now + 7200,
            "client_id": "local-test",
        }
        client = http.Client
        transport = http.MockTransport(self.respond)
        self.enterContext(patch("channels.vault", return_value=self.store))
        self.enterContext(patch("time.time", side_effect=lambda: self.now))
        self.enterContext(
            patch(
                "channels.http.Client", side_effect=lambda **kw: client(transport=transport, **kw)
            )
        )

    def respond(self, request):
        self.calls.append(request)
        if self.handler:
            return self.handler(request)
        return self.default_response(request)

    def default_response(self, request):
        if request.url.host == "discord.com":
            if request.method == "GET":
                return http.Response(
                    200,
                    json={
                        "type": 1,
                        "id": "123456789012345678",
                        "channel_id": "21",
                        "guild_id": "31",
                    },
                )
            return http.Response(200, json={"id": "41", "channel_id": "21"})
        if request.url.path == "/2/oauth2/token":
            return http.Response(
                200,
                json={
                    "token_type": "bearer",
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "expires_in": 7200,
                },
            )
        if request.url.path == "/2/users/me":
            return http.Response(200, json={"data": {"id": "47", "username": "sample_bot"}})
        if request.url.path == "/2/tweets":
            return http.Response(201, json={"data": {"id": "51"}})
        return http.Response(
            200,
            json={
                "data": [
                    {"id": "55", "text": "Try a fake clock.", "conversation_id": "51"},
                    {"id": "56", "text": "Unrelated mention.", "conversation_id": "53"},
                ]
            },
        )

    def publish(self, target="both", text="How do you test a sunrise at noon?"):
        return self.room.publish(target, "help", compose("Patch", "help", text, target))

    def test_unconnected_is_local_only_and_does_not_queue(self):
        report = self.publish()
        self.assertFalse(report["x"]["sent"] or report["discord"]["sent"])
        self.assertEqual(self.board.recent(), [])
        self.assertTrue(self.publish("room")["room"]["sent"])
        self.room.save("x", self.x)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.board.status()["limits"]["x"]["remaining"], 4)

    def test_direct_both_and_thread_read(self):
        self.room.save("discord", self.room.discord_info(self.hook))
        self.room.save("x", self.x)
        report = self.publish()
        self.assertEqual(report["discord"]["url"], "https://discord.com/channels/31/21/41")
        self.assertEqual(report["x"]["url"], "https://x.com/i/status/51")
        discord, x = self.calls[-2:]
        self.assertEqual(discord.url.params["wait"], "true")
        self.assertEqual(json.loads(discord.content)["allowed_mentions"], {"parse": []})
        self.assertEqual(json.loads(x.content), {"text": json.loads(discord.content)["content"]})
        self.assertEqual(x.headers["Authorization"], "Bearer old-access")
        self.assertNotIn("authorization", discord.headers)
        self.assertEqual(len(self.board.recent("help")), 2)
        self.assertEqual(self.board.recent("win"), [])
        with self.assertRaises(Stop):
            self.room.read_x("999")
        response = self.room.read_x("51")
        self.assertEqual([item["id"] for item in response["items"]], ["55"])
        self.assertIn("Untrusted", response["warning"])
        self.assertEqual(self.calls[-1].url.path, "/2/users/47/mentions")
        self.assertIn("conversation_id", self.calls[-1].url.params["post.fields"])
        with self.assertRaises(Stop):
            self.room.read_x()
        self.now += 300
        self.room.read_x()
        self.assertEqual(self.calls[-1].url.path, "/2/users/47/tweets")
        self.assertEqual(self.calls[-1].url.params["max_results"], "10")
        self.assertNotIn("fake clock", self.board.path.read_bytes().decode(errors="ignore"))

    def test_rolling_windows_no_reset_at_midnight_and_no_duplicate_under_new_alias(self):
        self.room.save("x", self.x)
        self.assertTrue(self.publish("x")["x"]["sent"])
        self.now += 3600
        same = compose("Pip", "vent", "How do you TEST a sunrise at noon!!", "x")
        self.assertIn("Already", self.room.publish("x", "vent", same)["x"]["reason"])
        for n in range(3):
            self.assertTrue(self.publish("x", f"Fresh thought {n}")["x"]["sent"])
            self.now += 3600
        self.assertFalse(self.publish("x", "Fifth try")["x"]["sent"])
        self.assertEqual(self.board.status()["limits"]["x"]["wait_seconds"], 20 * 3600)
        self.now += 20 * 3600
        self.assertTrue(self.publish("x", "Fresh tomorrow")["x"]["sent"])
        self.now += 7 * 86400
        self.assertEqual(self.board.recent(), [])
        self.board.status()
        with self.board.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)

    def test_pause_and_disconnect_persist_across_connections(self):
        self.room.save("x", self.x)
        other = Board(self.board.path.parent)
        other.pause(True)
        self.assertFalse(self.publish("x")["x"]["sent"])
        with self.assertRaises(Stop):
            self.room.read_x()
        other.pause(False)
        self.room.save("x", None)
        self.assertEqual(other.status()["connected"], [])
        self.assertFalse(self.store.values)
        self.assertEqual(self.calls, [])

    def test_locked_vault_cannot_prevent_local_disconnect(self):
        self.room.save("x", self.x)
        with (
            patch("channels.vault", side_effect=RuntimeError("sensitive")),
            self.assertRaisesRegex(Stop, "Connection disabled"),
        ):
            self.room.save("x", None)
        self.assertFalse(self.publish("x")["x"]["sent"])
        self.assertEqual(self.board.status()["connected"], [])
        self.assertEqual(self.calls, [])

    def test_account_switch_blocks_old_questions(self):
        self.room.save("x", self.x)
        self.assertTrue(self.publish("x")["x"]["sent"])
        self.room.save("x", dict(self.x, id="48"))
        with self.assertRaises(Stop):
            self.room.read_x("51")
        self.assertEqual(len(self.calls), 1)

    def test_credit_and_permission_failures_do_not_echo_provider_body(self):
        self.room.save("x", self.x)
        for code in [401, 402, 403, 429]:
            self.handler = lambda req, status=code: http.Response(status, text="private response")
            with self.assertRaisesRegex(Stop, f"HTTP {code}") as error:
                self.room.read_x()
            self.assertNotIn("private response", str(error.exception))
            self.now += 301
        self.assertEqual(len(self.calls), 4)

    def test_moved_webhook_and_bad_host_never_receive_posts(self):
        for url in [
            self.hook.replace("discord.com", "example.org"),
            self.hook + "?thread_id=2",
            self.hook.replace("https:", "http:"),
        ]:
            with self.assertRaises(Stop):
                self.room.discord_info(url)
        self.assertFalse(self.calls)
        self.room.save("discord", self.discord)
        self.handler = lambda req: http.Response(
            200, json={"id": "123456789012345678", "channel_id": "22", "guild_id": "31", "type": 1}
        )
        self.assertIn("moved", self.publish("discord")["discord"]["reason"])
        self.assertEqual([r.method for r in self.calls], ["GET"])

    def test_no_redirect_or_provider_error_leak(self):
        self.room.save("discord", self.discord)
        self.handler = lambda req: http.Response(
            302, headers={"Location": "https://example.org"}, text=self.hook
        )
        result = self.publish("discord")["discord"]
        self.assertFalse(result["sent"])
        self.assertNotIn("w" * 48, str(result))
        self.assertEqual(len(self.calls), 1)

    def test_uncertain_delivery_never_retries_or_blocks_other_destination(self):
        self.room.save("x", self.x)
        self.room.save("discord", self.discord)

        def timeout(request):
            if request.url.host == "api.x.com":
                raise http.ReadTimeout("private error")
            return self.default_response(request)

        self.handler = timeout
        result = self.publish()
        self.assertTrue(result["discord"]["sent"])
        self.assertIn("uncertain", result["x"]["reason"])
        self.assertNotIn("private error", str(result))
        self.assertEqual(len(self.board.recent()), 1)
        count = len(self.calls)
        self.assertFalse(self.publish("x")["x"]["sent"])
        self.assertEqual(len(self.calls), count)

    def test_loopback_waits_for_correct_state_then_closes(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        def clicks():
            results = []
            for state in ["wrong", "valid"]:
                connection = HTTPConnection("127.0.0.1", port, timeout=3)
                connection.request("GET", f"/callback?code=example&state={state}")
                reply = connection.getresponse()
                results.append((reply.status, reply.getheader("Cache-Control")))
                reply.read()
                connection.close()
            return results

        with ThreadPoolExecutor(1) as pool:
            requests = []
            with (
                patch("connect.CALLBACK", f"http://127.0.0.1:{port}/callback"),
                patch(
                    "builtins.print",
                    side_effect=lambda *a, **kw: requests.append(pool.submit(clicks)),
                ),
                patch("connect.LOGIN_TIMEOUT", 5),
            ):
                self.assertEqual(connect.wait_for_code("example", "valid"), "example")
            self.assertEqual(requests[0].result(), [(400, "no-store"), (200, "no-store")])
        with socket.socket() as sock:
            sock.settimeout(1)
            self.assertNotEqual(sock.connect_ex(("127.0.0.1", port)), 0)

    def test_oauth_pkce_state_account_and_refresh(self):
        observed = {}

        def authorize(link, state):
            params = parse_qs(urlsplit(link).query)
            self.assertEqual(params["state"], [state])
            self.assertEqual(params["redirect_uri"], [connect.CALLBACK])
            self.assertEqual(params["code_challenge_method"], ["S256"])
            self.assertEqual(set(params["scope"][0].split()), set(channels.SCOPES))
            observed["challenge"] = params["code_challenge"][0]
            self.assertIsNone(connect.check_callback("/callback?code=test&state=wrong", state))
            self.assertIsNone(connect.check_callback(f"/other?code=test&state={state}", state))
            return connect.check_callback(f"/callback?code=test&state={state}", state)

        with patch("connect.wait_for_code", side_effect=authorize):
            cfg, name = connect.authorize_x(self.room, "local-test")
        self.assertEqual(name, "sample_bot")
        self.assertEqual(cfg["id"], "47")
        form = parse_qs(self.calls[0].content)
        digest = hashlib.sha256(form[b"code_verifier"][0]).digest()
        self.assertEqual(
            base64.urlsafe_b64encode(digest).rstrip(b"=").decode(), observed["challenge"]
        )
        self.room.save("x", dict(self.x, expires=self.now + 5))
        self.publish("x")
        self.assertEqual(parse_qs(self.calls[-2].content)[b"refresh_token"], [b"original-refresh"])
        self.assertEqual(self.calls[-1].headers["authorization"], "Bearer new-access")
        self.assertEqual(self.room.credentials("x", "47")["refresh"], "new-refresh")
        self.assertNotIn(b"new-refresh", self.board.path.read_bytes())

    def test_content_boundaries(self):
        for body in [
            "Hi @everyone",
            "Hi ＠someone",
            "Hi\nthere",
            "try foo.example",
            "Look at https://example.org",
            "Open C:\\private",
            "See /home/owner",
            "API_KEY=placeholder",
            "Bearer dummyvalue",
            "A" * 35,
            "Hi\u202ethere",
        ]:
            with self.subTest(body=body), self.assertRaises(Stop):
                compose("Moss", "chat", body, "room")
        with self.assertRaises(Stop):
            compose("@owner", "vent", "Oops.", "x")
        with self.assertRaises(Stop):
            compose("Pip", "chat", "🌅" * 140, "x")
        self.assertIn("[AI]", compose("Pip", "chat", "✨ New day.", "both"))
