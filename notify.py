"""Push notifications. Telegram and ntfy are both free; set either or both.

    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   Telegram bot
    NTFY_TOPIC                             ntfy topic name
    NTFY_TOKEN                             optional ntfy access token (free account). Without one,
                                           ntfy.sh counts messages per sending address, and shared
                                           addresses such as GitHub's can hit the daily quota
    NTFY_SERVER                            optional, default https://ntfy.sh
    WEBHOOK_URL                            optional, gets a JSON POST per alert
"""
from __future__ import annotations

import html
import os
import time

import requests

PRI = {1: ("🔴", "P1"), 2: ("🟠", "P2"), 3: ("⚪", "P3")}
FAMILY = {"strategy_ops": "Strategy & Ops", "product": "Product", "gtm": "GTM", "risk": "Risk",
          "markets": "Markets ops", "consulting": "Consulting", "finance": "Finance", "venture": "Venture",
          "analytics": "Analytics", "product_marketing": "Product marketing", "partnerships": "Partnerships",
          "supply_chain": "Supply chain", "general_business": "Business"}


def age_text(posted: float | None, now: float | None = None) -> str:
    if not posted:
        return "just found"
    d = max(0, (now or time.time()) - posted)
    if d < 3600:
        return f"posted {int(d // 60)} min ago"
    if d < 86400:
        return f"posted {int(d // 3600)} h ago"
    return f"posted {int(d // 86400)} d ago"


def _line(hit: dict) -> str:
    d = hit["decision"]
    level = "intern / new grad" if d["level"] == "student" else "entry full-time"
    return f"{FAMILY.get(d['family'], d['family'])} · {level} · score {d['score']}"


class Notifier:
    def __init__(self, env=None, dry_run: bool = False):
        e = env or os.environ
        self.tg_token = e.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.tg_chat = e.get("TELEGRAM_CHAT_ID", "").strip()
        self.ntfy_topic = e.get("NTFY_TOPIC", "").strip()
        self.ntfy_server = (e.get("NTFY_SERVER", "") or "https://ntfy.sh").rstrip("/")
        self.ntfy_token = e.get("NTFY_TOKEN", "").strip()
        self.webhook = e.get("WEBHOOK_URL", "").strip()
        self.dry, self.sent, self.errors = dry_run, 0, []

    @property
    def configured(self) -> bool:
        return bool((self.tg_token and self.tg_chat) or self.ntfy_topic or self.webhook)

    def job(self, hit: dict) -> bool:
        """Send one alert. True when at least one channel accepted it."""
        j, d = hit["job"], hit["decision"]
        emoji, label = PRI[d["priority"]]
        loc = j.get("location") or "location not listed"
        when, terms = age_text(j.get("posted")), (j.get("extra") or {}).get("terms")
        if self.dry:
            print(f"  [{label}] {j['company']} | {j['title']} | {loc[:60]} | {when} | {j['url']}")
            self.sent += 1
            return True
        ok = []
        if self.tg_token and self.tg_chat:
            ok.append(self._telegram(
                f"{emoji} <b>{html.escape(j['company'])}</b>  ·  {label}\n<b>{html.escape(j['title'])}</b>\n"
                f"📍 {html.escape(loc[:120])}\n🕒 {when}{' · ' + html.escape(terms) if terms else ''}\n"
                f"{html.escape(_line(hit))}", j["url"], silent=d["priority"] == 3))
        if self.ntfy_topic:
            ok.append(self._ntfy(f"{j['company']}: {j['title']}"[:180], f"{loc[:100]}\n{when}\n{_line(hit)}", j["url"],
                                 {1: 5, 2: 3, 3: 2}[d["priority"]],
                                 {1: "rotating_light", 2: "briefcase", 3: "page_facing_up"}[d["priority"]]))
        if self.webhook:
            ok.append(self._webhook({"job": j, "decision": d}))
        self.sent += 1 if any(ok) else 0
        return any(ok) or not ok

    def digest(self, hits: list[dict], heading: str = "More new postings") -> bool:
        if not hits:
            return True
        if self.dry:
            print(f"  [digest] {heading} ({len(hits)})")
            for h in hits:
                j = h["job"]
                print(f"      {j['company']} | {j['title']} | {(j.get('location') or '')[:40]} | {j['url']}")
            self.sent += 1
            return True
        ok = []
        if self.tg_token and self.tg_chat:
            rows = [f"⚪ <b>{html.escape(heading)}</b> ({len(hits)})"]
            for h in hits:
                j = h["job"]
                rows.append(
                    f"• <a href=\"{html.escape(j['url'], quote=True)}\">{html.escape(j['company'])}: "
                    f"{html.escape(j['title'][:90])}</a>\n   {html.escape((j.get('location') or '')[:60])} · "
                    f"{age_text(j.get('posted'))}")
            ok.append(self._telegram("\n".join(rows), None, silent=True))
        if self.ntfy_topic:
            body = "\n".join(f"{h['job']['company']}: {h['job']['title'][:80]}\n{h['job']['url']}" for h in hits)
            ok.append(self._ntfy(f"{heading} ({len(hits)})", body[:3800], hits[0]["job"]["url"], 2, "page_facing_up"))
        if self.webhook:
            ok.append(self._webhook({"digest": heading, "jobs": [h["job"] for h in hits]}))
        self.sent += 1 if any(ok) else 0
        return any(ok) or not ok

    def text(self, message: str, silent: bool = True):
        """Plain status message (first-run summary, errors)."""
        if self.dry:
            print("  [text]", message.replace("\n", " | "))
            return
        if self.tg_token and self.tg_chat:
            self._telegram(html.escape(message), None, silent=silent)
        if self.ntfy_topic:
            self._ntfy("Job watcher", message, None, 2, "information_source")

    def _webhook(self, payload: dict) -> bool:
        try:
            return requests.post(self.webhook, json=payload, timeout=15).status_code < 300
        except requests.RequestException as ex:
            self.errors.append(f"webhook: {type(ex).__name__}")
            return False

    def _telegram(self, text: str, url: str | None, silent: bool) -> bool:
        payload = {"chat_id": self.tg_chat, "text": text[:4000], "parse_mode": "HTML",
                   "disable_web_page_preview": True, "disable_notification": silent}
        if url:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": "Open posting", "url": url}]]}
        for _ in range(3):
            try:
                r = requests.post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage", json=payload, timeout=20)
            except requests.RequestException as ex:
                self.errors.append(f"telegram: {type(ex).__name__}")
                time.sleep(2)
                continue
            if r.status_code == 200:
                time.sleep(1.1)  # stay under one message per second per chat
                return True
            if r.status_code == 429:
                time.sleep(min(int((r.json().get("parameters") or {}).get("retry_after", 5)), 30) + 1)
                continue
            self.errors.append(f"telegram: HTTP {r.status_code} {r.text[:120]}")
            return False
        return False

    def _ntfy(self, title: str, body: str, url: str | None, priority: int, tags: str) -> bool:
        payload = {"topic": self.ntfy_topic, "title": title, "message": body, "priority": priority, "tags": [tags]}
        if url:
            payload["click"] = url
            payload["actions"] = [{"action": "view", "label": "Open posting", "url": url}]
        headers = {"Authorization": f"Bearer {self.ntfy_token}"} if self.ntfy_token else {}
        try:
            r = requests.post(self.ntfy_server, json=payload, headers=headers, timeout=20)
            time.sleep(0.3)
            if r.status_code == 200:
                return True
            self.errors.append(f"ntfy: HTTP {r.status_code} {r.text[:90]}")
        except requests.RequestException as ex:
            self.errors.append(f"ntfy: {type(ex).__name__}")
        return False


def send_document(path: str, caption: str = "", env=None) -> bool:
    """Send a file (a tailored resume PDF) to the Telegram chat."""
    e = env or os.environ
    token, chat = e.get("TELEGRAM_BOT_TOKEN", "").strip(), e.get("TELEGRAM_CHAT_ID", "").strip()
    if not (token and chat):
        return False
    with open(path, "rb") as fh:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendDocument",
                          data={"chat_id": chat, "caption": caption[:1000], "parse_mode": "HTML"},
                          files={"document": (os.path.basename(path), fh, "application/pdf")}, timeout=60)
    return r.status_code == 200
