#!/usr/bin/env python3
"""Answers your messages to the Telegram bot. Each watcher run starts it in the background and stops it at
the end; the runs follow one another, so it listens nearly all the time without a server.

    /p1 [days]       P1 matches (default: the last 7 days) and what happened to each
    /p2 [days]       P2 matches (default: the last 3 days)
    /recent [days]   P1 and P2 together (default: the last 2 days)
    /applied [days]  applications submitted (default: the last 7 days)
    /todo [days]     everything waiting for you (default: all of it)
    /stats           counts for today and the last 7 days
    /help            this list

The slash is optional; "p2 7", "p2 7d", "applied 2w" and "applied all" work too. Matches come from
data/hits.jsonl in this repository. What happened to each comes from the pinned "applications.csv" that
the resume engine refreshes in the same chat after every run (the repositories share no token; the chat is
the one place both can reach).

One Telegram update queue serves the bot and the resume engine. The bot confirms each message before it
answers it, so no run answers a message twice. While the engine waits for an e-mailed verification code
that he may send here, the board's caption says "🔐 Waiting for your code", and the bot stops reading the
chat until the line is gone, so the code stays in the queue for the engine. It answers only TELEGRAM_CHAT_ID.

    python tools/bot.py listen --stop-file "$RUNNER_TEMP/bot.stop" --max-seconds 800   # watch.yml
    python tools/bot.py ask "/p1"                                                      # print an answer here

Tap-to-submit: the resume engine's "Ready for your tap" cards carry two buttons. A tap on one (a callback
query from this chat, data "tap:submit|skip:<key>:<fingerprint>") is passed to the resume repository as a
job-tap dispatch (RESUME_REPO, DISPATCH_TOKEN), the card's buttons are taken off, and Telegram shows a short
answer. The engine records it and submits on the Mac's next run, only if the form still matches the card.

This repository is public and so are its Actions logs: the listener prints how long it ran and its error
count, never your applications or when you used it.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import io
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
HITS = ROOT / "data" / "hits.jsonl"
BOARD_NAME = "applications.csv"
WAITING = "🔐 Waiting for your code"
WAIT_SECONDS = 420       # a waiting line older than this is ignored (a run that died mid-wait)
STALE_SECONDS = 1800     # messages older than this (the loop was down) are confirmed without an answer
POLL_SECONDS = 8         # long-poll length: the stop step waits for the current poll to end
MAX_MESSAGES = 4         # one answer is at most this many Telegram messages
CHUNK = 3800             # Telegram's limit is 4096 characters a message
NOT_NOW = ("Your Mac takes taps only while it is applying, and it is not applying right now. You don't have to do anything: "
           "the next run goes on by itself, or sends you a new card.")   # Telegram shows at most 200 characters

ALIASES = {"p1": "p1", "p2": "p2", "recent": "recent", "list": "recent", "applied": "applied", "submitted": "applied",
           "todo": "todo", "stats": "stats", "status": "stats", "help": "help", "start": "help", "commands": "help"}
OPEN = ("needs_you", "needs_local", "error", "awaiting_tap")   # what /todo lists: waiting for him, or given up on by the engine
DEFAULT_DAYS = {"p1": 7, "p2": 3, "recent": 2, "applied": 7, "todo": 0}
MENU = [("p1", "P1 matches, last 7 days (add a number for more days)"), ("p2", "P2 matches, last 3 days"),
        ("recent", "P1 and P2, last 2 days"), ("applied", "applications submitted, last 7 days"),
        ("todo", "everything waiting for you"), ("stats", "counts for today and the week"), ("help", "what I answer")]

ICON = {"submitted": "✅", "needs_you": "✋", "needs_local": "💻", "ready": "⏳", "check": "⏳", "capped": "⏸",
        "closed": "🚫", "duplicate": "↩️", "skipped": "⏭", "deferred": "🕓", "error": "⚠️", "filled": "📝", "new": "🆕", "awaiting_tap": "👆"}
WORD = {"submitted": "applied", "needs_you": "need you", "needs_local": "for your computer", "ready": "waiting",
        "capped": "cap reached", "closed": "closed", "duplicate": "already applied", "skipped": "skipped",
        "deferred": "tomorrow", "error": "error", "filled": "rehearsed", "new": "just found",
        "awaiting_tap": "waiting for your tap"}


# ------------------------------------------------------------------ data

def load_hits(path: Path = HITS) -> dict[str, dict]:
    """The watcher's matches by key (the newest record of a key wins)."""
    out: dict[str, dict] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for ln in lines:
        try:
            h = json.loads(ln)
        except ValueError:
            continue
        j, d = h.get("job") or {}, h.get("decision") or {}
        if not j.get("key"):
            continue
        try:
            found = float(h.get("found") or j.get("posted") or 0)
        except (TypeError, ValueError):
            found = 0.0
        out[j["key"]] = {"key": j["key"], "priority": d.get("priority"), "company": j.get("company") or "",
                         "title": j.get("title") or "", "city": j.get("location") or "", "url": j.get("url") or "",
                         "found": found}
    return out


def parse_board(text: str) -> dict[str, dict]:
    rows = {}
    for r in csv.DictReader(io.StringIO(text)):
        if r.get("key"):
            rows[r["key"]] = r
    return rows


def _ts(iso: str) -> float:
    """'2026-12-11T19:44' or '2026-12-11' (UTC) to a timestamp; 0 when empty or unreadable."""
    iso = (iso or "").strip().replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(iso[:19], fmt).replace(tzinfo=dt.timezone.utc).timestamp()
        except ValueError:
            continue
    return 0.0


def merge(hits: dict[str, dict], board: dict[str, dict] | None) -> list[dict]:
    """One row per match: the watcher's record plus, when the board has it, its status, status time and reason."""
    rows, board = [], board or {}
    for k, h in hits.items():
        b = board.get(k) or {}
        rows.append({**h, "status": b.get("status") or "", "updated": _ts(b.get("updated", "")), "reason": b.get("reason") or ""})
    for k, b in board.items():   # rows the watcher has pruned from hits.jsonl still count for /applied and /todo
        if k in hits:
            continue
        p = (b.get("priority") or "").strip()
        rows.append({"key": k, "priority": int(p) if p.isdigit() else None, "company": b.get("company") or "",
                     "title": b.get("title") or "", "city": b.get("city") or "", "url": b.get("url") or "",
                     "found": _ts(b.get("posted", "")) or _ts(b.get("updated", "")), "status": b.get("status") or "",
                     "updated": _ts(b.get("updated", "")), "reason": b.get("reason") or ""})
    return rows


# ------------------------------------------------------------------ commands

CMD_RX = re.compile(r"^\s*/?([A-Za-z]+[0-9]?)(?:@\w+)?(?:\s+(all|\d{1,4})\s*(d|days?|w|wks?|weeks?)?)?\s*[.!?]?\s*$", re.I)
WORD_RX = re.compile(r"^\s*/?([A-Za-z]+[0-9]?)\b")


def parse_command(text: str) -> tuple[str, int | None] | None:
    m = CMD_RX.match(text or "")
    if not m or m.group(1).lower() not in ALIASES:
        return None
    n = m.group(2)
    if not n:
        days = None
    elif n.lower() == "all":
        days = 0
    else:
        days = int(n) * (7 if (m.group(3) or "").lower().startswith("w") else 1)
    return ALIASES[m.group(1).lower()], days


def is_code_like(text: str) -> bool:
    """A verification code sent to the resume engine, which nobody here answers. A message that starts with
    one of the bot's words is never one ("applied 3", "recent 3d"), as in engine/apply/verify.py code_in."""
    w = WORD_RX.match(text or "")
    if w and w.group(1).lower() in ALIASES:
        return False
    return bool(re.match(r"^[A-Za-z0-9]{6,10}$", re.sub(r"[\s\-]", "", text or "")))


# ------------------------------------------------------------------ answers

def _ago(ts: float, now: float) -> str:
    if not ts:
        return ""
    d = max(0, now - ts)
    if d < 3600:
        return f"{int(d // 60)}m"
    if d < 86400:
        return f"{int(d // 3600)}h"
    return f"{int(d // 86400)}d"


def line(r: dict, now: float, when: str = "found", why: bool = False) -> str:
    st = r.get("status") or "new"
    icon = "•" if st == "unknown" else ICON.get(st, "•")
    title = r.get("title") or ""
    title = title if len(title) <= 70 else title[:67] + "…"
    place = re.split(r"[,|;/]", r.get("city") or "")[0].strip()[:28]
    label = f"{r.get('company') or '?'}: {title}"
    link = f'<a href="{html.escape(r["url"], quote=True)}">{html.escape(label)}</a>' if r.get("url") else html.escape(label)
    pri = f"P{r['priority']} " if r.get("priority") in (1, 2, 3) else ""
    parts = [f"{icon} {pri}{link}"]
    if place:
        parts.append(html.escape(place))
    age = _ago(r.get(when) or r.get("found") or 0, now)
    if age:
        parts.append(age)
    if why and r.get("reason"):
        parts.append(f"<i>{html.escape(r['reason'])}</i>")
    return " · ".join(parts)


def _tally(rows: list[dict]) -> str:
    c = Counter(r.get("status") or "new" for r in rows)
    c["ready"] += c.pop("check", 0)
    order = ["submitted", "needs_you", "needs_local", "ready", "filled", "capped", "duplicate", "closed", "skipped",
             "deferred", "error", "new"]
    return " · ".join(f"{ICON[st]} {c[st]} {WORD[st]}" for st in order if c.get(st))


def answer(cmd: str, days: int | None, hits: dict[str, dict], board: dict[str, dict] | None, now: float | None = None,
           board_problem: str = "") -> list[str]:
    """The reply to one command, as Telegram messages (HTML)."""
    now = now or time.time()
    if cmd == "help":
        return ["<b>What I answer</b>\n" + "\n".join(f"/{c}  {html.escape(d)}" for c, d in MENU) +
                "\n\nThe slash is optional, and a number sets the days: <code>p2 7</code>, <code>applied 2w</code>, "
                "<code>applied all</code>."]
    rows = merge(hits, board)
    note = ""
    if board is None:
        note = "\n<i>" + html.escape(board_problem or "What happened to each one shows once the resume engine has "
                                                     "pinned applications.csv in this chat.") + "</i>"
        for r in rows:
            r["status"] = "unknown"
        if cmd in ("applied", "todo"):
            return [note.strip()]
    days = DEFAULT_DAYS.get(cmd, 7) if days is None else max(0, days)
    since = now - days * 86400 if days else 0
    span = f"last {days} day{'s' if days != 1 else ''}" if days else "all time"
    if cmd == "stats":
        today = dt.datetime.fromtimestamp(now, dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        out = []
        for name, t0 in (("Today (UTC)", today), ("Last 7 days", now - 7 * 86400)):
            found = [r for r in rows if r.get("priority") in (1, 2) and (r.get("found") or 0) >= t0]
            p1 = sum(1 for r in found if r["priority"] == 1)
            text = f"<b>{name}</b>: {len(found)} P1/P2 matches (P1 {p1}, P2 {len(found) - p1})"
            moved = [r for r in rows if (r.get("updated") or 0) >= t0 and r.get("status") not in ("", "unknown")]
            if moved:
                text += f"\nWhat happened in that time: {_tally(moved)}"
            out.append(text)
        open_now = [r for r in rows if r.get("status") in OPEN]
        if open_now:
            out.append(f"<b>Waiting for you now</b>: {len(open_now)} (send /todo)")
        return ["\n\n".join(out) + note]
    if cmd in ("p1", "p2", "recent"):
        want = {"p1": {1}, "p2": {2}, "recent": {1, 2}}[cmd]
        sel = [r for r in rows if r.get("priority") in want and (r.get("found") or 0) >= since]
        sel.sort(key=lambda r: -(r.get("found") or 0))
        title = {"p1": "P1", "p2": "P2", "recent": "P1 and P2"}[cmd]
        head = f"<b>{title} matches, {span}: {len(sel)}</b>" + (f"\n{_tally(sel)}" if sel and board is not None else "")
        body = [line(r, now) for r in sel]
    elif cmd == "applied":
        sel = [r for r in rows if r.get("status") == "submitted" and (r.get("updated") or 0) >= since]
        sel.sort(key=lambda r: -(r.get("updated") or 0))
        head = f"<b>Applied, {span}: {len(sel)}</b>"
        body = [line(r, now, when="updated") for r in sel]
    elif cmd == "todo":
        sel = [r for r in rows if r.get("status") in OPEN and (r.get("updated") or 0) >= since]
        sel.sort(key=lambda r: (0 if r.get("priority") == 1 else 1, -(r.get("updated") or 0)))
        head = f"<b>Waiting for you, {span}: {len(sel)}</b>" + (f"\n{_tally(sel)}" if sel else "")
        body = [line(r, now, when="updated", why=True) for r in sel]
    else:
        return []
    if not sel:
        if cmd == "todo":
            return [head + "\nNothing is waiting for you." + note]
        return [head + f"\nNothing in this window. A number looks further back: <code>{cmd} 30</code>." + note]
    more = f"<code>{cmd} {days // 2}</code>" if days >= 2 else ""
    return chunk([head, ""] + body, extra=note, more=more)


def chunk(lines: list[str], extra: str = "", more: str = "") -> list[str]:
    """Messages under Telegram's limit, at most MAX_MESSAGES; the last says how many lines did not fit."""
    msgs, cur, shown, total = [], "", 0, max(0, len(lines) - 2)
    for i, ln in enumerate(lines):
        add = ln if not cur else cur + "\n" + ln
        if len(add) > CHUNK:
            msgs.append(cur)
            if len(msgs) == MAX_MESSAGES:
                msgs[-1] += f"\n…and {total - shown} more." + (f" A shorter window: {more}" if more else "") + extra
                return msgs
            cur = ln
        else:
            cur = add
        if i >= 2:
            shown += 1
    if cur:
        msgs.append(cur + extra)
    return msgs


# ------------------------------------------------------------------ Telegram

class Telegram:
    def __init__(self, token: str, chat: str):
        self.token, self.chat = token, str(chat)

    def call(self, method: str, http_timeout: int = 40, **params) -> dict:
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}", json=params, timeout=http_timeout)
        except requests.RequestException as e:
            return {"ok": False, "description": type(e).__name__, "network": True}
        try:
            return r.json()
        except ValueError:
            return {"ok": False, "error_code": r.status_code, "description": "not JSON"}

    def download(self, file_path: str) -> bytes:
        r = requests.get(f"https://api.telegram.org/file/bot{self.token}/{file_path}", timeout=40)
        r.raise_for_status()
        return r.content

    def send(self, text: str) -> bool:
        params = {"chat_id": self.chat, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
        res = self.call("sendMessage", **params)
        if not res.get("ok") and res.get("error_code") == 429:   # too many requests: wait as told, once
            time.sleep(min(30, int((res.get("parameters") or {}).get("retry_after") or 5)))
            res = self.call("sendMessage", **params)
        if not res.get("ok") and res.get("error_code") == 400 and re.search(r"parse|entit|tag", str(res.get("description")), re.I):
            plain = html.unescape(re.sub(r"<[^>]+>", "", text))   # tags out first, then entities back to characters
            res = self.call("sendMessage", chat_id=self.chat, text=plain, link_preview_options={"is_disabled": True})
        return bool(res.get("ok"))


class Board:
    """The chat's pinned message: the applications.csv board (its rows, read again when the file changes)
    and the engine's waiting signal on its caption."""

    def __init__(self, tg: Telegram):
        self.tg, self.uid, self.rows = tg, None, None
        self.problem, self.waiting_until, self.checked = "", 0.0, 0.0

    def refresh(self, max_age: float = 5.0) -> bool:
        """False when Telegram could not be asked just now (nothing is remembered: the next look asks again)."""
        if time.time() - self.checked < max_age:
            return True
        res = self.tg.call("getChat", http_timeout=20, chat_id=self.tg.chat)
        if not res.get("ok"):
            self.problem = "I could not read the pinned applications.csv just now; try again in a minute."
            return False
        self.checked = time.time()
        msg = (res.get("result") or {}).get("pinned_message") or {}
        doc = msg.get("document") or {}
        if doc.get("file_name") != BOARD_NAME:
            self.waiting_until, self.rows, self.uid = 0.0, None, None
            self.problem = ("Another pinned message hides applications.csv: unpin it (I read the most recent pin)."
                            if msg else "What happened to each one shows once the resume engine has pinned "
                                        "applications.csv in this chat (after its next run).")
            return True
        edited = float(msg.get("edit_date") or msg.get("date") or 0)
        self.waiting_until = edited + WAIT_SECONDS if WAITING in (msg.get("caption") or "") else 0.0
        if doc.get("file_unique_id") != self.uid or self.rows is None:
            try:
                f = self.tg.call("getFile", file_id=doc["file_id"]).get("result") or {}
                self.rows = parse_board(self.tg.download(f["file_path"]).decode("utf-8", "replace"))
                self.uid = doc.get("file_unique_id")
            except Exception:  # noqa: BLE001
                self.checked, self.rows, self.uid = 0.0, None, None
                self.problem = "I could not read the pinned applications.csv just now; try again in a minute."
                return True     # the waiting signal was read; only the rows were not
        self.problem = ""
        return True

    def engine_waiting(self, fresh: bool = False) -> bool:
        """Whether the engine is waiting for a code. The fresh check (a code-like message or an edit is in hand)
        counts an unreadable board as waiting: better to answer a little later than to take the engine's code."""
        ok = self.refresh(0.0 if fresh else 5.0)
        if fresh and not ok:
            return True
        return time.time() < self.waiting_until

    def get(self) -> tuple[dict[str, dict] | None, str]:
        self.refresh(60.0)
        return (None if self.problem else self.rows), self.problem


TAP_RX = re.compile(r"^tap:(submit|skip):([A-Za-z0-9:_\-.]{1,40}):([0-9a-f]{8})$")


def parse_tap(cq: dict, chat: str) -> dict | None:
    """A tap on a card's button, from this chat only: {"id", "action", "key", "fp", "message_id"}; None otherwise."""
    msg = cq.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != str(chat):
        return None
    m = TAP_RX.match(cq.get("data") or "")
    if not m:
        return None
    return {"id": cq.get("id"), "action": m.group(1), "key": m.group(2), "fp": m.group(3), "message_id": msg.get("message_id")}


def dispatch_tap(t: dict) -> bool:
    """The tap, to the resume repository (its tap workflow records it). Needs RESUME_REPO and DISPATCH_TOKEN."""
    repo, token = os.environ.get("RESUME_REPO", "").strip(), os.environ.get("DISPATCH_TOKEN", "").strip()
    if not (repo and token):
        return False
    try:
        r = requests.post(f"https://api.github.com/repos/{repo}/dispatches", timeout=20,
                          headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                          json={"event_type": "job-tap", "client_payload": {"key": t["key"], "fp": t["fp"], "action": t["action"]}})
        return r.status_code == 204
    except requests.RequestException:
        return False


def handle_tap(tg: "Telegram", t: dict, send=None) -> bool:
    """Pass the tap on; on success take the card's buttons off so it cannot be tapped twice, and say so briefly. Without
    DISPATCH_TOKEN only a run on the Mac can take a tap, and while one is on this bot does not read the chat: say that, in a
    window that stays until it is closed, because tapping again cannot help."""
    ok = (send or dispatch_tap)(t)
    if ok:
        text = "Got it. It goes on your Mac's next run, if the form still matches this card." if t["action"] == "submit" else "Skipped."
        if t.get("message_id"):
            tg.call("editMessageReplyMarkup", chat_id=tg.chat, message_id=t["message_id"], reply_markup={"inline_keyboard": []})
    elif os.environ.get("DISPATCH_TOKEN", "").strip():
        text = "That tap did not go through. Tap again in a minute."
    else:
        text = NOT_NOW
    tg.call("answerCallbackQuery", callback_query_id=t["id"], text=text, show_alert=text == NOT_NOW)
    return ok


class Listener:
    """Which updates to answer, and the offset that confirms every update seen."""

    def __init__(self, chat: str):
        self.chat, self.offset, self.stats = str(chat), None, Counter()
        self.taps: list[dict] = []   # taps on cards seen by the last process() call

    def process(self, updates: list[dict], now: float) -> list[str]:
        """The texts to answer, oldest first; moves self.offset past every update given. Taps on cards go to
        self.taps."""
        todo, self.taps = [], []
        for u in sorted(updates, key=lambda u: u["update_id"]):
            self.offset = max(self.offset or 0, u["update_id"] + 1)
            if u.get("callback_query"):
                t = parse_tap(u["callback_query"], self.chat)
                if t:
                    self.taps.append(t)
                continue
            msg = u.get("message") or u.get("edited_message")
            if not msg or str((msg.get("chat") or {}).get("id")) != self.chat:
                continue    # another chat, a channel post: nothing to answer
            text = msg.get("text") or ""
            if not text.strip() or is_code_like(text):
                continue
            if u.get("edited_message") and not parse_command(text):
                continue    # an edit gets an answer only when it is now a command
            if now - float(msg.get("edit_date") or msg.get("date") or now) > STALE_SECONDS:
                self.stats["stale"] += 1
                continue
            todo.append(text)
        return todo


def needs_engine(updates: list[dict], chat: str) -> bool:
    """A code-like message or an edit from him, which may be meant for the engine: look at its signal first."""
    for u in updates:
        msg = u.get("message") or u.get("edited_message") or {}
        if str((msg.get("chat") or {}).get("id")) == str(chat) and (u.get("edited_message") or is_code_like(msg.get("text") or "")):
            return True
    return False


def reply(tg: Telegram, board: Board, text: str, hits_path: Path = HITS) -> int:
    cmd, days = parse_command(text) or ("help", None)
    rows, problem = board.get() if cmd != "help" else (None, "")
    sent = 0
    for m in answer(cmd, days, load_hits(hits_path), rows, board_problem=problem):
        sent += tg.send(m)
    return sent


def listen(tg: Telegram, stop_file: str | None, max_seconds: int, hits_path: Path = HITS) -> Counter:
    tg.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in MENU])
    board, lis = Board(tg), Listener(tg.chat)
    pending: list[str] = []   # answers held back by a failed confirm: sent after the next poll that carries the offset
    end = time.time() + max_seconds
    while time.time() < end and not (stop_file and os.path.exists(stop_file)):
        if board.engine_waiting():           # the engine is reading the queue for a code: leave it alone
            lis.stats["stood_down"] += 1
            time.sleep(5)
            continue
        params = {"timeout": POLL_SECONDS, "allowed_updates": ["message", "edited_message", "callback_query"]}
        if lis.offset is not None:
            params["offset"] = lis.offset
        res = tg.call("getUpdates", http_timeout=POLL_SECONDS + 30, **params)
        if not res.get("ok"):
            lis.stats["conflict" if res.get("error_code") == 409 else "error"] += 1
            time.sleep(2 if res.get("error_code") == 409 else 5)
            continue
        if pending:   # this poll carried lis.offset, so the messages behind those answers are confirmed now
            for text in pending:
                try:
                    reply(tg, board, text, hits_path)
                    lis.stats["answered"] += 1
                except Exception:  # noqa: BLE001
                    lis.stats["error"] += 1
            pending = []
        ups = res.get("result") or []
        if not ups:
            continue
        if needs_engine(ups, tg.chat) and board.engine_waiting(fresh=True):
            lis.stats["stood_down"] += 1     # leave these unconfirmed for the engine; answer them once it is done
            time.sleep(3)
            continue
        before = lis.offset
        todo = lis.process(ups, time.time())
        if lis.offset != before:             # confirm first: a run that stops mid-answer never repeats it
            c = tg.call("getUpdates", http_timeout=20, offset=lis.offset, timeout=0)
            if not c.get("ok"):
                # Maybe confirmed, maybe not (a lost response looks the same as a refusal): keep the new offset and
                # answer once the next poll, which carries it, succeeds. If the run stops first, nothing is sent:
                # a lost answer can be asked again, a repeated one cannot be taken back.
                pending.extend(todo)
                lis.stats["conflict" if c.get("error_code") == 409 else "error"] += 1
                time.sleep(2)
                continue
        for t in lis.taps:
            try:
                lis.stats["tapped" if handle_tap(tg, t) else "error"] += 1
            except Exception:  # noqa: BLE001
                lis.stats["error"] += 1
        for text in todo:
            try:
                reply(tg, board, text, hits_path)
                lis.stats["answered"] += 1
            except Exception:  # noqa: BLE001
                lis.stats["error"] += 1
    return lis.stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    li = sub.add_parser("listen")
    li.add_argument("--stop-file")
    li.add_argument("--max-seconds", type=int, default=800)
    ask = sub.add_parser("ask", help="print the answer to a command here instead of sending it")
    ask.add_argument("text")
    args = ap.parse_args(argv)
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(), os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if args.cmd == "ask":
        rows, problem = Board(Telegram(token, chat)).get() if (token and chat) else (None, "")
        cmd, days = parse_command(args.text) or ("help", None)
        for m in answer(cmd, days, load_hits(), rows, board_problem=problem):
            print(html.unescape(re.sub(r"<[^>]+>", "", m)), end="\n\n")
        return 0
    if not (token and chat):
        print("bot: no Telegram bot configured", flush=True)
        return 0
    t0 = time.time()
    try:
        stats = listen(Telegram(token, chat), args.stop_file, args.max_seconds)
    except Exception as e:  # noqa: BLE001  (the type only: this log is public)
        print(f"bot: stopped by {type(e).__name__} after {int(time.time() - t0)} s", flush=True)
        return 0
    print(f"bot: ran {int(time.time() - t0)} s, errors {stats['error']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
