"""The Telegram bot (tools/bot.py): commands, answers, the board, and the listen loop against a fake Telegram
that keeps Bot API offset semantics. No network."""
from __future__ import annotations

import json
import re
import sys
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import bot  # noqa: E402

NOW = 1_797_000_000.0
CHAT = "555"


def hit(key, pri, company, title, found, loc="New York, NY", url=None):
    return {"job": {"key": key, "company": company, "title": title, "location": loc, "url": url or f"https://x.test/{key}",
                    "posted": found - 3600}, "decision": {"priority": pri, "family": "product", "level": "student"},
            "found": found}


def hits_file(tmp_path, rows):
    p = tmp_path / "hits.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return p


BOARD = ("key,priority,status,company,title,city,posted,updated,url,reason\n"
         "gh:1,1,submitted,Acme,Strategy Intern,\"New York, NY\",2026-12-10,2026-12-11T19:44,https://x.test/gh:1,\n"
         "gh:2,2,needs_you,Beta <Co>,Ops & Risk Intern,Austin,2026-12-10,2026-12-11T18:00,https://x.test/gh:2,Workday: apply by hand\n"
         "gh:3,2,needs_local,Gamma,Product Intern,Toronto,2026-12-09,2026-11-01T17:00,https://x.test/gh:3,CAPTCHA: your computer\n"
         "gh:old,,submitted,Pruned Co,Old Role,,,2026-11-02T10:00,https://x.test/old,\n")


def msg(uid, text, age=5, chat=CHAT, now=NOW, edited=False):
    m = {"chat": {"id": int(chat)}, "date": now - age, "text": text}
    return {"update_id": uid, ("edited_message" if edited else "message"): m}


def test_parse_command_and_code_like():
    assert bot.parse_command("/p1") == ("p1", None) and bot.parse_command("p2 7") == ("p2", 7)
    assert bot.parse_command("/applied@MyJobsBot 30") == ("applied", 30) and bot.parse_command("Status") == ("stats", None)
    assert bot.parse_command("recent 3d") == ("recent", 3) and bot.parse_command("applied 2w") == ("applied", 14)
    assert bot.parse_command("applied all") == ("applied", 0) and bot.parse_command("todo 30 days") == ("todo", 30)
    assert bot.parse_command("hello there") is None and bot.parse_command("/p3") is None
    for code in ("AB12CD34", "ab12 cd34", "K7P2-QW9X", "QWERTYUI", "Qwertyui", "12345678"):
        assert bot.is_code_like(code), code
    for text in ("recent", "applied 3", "recent 3d", "/applied", "p1 30 days", "hello", "p1", "todo 1000"):
        assert not bot.is_code_like(text), text


def test_listener_confirms_everything_it_sees():
    lis = bot.Listener(CHAT)
    todo = lis.process([msg(10, "/p1"), msg(11, "AB12CD34"), msg(12, "applied 3"), msg(13, "/p2", chat="999"),
                        msg(14, "/stats", age=4000), msg(15, "AB12CD35", edited=True)], NOW)
    assert todo == ["/p1", "applied 3"]          # a code, another chat, a stale message and an edit get no answer
    assert lis.offset == 16 and lis.stats["stale"] == 1


def test_needs_engine():
    assert bot.needs_engine([msg(1, "AB12CD34")], CHAT) and bot.needs_engine([msg(1, "x", edited=True)], CHAT)
    assert not bot.needs_engine([msg(1, "/p1"), msg(2, "AB12CD34", chat="999")], CHAT)


def test_answers_with_board(tmp_path):
    hp = hits_file(tmp_path, [hit("gh:1", 1, "Acme", "Strategy Intern", NOW - 7200), hit("gh:2", 2, "Beta <Co>", "Ops & Risk Intern", NOW - 3 * 3600),
                              hit("gh:3", 2, "Gamma", "Product Intern", NOW - 86400 - 60, loc="Toronto | Canada"),
                              hit("gh:4", 1, "Delta", "New Grad PM", NOW - 600), hit("gh:5", 3, "Eps", "P3 role", NOW - 60)])
    hits, board = bot.load_hits(hp), bot.parse_board(BOARD)
    p1 = bot.answer("p1", None, hits, board, now=NOW)[0]
    assert "P1 matches, last 7 days: 2" in p1 and "✅ P1" in p1 and "🆕 P1" in p1 and "Eps" not in p1
    assert p1.index("Delta") < p1.index("Acme")                     # newest first
    p2 = bot.answer("p2", None, hits, board, now=NOW)[0]
    assert "Beta &lt;Co&gt;: Ops &amp; Risk Intern" in p2 and "· Toronto ·" in p2 and "✋ P2" in p2 and "💻 P2" in p2
    applied = bot.answer("applied", 0, hits, board, now=NOW)[0]
    assert "Acme" in applied and "Pruned Co" in applied and "Beta" not in applied   # the board keeps rows hits pruned
    todo = bot.answer("todo", None, hits, board, now=NOW)[0]
    assert "all time: 2" in todo and "Workday: apply by hand" in todo and "CAPTCHA" in todo and "Acme" not in todo  # old rows too
    stats = bot.answer("stats", None, hits, board, now=NOW)[0]
    assert "Last 7 days" in stats and "P1 2" in stats and "Waiting for you now</b>: 2" in stats
    assert "/p1" in bot.answer("help", None, hits, None, now=NOW)[0]
    for m in (p1, p2, applied, todo, stats):
        assert m.count("<a ") == m.count("</a>") and m.count("<b>") == m.count("</b>") and m.count("<i>") == m.count("</i>")


def test_answers_without_board(tmp_path):
    hits = bot.load_hits(hits_file(tmp_path, [hit("gh:1", 1, "Acme", "Strategy Intern", NOW - 7200)]))
    p1 = bot.answer("p1", None, hits, None, now=NOW)[0]
    assert "• P1" in p1 and "🆕" not in p1 and "applications.csv" in p1
    hidden = bot.answer("applied", None, hits, None, now=NOW, board_problem="Another pinned message hides applications.csv: unpin it.")
    assert "unpin" in hidden[0]


def test_long_answers_split_under_the_limit(tmp_path):
    rows = [hit(f"gh:{i}", 2, f"Company {i}", "A fairly long product operations internship title " * 2, NOW - i * 60) for i in range(400)]
    msgs = bot.answer("p2", None, bot.load_hits(hits_file(tmp_path, rows)), {}, now=NOW)
    assert len(msgs) == bot.MAX_MESSAGES and all(len(m) <= 4096 for m in msgs)
    m = re.search(r"and (\d+) more", msgs[-1])
    shown = sum(m2.count("🆕") for m2 in msgs) - 1   # the tally line counts one icon
    assert m and int(m.group(1)) + shown == 400
    one_day = bot.answer("p2", 1, bot.load_hits(hits_file(tmp_path, rows)), {}, now=NOW)
    assert "shorter window" not in one_day[-1]


class FakeTG:
    """Telegram with its offset rule: a getUpdates offset deletes every update below it."""

    def __init__(self, updates, caption="📋 1 applied", edit_date=None, board_text=BOARD):
        self.chat, self.updates, self.board_text = CHAT, list(updates), board_text
        self.caption, self.edit_date = caption, edit_date
        self.sent, self.calls, self.lock = [], [], threading.Lock()

    def call(self, method, http_timeout=40, **p):
        with self.lock:
            self.calls.append((method, p.get("offset")))
            if method == "getUpdates":
                off = p.get("offset") or 0
                if off:
                    self.updates = [u for u in self.updates if u["update_id"] >= off]
                return {"ok": True, "result": list(self.updates)}
            if method == "getChat":
                pm = {"message_id": 7, "from": {"is_bot": True}, "date": time.time() - 3600, "caption": self.caption,
                      "document": {"file_name": "applications.csv", "file_id": "F", "file_unique_id": "U1"}}
                if self.edit_date:
                    pm["edit_date"] = self.edit_date
                return {"ok": True, "result": {"pinned_message": pm}}
            if method == "getFile":
                return {"ok": True, "result": {"file_path": "documents/file_1.csv"}}
            return {"ok": True, "result": True}

    def download(self, path):
        return self.board_text.encode()

    def send(self, text):
        self.sent.append(text)
        return True


def _run(tg, tmp_path, seconds=3.0, hits=None):
    hp = hits_file(tmp_path, hits or [hit("gh:1", 1, "Acme", "Strategy Intern", time.time() - 7200)])
    stop = tmp_path / "stop"
    stop.unlink(missing_ok=True)
    threading.Timer(seconds, stop.touch).start()
    old = bot.POLL_SECONDS
    bot.POLL_SECONDS = 0
    try:
        return bot.listen(tg, str(stop), 30, hits_path=hp)
    finally:
        bot.POLL_SECONDS = old


def test_listen_answers_once_and_confirms_before_answering(tmp_path):
    now = time.time()
    tg = FakeTG([msg(1, "/p1", now=now), msg(2, "AB12CD34", now=now)])
    stats = _run(tg, tmp_path)
    assert stats["answered"] == 1 and len(tg.sent) == 1 and "Acme" in tg.sent[0] and "✅" in tg.sent[0]
    assert tg.updates == []                                   # both confirmed: the next run answers nothing again
    first_confirm = next(i for i, c in enumerate(tg.calls) if c == ("getUpdates", 3))
    assert first_confirm < len(tg.calls)
    # a second run on the same queue answers nothing
    tg2 = FakeTG(tg.updates)
    assert _run(tg2, tmp_path, 1.5)["answered"] == 0 and tg2.sent == []


def test_listen_stands_down_while_the_engine_waits(tmp_path):
    now = time.time()
    tg = FakeTG([msg(1, "AB12CD34", now=now), msg(2, "/p1", now=now)], caption="📋 x\n🔐 Waiting for your code until 10:00 UTC",
                edit_date=now)
    stats = _run(tg, tmp_path, 2.5)
    assert stats["stood_down"] >= 1 and tg.sent == []
    assert [u["update_id"] for u in tg.updates] == [1, 2]       # nothing confirmed: the engine still sees the code
    assert not [c for c in tg.calls if c[0] == "getUpdates"]
    # an old waiting line (a run that died) does not stop the bot
    tg = FakeTG([msg(2, "/p1", now=now)], caption="📋 x\n🔐 Waiting for your code until 10:00 UTC", edit_date=now - 3600)
    assert _run(tg, tmp_path, 2.0)["answered"] == 1


def test_send_falls_back_only_on_a_formatting_error(monkeypatch):
    tg = bot.Telegram("t", CHAT)
    answers = [{"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"}, {"ok": True}]
    calls = []
    monkeypatch.setattr(tg, "call", lambda method, **p: (calls.append(p), answers.pop(0))[1])
    assert tg.send("<b>Beta &lt;Co&gt;</b>") and calls[1]["text"] == "Beta <Co>" and "parse_mode" not in calls[1]
    calls.clear()
    monkeypatch.setattr(tg, "call", lambda method, **p: (calls.append(p), {"ok": False, "description": "Timeout", "network": True})[1])
    assert not tg.send("<b>x</b>") and len(calls) == 1          # a timeout may have delivered it: no blind resend


def test_a_failed_confirm_means_no_answer_yet(tmp_path):
    """The confirm must succeed before anything is sent: otherwise the next run would answer again."""
    now = time.time()
    tg = FakeTG([msg(1, "/p1", now=now)])
    real = tg.call
    fails = [1]
    def call(method, http_timeout=40, **p):
        if method == "getUpdates" and p.get("offset") == 2 and fails:
            fails.pop()
            with tg.lock:
                tg.calls.append((method, p.get("offset")))
            return {"ok": False, "error_code": 409, "description": "Conflict"}
        return real(method, http_timeout, **p)
    tg.call = call
    sends = []
    tg.send = lambda text: (sends.append(len(tg.calls)), True)[1]
    stats = _run(tg, tmp_path, 3.0)
    assert stats["answered"] == 1 and stats["conflict"] >= 1 and len(sends) == 1
    confirms = [i for i, c in enumerate(tg.calls) if c == ("getUpdates", 2)]
    assert confirms[0] < confirms[1] < sends[0]                   # failed confirm, no answer; confirmed, then answered


def test_unreadable_board_counts_as_waiting_for_codes(tmp_path):
    now = time.time()
    tg = FakeTG([msg(1, "AB12CD34", now=now)])
    real = tg.call
    tg.call = lambda method, http_timeout=40, **p: ({"ok": False, "description": "Timeout"} if method == "getChat" else real(method, http_timeout, **p))
    stats = _run(tg, tmp_path, 2.5)
    assert stats["stood_down"] >= 1 and [u["update_id"] for u in tg.updates] == [1]    # the code was not confirmed


def test_edits_and_given_up_rows(tmp_path):
    lis = bot.Listener(CHAT)
    assert lis.process([msg(1, "/p1", edited=True), msg(2, "thanks", edited=True)], NOW) == ["/p1"]
    board = bot.parse_board(BOARD + "gh:9,2,error,Zeta,Analyst,Boston,,2026-12-11T10:00,https://x.test/9,"
                                    "the engine gave up after 3 tries: apply by hand\n")
    todo = bot.answer("todo", None, {}, board, now=NOW)[0]
    assert "Zeta" in todo and "gave up" in todo


def test_a_confirm_that_applied_but_lost_its_reply_still_answers_once(tmp_path):
    """Telegram applied the confirm but the response was lost: the command is answered exactly once."""
    now = time.time()
    tg = FakeTG([msg(1, "/p1", now=now)])
    real = tg.call
    lost = [1]
    def call(method, http_timeout=40, **p):
        res = real(method, http_timeout, **p)
        if method == "getUpdates" and p.get("offset") == 2 and lost:
            lost.pop()
            return {"ok": False, "description": "ReadTimeout", "network": True}   # applied on the server, reply lost
        return res
    tg.call = call
    stats = _run(tg, tmp_path, 3.0)
    assert stats["answered"] == 1 and len(tg.sent) == 1 and tg.updates == []
    tg2 = FakeTG(tg.updates)
    assert _run(tg2, tmp_path, 1.5)["answered"] == 0


# ------------------------------------------------------------------ tap-to-submit

def cq(uid, data, chat=CHAT, message_id=42):
    return {"update_id": uid, "callback_query": {"id": f"cb{uid}", "data": data,
                                                 "message": {"message_id": message_id, "chat": {"id": int(chat)}}}}


def test_parse_tap_only_from_this_chat_and_well_formed():
    t = bot.parse_tap(cq(1, "tap:submit:gh:123:ab12cd34")["callback_query"], CHAT)
    assert t == {"id": "cb1", "action": "submit", "key": "gh:123", "fp": "ab12cd34", "message_id": 42}
    assert bot.parse_tap(cq(1, "tap:skip:ab:0f-1:ab12cd34")["callback_query"], CHAT)["action"] == "skip"
    assert bot.parse_tap(cq(1, "tap:submit:gh:1:ab12cd34", chat="999")["callback_query"], CHAT) is None
    for bad in ("tap:delete:gh:1:ab12cd34", "tap:submit:gh 1:ab12cd34", "tap:submit:gh:1:XYZ", "hello", ""):
        assert bot.parse_tap(cq(1, bad)["callback_query"], CHAT) is None, bad


def test_handle_tap_passes_it_on_and_takes_the_buttons_off():
    tg, got = FakeTG([]), []
    t = bot.parse_tap(cq(1, "tap:submit:gh:1:ab12cd34")["callback_query"], CHAT)
    assert bot.handle_tap(tg, t, send=lambda x: got.append(x) or True)
    assert got == [t]
    assert [c[0] for c in tg.calls] == ["editMessageReplyMarkup", "answerCallbackQuery"]
    tg2 = FakeTG([])
    assert not bot.handle_tap(tg2, t, send=lambda x: False)
    assert [c[0] for c in tg2.calls] == ["answerCallbackQuery"], "a tap that did not go through keeps its buttons"


def test_a_tap_that_cannot_go_anywhere_says_so(monkeypatch):
    t, said = bot.parse_tap(cq(1, "tap:submit:gh:1:ab12cd34")["callback_query"], CHAT), []
    tg = types.SimpleNamespace(chat=CHAT, call=lambda method, **p: said.append((method, p)))
    for token, alert, words in (("", True, "only while it is applying"), ("x", False, "Tap again")):
        monkeypatch.setenv("DISPATCH_TOKEN", token)
        said.clear()
        assert not bot.handle_tap(tg, t, send=lambda x: False)
        [(method, p)] = said
        assert method == "answerCallbackQuery" and words in p["text"] and p["show_alert"] is alert and len(p["text"]) <= 200, said


def test_dispatch_tap_needs_the_repo_and_token(monkeypatch):
    monkeypatch.delenv("RESUME_REPO", raising=False)
    monkeypatch.delenv("DISPATCH_TOKEN", raising=False)
    assert bot.dispatch_tap({"key": "gh:1", "fp": "ab12cd34", "action": "submit"}) is False


def test_listen_passes_taps_on_once_and_still_answers_commands(tmp_path, monkeypatch):
    now = time.time()
    seen = []
    monkeypatch.setattr(bot, "dispatch_tap", lambda t: seen.append(t) or True)
    tg = FakeTG([cq(1, "tap:submit:gh:1:ab12cd34"), msg(2, "/p1", now=now), cq(3, "tap:submit:gh:9:ab12cd34", chat="999")])
    stats = _run(tg, tmp_path)
    assert [t["key"] for t in seen] == ["gh:1"], "only this chat's tap, once"
    assert stats["tapped"] == 1 and stats["answered"] == 1
    assert tg.updates == []
    assert any(c[0] == "getUpdates" for c in tg.calls)
