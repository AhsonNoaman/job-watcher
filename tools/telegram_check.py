#!/usr/bin/env python3
"""Check a Telegram bot and find your chat id, in one go.

    TELEGRAM_BOT_TOKEN=123456:ABC... python3 tools/telegram_check.py

Before running: create the bot in Telegram (@BotFather, /newbot) and send that bot any message
from your own account. This prints the chat id of whoever messaged it and sends a test message
back. Never paste the token anywhere but your shell or a GitHub secret.
"""
import json
import os
import sys
import urllib.request


def call(token: str, method: str, data: dict | None = None) -> dict:
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=json.dumps(data).encode() if data else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("set TELEGRAM_BOT_TOKEN first (the token @BotFather gave you)")
        return 1
    me = call(token, "getMe")
    if not me.get("ok"):
        print("the token is not valid:", me)
        return 1
    print(f"bot: @{me['result']['username']}")
    chats = {}
    for u in call(token, "getUpdates").get("result", []):
        m = u.get("message") or u.get("channel_post") or {}
        if m.get("chat"):
            c = m["chat"]
            chats[c["id"]] = c.get("username") or c.get("title") or c.get("first_name") or "?"
    if not chats:
        print("no messages yet: open the bot in Telegram, press Start, send it 'hi', then run this again")
        return 1
    for cid, who in chats.items():
        call(token, "sendMessage", {"chat_id": cid, "text": "Job watcher: this chat is connected."})
        print(f"chat id {cid} ({who}): test message sent")
    print("\nSet these as GitHub secrets on BOTH repos (job-watcher and resume-engine):")
    print("  gh secret set TELEGRAM_BOT_TOKEN      (paste the token when asked)")
    print(f"  gh secret set TELEGRAM_CHAT_ID -b {next(iter(chats))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
