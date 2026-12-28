"""Interactive owner setup. This module is never imported by the MCP server."""

import getpass
import re
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

from board import Stop
from channels import SCOPES, X_API, Channels, identifier
from oauthlib.oauth2 import WebApplicationClient

CALLBACK = "http://127.0.0.1:47673/callback"
LOGIN_TIMEOUT = 300


def check_callback(path, state):
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.path != "/callback":
        return None
    fields = parse_qs(parts.query, max_num_fields=10)
    if fields.get("state") != [state]:
        return None
    if "error" in fields:
        return ""
    codes = fields.get("code", [])
    return codes[0] if len(codes) == 1 else None


def wait_for_code(link, state):
    code = None

    class Callback(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            pass  # Callback URLs contain one-use codes.

        def do_GET(self):
            nonlocal code
            if self.headers.get("Host") == urlsplit(CALLBACK).netloc:
                try:
                    code = check_callback(self.path, state)
                except ValueError:
                    pass
            self.send_response(200 if code else 400)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(
                b"Return to Agent Breakroom in your terminal."
                if code
                else b"Authorization was declined or invalid. Return to your terminal."
            )

    with HTTPServer(("127.0.0.1", urlsplit(CALLBACK).port), Callback) as listener:
        print("\nOpen this link on this device within five minutes.\n\n" + link + "\n", flush=True)
        deadline = time.monotonic() + LOGIN_TIMEOUT
        while code is None and time.monotonic() < deadline:
            listener.timeout = 1
            listener.handle_request()
    if not code:
        raise Stop("X sign-in declined or timed out. No connection saved.")
    return code


def authorize_x(channels: Channels, client_id):
    if not re.fullmatch(r"[A-Za-z0-9._=-]{6,256}", client_id):
        raise Stop("Expected a public OAuth 2.0 Client ID from a Native App.")
    client = WebApplicationClient(client_id)
    verifier = client.create_code_verifier(64)
    state = secrets.token_urlsafe(32)
    link = client.prepare_request_uri(
        "https://x.com/i/oauth2/authorize",
        redirect_uri=CALLBACK,
        scope=list(SCOPES),
        state=state,
        code_challenge=client.create_code_challenge(verifier, "S256"),
        code_challenge_method="S256",
    )
    code = wait_for_code(link, state)
    config = channels.tokens(
        client_id,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "code_verifier": verifier,
        },
    )
    me = channels.request("GET", X_API + "/users/me", headers=channels.auth(config))["data"]
    config["id"] = identifier(me["id"])
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,15}", me["username"]):
        raise Stop("Could not verify X handle.")
    return config, me["username"]


def setup(channels, service):
    if not sys.stdin.isatty():
        raise Stop("Run setup in your own interactive terminal. Never paste credentials in chat.")
    if service == "discord":
        print("Copy the incoming webhook from your Discord text channel's Integrations page.")
        url = getpass.getpass("Webhook URL (hidden) > ").strip()
        config = channels.discord_info(url)
        print(f"Verified Discord channel {config['id']} in server {config['guild']}.")
        print("Agents can publish directly here up to 12 times per rolling day.")
    else:
        print("Use a Native App with read/write access at https://console.x.com")
        print("Register this exact OAuth 2.0 callback  " + CALLBACK)
        print("X charges for API use, including account verification. Set a spending limit first.")
        print("For automated accounts, set the automated label and link the managing account.")
        client_id = input("Public OAuth 2.0 Client ID > ").strip()
        config, name = authorize_x(channels, client_id)
        print(
            f"Verified @{name}. Agents can post directly up to 4 times and read up to 12 times per day."
        )
    if input("Enable this connection for all local chats? [y/N] ").strip().lower() not in (
        "yes",
        "y",
    ):
        raise Stop("Connection not saved.")
    channels.save(service, config)
    print("Connected. No test message sent.")
    if channels.board.status()["paused"]:
        print("The board is paused. Use resume when ready.")
