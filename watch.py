#!/usr/bin/env python3
"""Job watcher.

    python watch.py auto              what the workflow runs every 10 minutes: the fast pass,
                                      plus the hourly feeds and Workday slice and the daily
                                      clean-up when they are due (tracked in state/meta.json)
    python watch.py fast              tier-listed boards, boards that have matched before,
                                      and a rotating slice of the rest
    python watch.py feeds workday     aggregator lists, the Workable feed, one Workday slice
    python watch.py daily             catch-all dataset, clean-up
    python watch.py all --dry-run     try everything locally: prints, sends and saves nothing

State lives in state/ and data/ and is committed back to the repo by the
GitHub Actions workflow, so each run only alerts on postings it has not seen.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import zlib
from pathlib import Path

import requests

import sources as S
from matcher import Matcher, fuzzy_key, role_key
from notify import Notifier

HERE = Path(__file__).parent
STATE, DATA, COMP = HERE / "state", HERE / "data", HERE / "companies"

# Runs needed to cover each system's whole board list. Tier-listed boards and
# every board that has ever produced a match are checked on every run; the
# rest rotate, so no system sees more than a few requests a second on average.
ROTATION = {"greenhouse": 3, "lever": 4, "ashby": 8, "smartrecruiters": 6}
WORKDAY_SLICES = 12
SEEN_KEEP_DAYS, HITS_KEEP = 150, 4000
REPOST_DAYS = 30           # same company, title and city under a new id within this window: a repost, no alert
LATE_APPLY_DAYS = 14       # a strong match first seen late still gets a resume when the posting is this fresh
DISPATCH_MAX = 24          # matches handed to the resume repo per run (the rest follow via data/hits.jsonl)
ASHBY_LOOKUPS = 40        # full Ashby board downloads a run may spend on finding posting dates
CAPPED = object()         # _ashby_posted: no lookup budget left this run
PRODUCTIVE_DAYS = 120     # a board stays in the every-run "hot" set this long after its last alert
HOT_MAX_PER_KIND = 300    # ... and at most this many such boards per kind, so rotation slices keep their budget
BOARD_KINDS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workday")
# Share of the run's time budget each mode gets when several run together (normalised).
MODE_SHARE = {"fast": 0.55, "feeds": 0.20, "workday": 0.15, "daily": 0.10}
FEEDS_EVERY, DAILY_EVERY = 3600 - 150, 86400 - 900   # "auto": how often the slow modes are due


def today() -> int:
    return int(time.time() // 86400)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def save_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":"), sort_keys=True))
    tmp.replace(path)


def read_list(name: str) -> list[str]:
    p = COMP / f"{name}.txt"
    if not p.exists():
        return []
    return [x.strip() for x in p.read_text().splitlines() if x.strip() and not x.startswith("#")]


def in_slice(board: str, n: int, idx: int) -> bool:
    return n <= 1 or zlib.crc32(board.encode()) % n == idx


def config_hash() -> str:
    """Changes to the matching rules re-baseline every source. The excluded employer is a
    secret: only its length goes into the (public) hash, never the value."""
    h = hashlib.sha256()
    for name in ("filters.yaml", "tiers.yaml"):
        h.update((HERE / name).read_bytes())
    h.update(str(len(os.environ.get("EXCLUDE_COMPANY", ""))).encode())
    return h.hexdigest()[:16]


def wants_resume(d: dict, job: dict, found: float, floor: int) -> bool:
    """Which matches the resume repo should build for: strong ones, and strong ones that were
    first seen a little late while the posting is still fresh enough to be worth applying to."""
    if int(d.get("priority") or 3) <= floor:
        return True
    if d.get("late") and int(d.get("priority_fresh") or 3) <= floor:
        posted = job.get("posted")
        return bool(posted) and found - posted <= LATE_APPLY_DAYS * 86400
    return False


class Watcher:
    def __init__(self, args):
        self.args = args
        self.m = Matcher()
        self.cfg, self.n = self.m.cfg, self.m.cfg["notify"]
        self.names = load_json(COMP / "names.json", {})
        self.names.update({f"wd:{k}": v for k, v in self.m.workday_names.items()})
        self.seen: dict[str, int] = load_json(STATE / "seen.json", {}).get("seen", {})
        self.meta = load_json(STATE / "meta.json", {})
        for k, v in (("productive", {}), ("dead", {}), ("baselined", []), ("boards", {}), ("dispatch", {})):
            self.meta.setdefault(k, v)
        self.meta.pop("ticks", None)  # slices are chosen by the clock now
        # A source is "baselined" once it has run under the current filters. Until
        # then its existing postings are recorded quietly and only fresh ones alert,
        # so neither the first run nor a filter change floods the phone.
        if self.meta.get("cfg") != config_hash():
            self.meta["cfg"], self.meta["baselined"] = config_hash(), []
        self.first_run = not self.meta.get("first_run_done")
        self.hits: list[dict] = []
        self.stats: dict = {}
        self.deadline = time.time() + args.budget
        self.notifier = Notifier(dry_run=args.dry_run)
        self._ashby_dates: dict[str, dict] = {}
        self._dead_now: set[str] = set()
        self._alive_now: set[str] = set()
        self._touched: set[str] = set()
        self._ran: list[str] = []

    # ------------------------------------------------------------ intake
    def consider(self, jobs, source: str):
        now, day = time.time(), today()
        src_baseline = source not in self.meta["baselined"]
        self._touched.add(source)
        for job in jobs:
            d = self.m.classify(job, now)
            if not d:
                continue
            key, fz, ro = job["key"], fuzzy_key(job), role_key(job)
            if key in self.seen:
                self.seen[key] = day  # still open: keep remembering it, so it never re-alerts
                continue
            if job["ats"] == "ashby" and job.get("posted") is None:
                posted = self._ashby_posted(job)  # also fills in the country
                if posted is CAPPED:
                    continue   # no lookup budget left this run: not seen, looked at again next run
                job["posted"] = posted
                d = self.m.classify(job, now)
                if not d:
                    self.seen[key] = day
                    continue
            board_id = f"{job['ats']}:{job['board']}" if job["ats"] in BOARD_KINDS and job.get("board") else ""
            # A source is baselined once a full pass has recorded its postings; a board that
            # joined a slice later (list refresh, new tier entry) is baselined on its own.
            baseline = src_baseline or (bool(board_id) and board_id not in self.meta["boards"])
            fresh = (self.n["first_run_days"] if baseline else self.n["max_age_days"]) * 86400
            self.seen[key] = day
            if day - self.seen.get(fz, -10**6) <= REPOST_DAYS:
                continue  # same role, same city, new id: a repost
            if day - self.seen.get(ro, -10**6) <= self.n["repeat_role_days"]:
                continue  # same role, another city: already alerted
            age = (now - job["posted"]) if job.get("posted") else None
            if baseline:
                if age is None or age > fresh:
                    continue
            elif age is not None and job["ats"] != "lever":  # Lever's createdAt is a draft date, not the publish time
                if age > self.n["late_days"] * 86400:
                    continue
                if age > fresh:
                    d["late"], d["priority_fresh"], d["priority"] = True, d["priority"], 3
            self.seen[fz] = self.seen[ro] = day  # the windows start from an alert that really went out
            if board_id:
                self.meta["productive"][board_id] = day   # only a board that really alerted joins the every-run set
            self.hits.append({"job": job, "decision": d, "source": source, "found": int(now)})

    def _ashby_posted(self, job):
        """The light Ashby listing has no dates; look the posting up once it matters.
        At most ASHBY_LOOKUPS boards per run, and none once the budget is spent."""
        board = job["board"]
        if board not in self._ashby_dates:
            if len(self._ashby_dates) >= ASHBY_LOOKUPS or time.time() > self.deadline + 30:
                return CAPPED
            try:
                self._ashby_dates[board] = {j["key"]: j for j in S.ashby_full(board, self.names)[0]}
            except Exception:  # noqa: BLE001
                self._ashby_dates[board] = {}
        hit = self._ashby_dates[board].get(job["key"])
        if not hit:
            return None
        job["country"] = job.get("country") or hit.get("country", "")
        return hit.get("posted")

    def _run(self, kind: str, boards, label: str, source: str | None = None):
        if not boards:
            return
        t = time.time()

        def on_result(b, got, status):
            if status == 404:
                self._dead_now.add(f"{kind}:{b}")
            elif status == 200:
                self._alive_now.add(f"{kind}:{b}")

        jobs, stats = S.fetch_many(kind, boards, self.names, deadline=self.deadline, on_result=on_result)
        self.consider(jobs, source or label)
        if stats["skipped"] or stats["blocked"] > len(boards) * 0.2:
            self._touched.discard(source or label)  # incomplete pass: stay in baseline mode
        stats.update(boards=len(boards), jobs=len(jobs), seconds=round(time.time() - t, 1))
        self.stats[label] = stats
        print(f"[{label}] {stats}", flush=True)

    @staticmethod
    def _tick(n: int, period: int) -> int:
        """Which slice to do this run: the clock, so slices advance one per period whatever
        GitHub does with run numbers, and a delayed run lands on the slice that is due."""
        return int(time.time() // period) % n

    # ------------------------------------------------------------- modes
    def fast(self):
        hot: dict[str, set] = {}
        prod = sorted(self.meta["productive"].items(), key=lambda kv: -kv[1])   # most recently productive first
        per_kind: dict[str, int] = {}
        recent = []
        for line, _ in prod:
            kind = line.partition(":")[0]
            if per_kind.get(kind, 0) < HOT_MAX_PER_KIND:
                per_kind[kind] = per_kind.get(kind, 0) + 1
                recent.append(line)
        for line in read_list("hot") + recent:
            kind, _, board = line.partition(":")
            hot.setdefault(kind, set()).add(board)
        for kind in ("greenhouse", "ashby", "lever", "smartrecruiters", "workday"):
            self._run(kind, sorted(hot.get(kind, ())), f"hot-{kind}")
        for kind, n in ROTATION.items():
            idx = self._tick(n, 600)
            boards = [b for b in read_list(kind) if in_slice(b, n, idx) and b not in hot.get(kind, ())]
            self._run(kind, boards, f"{kind}[{idx + 1}/{n}]", source=f"{kind}#{idx}")

    def feeds(self):
        window = max(4, self.n["first_run_days"])
        for name, fn in (
            ("simplify", lambda: S.simplify(max_age_days=window, deadline=self.deadline)),
            ("workable", lambda: S.workable_feed(self.m.quick, max_age_days=window,
                                                 max_seconds=max(45, self.deadline - time.time() - 15))),
        ):
            t = time.time()
            try:
                jobs, status = fn()
            except Exception as e:  # noqa: BLE001
                jobs, status = [], f"error:{type(e).__name__}"
            self.consider(jobs, name)
            if status != 200:
                self._touched.discard(name)
            self.stats[name] = {"jobs": len(jobs), "status": status, "seconds": round(time.time() - t, 1)}
            print(f"[{name}] {self.stats[name]}", flush=True)
        app_id, app_key = os.environ.get("ADZUNA_APP_ID", ""), os.environ.get("ADZUNA_APP_KEY", "")
        if app_id and app_key:
            queries = self.cfg.get("adzuna_queries") or [
                "strategy operations intern", "business operations intern", "product management intern",
                "strategy intern", "bizops", "chief of staff intern", "associate product manager"]
            jobs, status = S.adzuna(app_id, app_key, queries)
            self.consider(jobs, "adzuna")
            self.stats["adzuna"] = {"jobs": len(jobs), "status": status}
            print(f"[adzuna] {self.stats['adzuna']}", flush=True)

    def workday(self):
        idx = self._tick(WORKDAY_SLICES, 3600)
        hot = {l.partition(":")[2] for l in read_list("hot") if l.startswith("workday:")}
        boards = [b for b in read_list("workday") if in_slice(b, WORKDAY_SLICES, idx) and b not in hot]
        self._run("workday", boards, f"workday[{idx + 1}/{WORKDAY_SLICES}]", source=f"workday#{idx}")

    def daily(self):
        t = time.time()
        if not self.args.dry_run:   # due once a day, whatever happens below: a slow mirror must not make it due every run
            self.meta["last_daily"] = int(time.time())
            self._save()
        try:
            jobs, status = S.catchall(self.m.quick, max_age_days=3, deadline=self.deadline)
        except Exception as e:  # noqa: BLE001
            jobs, status = [], f"error:{type(e).__name__}"
        self.consider(jobs, "catchall")
        if status != 200 or not jobs:
            self._touched.discard("catchall")  # nothing recorded (or cut short): not baselined
        self.stats["catchall"] = {"jobs": len(jobs), "status": status, "seconds": round(time.time() - t, 1)}
        print(f"[catchall] {self.stats['catchall']}", flush=True)
        cutoff = today() - SEEN_KEEP_DAYS  # keys are refreshed while a posting stays up, so this only forgets gone ones
        self.seen = {k: v for k, v in self.seen.items() if v >= cutoff}
        self.meta["productive"] = {k: v for k, v in self.meta["productive"].items() if v >= today() - PRODUCTIVE_DAYS}

    def _prune_dead(self):
        """A board that answers 404 on three separate days within two weeks is dropped from
        its list. One good answer forgives earlier strikes, and a day on which a large share
        of a list answers 404 is treated as an outage, not as dead boards."""
        strikes, day = self.meta["dead"], today()
        for key in self._alive_now:
            strikes.pop(key, None)
        by_kind: dict[str, list] = {}
        for key in self._dead_now - self._alive_now:
            by_kind.setdefault(key.partition(":")[0], []).append(key)
        for kind, keys in by_kind.items():
            if len(keys) > max(20, len(read_list(kind)) * 0.03):
                print(f"[maintain] {len(keys)} {kind} boards answered 404 today: looks like an outage, no strikes", flush=True)
                continue
            for key in keys:
                n, last, first = (list(strikes.get(key) or [0, 0, day]) + [day])[:3]
                if last == day:
                    continue
                if day - first > 14:
                    n, first = 0, day
                strikes[key] = [n + 1, day, first]
        gone: dict[str, set] = {}
        for key, rec in list(strikes.items()):
            if rec[0] >= 3:
                kind, _, board = key.partition(":")
                gone.setdefault(kind, set()).add(board)
                del strikes[key]
                self.meta["productive"].pop(key, None)
                self.meta["boards"].pop(key, None)
        for kind, boards in gone.items():
            p = COMP / f"{kind}.txt"
            if p.exists():
                keep = [l for l in p.read_text().splitlines() if l.startswith("#") or l.strip() not in boards]
                p.write_text("\n".join(keep) + "\n")
            hot = COMP / "hot.txt"
            if hot.exists():
                keep = [l for l in hot.read_text().splitlines()
                        if l.startswith("#") or l.strip() not in {f"{kind}:{b}" for b in boards}]
                hot.write_text("\n".join(keep) + "\n")
            print(f"[maintain] dropped {len(boards)} dead {kind} boards", flush=True)

    # ------------------------------------------------------------ output
    def finish(self):
        hits = sorted(self.hits, key=lambda h: (h["decision"]["priority"], -h["decision"]["score"]))
        late = [h for h in hits if h["decision"].get("late")]
        normal = [h for h in hits if not h["decision"].get("late")]
        loud = [h for h in normal if h["decision"]["priority"] <= 2]
        quiet = [h for h in normal if h["decision"]["priority"] == 3]
        lim, size = self.n["individual_limit"], self.n["digest_size"]
        if self.first_run and not self.args.dry_run and self.notifier.configured:
            self.notifier.text(
                f"Job watcher is live. First pass found {len(hits)} matching postings from the last "
                f"{self.n['first_run_days']} days. From now on you only hear about new ones.", silent=False)
        failed: list[dict] = []
        for h in loud[:lim]:
            if not self.notifier.job(h):
                failed.append(h)
        rest = loud[lim:] + quiet
        for i in range(0, len(rest), size):
            if not self.notifier.digest(rest[i: i + size]):
                failed += rest[i: i + size]
        for i in range(0, len(late), size):
            if not self.notifier.digest(late[i: i + size], heading="Older postings, newly seen"):
                failed += late[i: i + size]
        if not self.args.dry_run and not self.notifier.configured and hits:
            print("[notify] no channel configured: matches are only in data/latest.md", flush=True)
        if failed:
            # An alert that could not be delivered is forgotten, so the next run sends it again.
            for h in failed:
                for k in (h["job"]["key"], fuzzy_key(h["job"]), role_key(h["job"])):
                    self.seen.pop(k, None)
            hits = [h for h in hits if h not in failed]
            normal = [h for h in normal if h not in failed]
            quiet = [h for h in quiet if h not in failed]
            late = [h for h in late if h not in failed]
            print(f"[notify] {len(failed)} alert(s) not delivered; they will be retried next run. "
                  f"{self.notifier.errors[:2]}", flush=True)

        if not self.args.dry_run:
            # Save first: alerts are out, so the record of them must survive anything below.
            self.meta["baselined"] = sorted(set(self.meta["baselined"]) | self._touched)
            self.meta["boards"].update({k: today() for k in self._alive_now if k.split(":")[0] in BOARD_KINDS})
            self.meta["first_run_done"] = True
            now = int(time.time())
            if "feeds" in self._ran and "workday" in self._ran:
                self.meta["last_feeds"] = now
            if "daily" in self._ran:
                self.meta["last_daily"] = now
            if hits or "daily" in self._ran:
                self.meta["last_hit_run"] = {"at": now, "modes": self._ran, "hits": len(hits)}
            self._save()
            if hits:
                self._log_hits(hits)
            self._dispatch(hits)   # with hits: the matches; without, once an hour: a sweep (GitHub's own schedules are unreliable)
            self._prune_dead()
            self._save()
        print(f"[done] hits={len(hits)} (P1={sum(h['decision']['priority'] == 1 for h in normal)}, "
              f"P2={sum(h['decision']['priority'] == 2 for h in normal)}, P3={len(quiet)}, older={len(late)}) "
              f"notified={'dry-run' if self.args.dry_run else self.notifier.sent} seen={len(self.seen)}", flush=True)
        return hits

    def _save(self):
        save_json(STATE / "seen.json", {"v": 1, "seen": self.seen})
        save_json(STATE / "meta.json", self.meta)

    def _log_hits(self, hits):
        DATA.mkdir(exist_ok=True)
        log = DATA / "hits.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        for h in hits:
            j = dict(h["job"])
            j["extra"] = {k: v for k, v in (j.get("extra") or {}).items() if k != "description"}
            lines.append(json.dumps({"job": j, "decision": h["decision"], "found": h["found"]}, separators=(",", ":")))
        lines = lines[-HITS_KEEP:]
        tmp = log.with_suffix(".tmp")   # whole or not at all: the Telegram bot reads this file while a run writes it
        tmp.write_text("\n".join(lines) + "\n")
        tmp.replace(log)
        rows = ["# Latest matches", "", "| Found (UTC) | P | Company | Role | Location |", "|---|---|---|---|---|"]
        for raw in reversed(lines[-200:]):
            h = json.loads(raw)
            j, d = h["job"], h["decision"]
            esc = lambda s: (s or "").replace("|", "/")  # noqa: E731
            rows.append(f"| {time.strftime('%b %d %H:%M', time.gmtime(h['found']))} | P{d['priority']} | "
                        f"{esc(j['company'])} | [{esc(j['title'])}]({j['url']}) | {esc(j.get('location'))[:50]} |")
        (DATA / "latest.md").write_text("\n".join(rows) + "\n")

    def _dispatch(self, hits):
        """Wake the private resume repo with the best matches (one dispatch per run).

        The payload is a convenience: the resume repo also reads data/hits.jsonl
        from this repo on every run, so a match is never lost when a run there
        is skipped or cancelled. A failing dispatch is reported once a day.
        """
        repo, token = os.environ.get("RESUME_REPO", "").strip(), os.environ.get("DISPATCH_TOKEN", "").strip()
        if not (repo and token):
            return
        floor = int(os.environ.get("TAILOR_MIN_PRIORITY", "2"))
        picks = [h for h in hits if wants_resume(h["decision"], h["job"], h["found"], floor)][:DISPATCH_MAX]
        sweep = not picks and "feeds" in self._ran   # once an hour, wake it with nothing new: it sweeps its own queue
        if not picks and not sweep:
            return
        jobs = [{**{k: h["job"].get(k) for k in ("key", "ats", "board", "company", "title", "location",
                                                 "country", "url", "posted")},
                 **{k: h["decision"].get(k) for k in ("family", "level", "priority", "priority_fresh", "late",
                                                      "tier", "geo", "score")}}
                for h in picks]
        payload = {"jobs": jobs, "watcher": os.environ.get("GITHUB_REPOSITORY", ""),
                   "run": os.environ.get("GITHUB_RUN_ID", ""), "sweep": sweep}
        status = "error"
        try:
            r = requests.post(
                f"https://api.github.com/repos/{repo}/dispatches",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                json={"event_type": "job-hit", "client_payload": payload}, timeout=20)
            status = r.status_code
            print(f"[dispatch] {len(jobs)} job(s) -> {repo}: HTTP {status}", flush=True)
        except requests.RequestException as e:
            print(f"[dispatch] failed: {type(e).__name__}", flush=True)
        ds = self.meta["dispatch"]
        if status == 204:
            ds.update(ok_at=int(time.time()), status=204)
            ds.pop("failed_at", None)
            return
        ds.update(failed_at=int(time.time()), status=status)
        if time.time() - ds.get("warned_at", 0) > 86400:
            ds["warned_at"] = int(time.time())
            self.notifier.text(f"The resume repo could not be reached (dispatch HTTP {status}). Check RESUME_REPO "
                               f"and DISPATCH_TOKEN in the watcher's secrets. Matches still go to data/hits.jsonl, "
                               f"and the resume repo's six-hourly sweep picks them up from there.", silent=False)

    def run_modes(self, modes: list[str], budget: int):
        """Run the modes in order, each inside its share of the time budget. A mode that
        finishes early leaves its remaining time to the next one."""
        total = sum(MODE_SHARE[m] for m in modes) or 1.0
        start, acc = time.time(), 0.0
        for mode in modes:
            acc += MODE_SHARE[mode] / total
            self.deadline = start + acc * budget
            if time.time() > self.deadline:
                print(f"[skip] {mode}: out of time budget", flush=True)
                continue
            getattr(self, mode)()
            self._ran.append(mode)


def due_modes(meta: dict) -> list[str]:
    now = time.time()
    modes = ["fast"]
    if now - meta.get("last_feeds", 0) >= FEEDS_EVERY:
        modes += ["feeds", "workday"]
    if now - meta.get("last_daily", 0) >= DAILY_EVERY:
        modes += ["daily"]
    return modes


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("modes", nargs="+", choices=["auto", "fast", "feeds", "workday", "daily", "all"])
    ap.add_argument("--dry-run", action="store_true", help="print alerts; send nothing, save nothing")
    ap.add_argument("--budget", type=int, default=480, help="seconds this run may spend fetching")
    args = ap.parse_args(argv)
    w = Watcher(args)
    if "all" in args.modes:
        modes = ["fast", "feeds", "workday", "daily"]
    elif "auto" in args.modes:
        modes = due_modes(w.meta)
    else:
        modes = [m for m in ("fast", "feeds", "workday", "daily") if m in args.modes]
    print(f"[modes] {' '.join(modes)} (budget {args.budget}s)", flush=True)
    if w.first_run:
        print(f"[first run] only postings from the last {w.n['first_run_days']} days alert", flush=True)
    w.run_modes(modes, args.budget)
    w.finish()
    return 0


if __name__ == "__main__":
    sys.exit(main())
