#!/usr/bin/env python3
"""Tests for the watcher's matching, de-duplication, baselining, dispatch picking
and dead-board pruning. No network: sources are fed by hand.

    python3 tests/test_watch.py          # or: pytest tests/test_watch.py
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sources as S  # noqa: E402
import watch as W  # noqa: E402
from matcher import Matcher  # noqa: E402

NOW = time.time()


def job(key, title, loc="Toronto, ON", company="Acme", ats="greenhouse", board="acme", posted=NOW - 3600, **kw):
    return S._job(key, ats, board, company, title, loc, f"https://example.invalid/{key}", posted, **kw)


def test_classify_titles():
    m = Matcher()
    cases = [
        ("Summer 2027 Business Analyst Intern", "New York, NY", "analytics"),
        ("Strategy & Operations Associate", "San Francisco, CA", "strategy_ops"),
        ("Product Manager Intern - Risk", "Toronto, ON", "product"),
        ("Strategy and Operations Intern (Summer 2027)", "Remote - US", "strategy_ops"),
        ("Chief of Staff Intern", "Chicago, IL", "strategy_ops"),
        ("Associate, Chief of Staff", "Chicago, IL", "strategy_ops"),
        ("Go-To-Market Strategy Intern", "Austin, TX", "strategy_ops"),
        ("Business Operations Analyst (New Grad)", "San Francisco, CA", "strategy_ops"),
        ("Venture Capital Analyst Intern", "New York, NY", "venture"),
        ("Strategy Intern", "Vienna, VA", "strategy_ops"),
        ("Risk Analyst Intern - Fall 2027", "Toronto, ON", "risk"),
        ("Product Manager Intern", "Dublin, CA", "product"),
        ("Product Marketing Manager Intern", "Vancouver, BC", "product_marketing"),
        ("Senior Director of Strategy", "New York, NY", None),
        ("Staff Product Manager", "New York, NY", None),
        ("Intern, Mechanical Engineering", "Palo Alto, CA", None),
        ("Summer 2026 Strategy Intern", "New York, NY", None),      # the term is over
        ("Strategy Intern", "London, UK", None),
        ("Strategy Intern", "Vienna, Austria", None),
        ("Software Engineer Intern", "Toronto, ON", None),
        ("MBA Intern, Corporate Strategy", "Seattle, WA", None),
        ("Operations Intern", "Bangalore, India", None),
        ("Investment Banking Summer Analyst 2027", "New York, NY", None),   # excluded on purpose
        ("Product Manager Intern", "Dublin, Ireland", None),
        ("Fall 2026 Strategy Co-op", "Toronto, ON", None),
    ]
    for title, loc, family in cases:
        d = m.classify(job("k", title, loc), NOW)
        assert (d or {}).get("family") == family, f"{title!r} in {loc!r}: {d}"


def test_canon_key():
    ck = S.canon_key
    assert ck("https://job-boards.greenhouse.io/figureai/jobs/4567890?gh_src=abc") == ck("https://boards.greenhouse.io/figureai/jobs/4567890")
    assert ck("https://jobs.lever.co/ramp/1b2c3d4e-1111-2222-3333-444455556666/apply?lever-source=x") == \
        ck("https://jobs.lever.co/ramp/1b2c3d4e-1111-2222-3333-444455556666")
    assert ck("https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Toronto/Strategy-Intern_R12345-1") == \
        ck("https://acme.wd5.myworkdayjobs.com/Careers/job/Toronto/Strategy-Intern_R12345")
    a = ck("https://careers.example.com/jobs?id=777&utm_source=linkedin&ref=x")
    b = ck("https://careers.example.com/jobs?id=777")
    c = ck("https://careers.example.com/jobs?id=778")
    assert a == b != c
    assert ck("https://careers.example.com/openings/strategy-intern-12345?utm_campaign=z") == \
        ck("https://careers.example.com/openings/strategy-intern-12345")


class _Env:
    """Run a Watcher against a temporary state, data and company directory."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="watch-test-"))
        self.saved = (W.STATE, W.DATA, W.COMP)
        W.STATE, W.DATA, W.COMP = self.tmp / "state", self.tmp / "data", self.tmp / "companies"
        W.COMP.mkdir()
        (W.COMP / "greenhouse.txt").write_text("# boards\nacme\nbeta\n" + "\n".join(f"b{i}" for i in range(40)) + "\n")
        (W.COMP / "hot.txt").write_text("greenhouse:acme\ngreenhouse:beta\n")

    def watcher(self, dry_run=False):
        return W.Watcher(argparse.Namespace(budget=60, dry_run=dry_run, modes=["fast"]))

    def close(self):
        W.STATE, W.DATA, W.COMP = self.saved


def test_baseline_dedupe_and_late():
    env = _Env()
    try:
        w = env.watcher()
        old = job("gh:1", "Strategy Intern", posted=NOW - 10 * 86400)
        fresh = job("gh:2", "Product Manager Intern", posted=NOW - 3600)
        w.consider([old, fresh], "fast:greenhouse")
        w._alive_now.add("greenhouse:acme")   # what _run records on an HTTP 200
        hits = w.finish()
        assert [h["job"]["key"] for h in hits] == ["gh:2"], "first pass: only postings from the last two days alert"
        assert "gh:1" in w.seen and "gh:2" in w.seen
        assert "fast:greenhouse" in w.meta["baselined"]

        w = env.watcher()
        repost = job("gh:3", "Product Manager Intern", posted=NOW - 60)                     # same role, same city, new id
        other_city = job("gh:4", "Product Manager Intern", "Vancouver, BC", posted=NOW - 60)  # same role elsewhere
        late = job("gh:5", "Strategy & Operations Intern", posted=NOW - 20 * 86400)     # strong but seen late
        ancient = job("gh:6", "Business Operations Intern", posted=NOW - 60 * 86400)
        new_board = job("gh:7", "Strategy Intern", board="beta", company="Beta", posted=NOW - 5 * 86400)
        w.consider([old, fresh, repost, other_city, late, ancient, new_board], "fast:greenhouse")
        w._alive_now.update({"greenhouse:acme", "greenhouse:beta"})
        hits = {h["job"]["key"]: h for h in w.finish()}
        assert set(hits) == {"gh:5"}, f"got {sorted(hits)}"
        assert hits["gh:5"]["decision"]["late"] and hits["gh:5"]["decision"]["priority"] == 3
        assert hits["gh:5"]["decision"]["priority_fresh"] <= 2
        assert "gh:7" in w.seen, "a board new to the slice is baselined quietly"
        assert w.meta["productive"]["greenhouse:acme"] == W.today()

        # the late hit goes to the resume repo only while the posting is still fresh enough
        d, j = hits["gh:5"]["decision"], hits["gh:5"]["job"]
        assert W.wants_resume(d, j, NOW, 2) is False
        j2 = dict(j, posted=NOW - 10 * 86400)
        assert W.wants_resume(d, j2, NOW, 2) is True
        assert W.wants_resume({"priority": 1}, j, NOW, 2) and not W.wants_resume({"priority": 3}, j, NOW, 2)

        log = (W.DATA / "hits.jsonl").read_text().splitlines()
        assert [json.loads(l)["job"]["key"] for l in log] == ["gh:2", "gh:5"]
        assert (W.DATA / "latest.md").exists()
    finally:
        env.close()


def test_dry_run_saves_nothing():
    env = _Env()
    try:
        w = env.watcher(dry_run=True)
        w.consider([job("gh:1", "Strategy Intern")], "fast:greenhouse")
        assert len(w.finish()) == 1
        assert not (W.STATE / "seen.json").exists() and not (W.DATA / "hits.jsonl").exists()
    finally:
        env.close()


def test_prune_dead_boards():
    env = _Env()
    try:
        day = W.today()
        for i in range(3):
            w = env.watcher()
            w._dead_now = {"greenhouse:beta"}
            w._alive_now = {"greenhouse:acme"}
            w.meta["dead"] = {k: [n, last - 1, first - 1] for k, (n, last, first) in w.meta["dead"].items()}  # a day passes
            w._prune_dead()
            w._save()
            boards = W.read_list("greenhouse")
            if i < 2:
                assert "beta" in boards and w.meta["dead"]["greenhouse:beta"][0] == i + 1
            else:
                assert "beta" not in boards and "acme" in boards, boards
                assert "greenhouse:beta" not in w.meta["dead"]
                assert W.read_list("hot") == ["greenhouse:acme"]
        assert (W.COMP / "greenhouse.txt").read_text().startswith("# boards\n"), "comments survive"

        w = env.watcher()
        w._dead_now = {"greenhouse:beta"}
        w._prune_dead()
        w._dead_now = {"greenhouse:beta"}
        w._prune_dead()
        assert w.meta["dead"]["greenhouse:beta"][0] == 1, "two 404s on the same day are one strike"
        w._alive_now = {"greenhouse:beta"}
        w._prune_dead()
        assert "greenhouse:beta" not in w.meta["dead"], "one good answer forgives earlier strikes"

        w = env.watcher()
        w._dead_now = {f"greenhouse:b{i}" for i in range(30)}
        w._prune_dead()
        assert not w.meta["dead"], "a day on which much of a list answers 404 is an outage, not dead boards"
    finally:
        env.close()


def test_due_modes():
    now = int(time.time())
    assert W.due_modes({}) == ["fast", "feeds", "workday", "daily"]
    assert W.due_modes({"last_feeds": now, "last_daily": now}) == ["fast"]
    assert W.due_modes({"last_feeds": now - 4000, "last_daily": now}) == ["fast", "feeds", "workday"]


def test_dispatch_sweep():
    """With a token, a run with hits dispatches them; an hourly run without hits dispatches an empty sweep."""
    import os
    env = _Env()
    sent = []
    class R:  # noqa: D401
        status_code = 204
    saved = (W.requests.post, dict(os.environ))
    try:
        W.requests.post = lambda url, **kw: sent.append(kw["json"]["client_payload"]) or R()
        os.environ.update(RESUME_REPO="x/resume-engine", DISPATCH_TOKEN="t")
        w = env.watcher()
        w._ran = ["fast"]
        w._dispatch([])
        assert sent == [], "a fast run with nothing new wakes nobody"
        w._ran = ["fast", "feeds"]
        w._dispatch([])
        assert len(sent) == 1 and sent[0]["jobs"] == [] and sent[0]["sweep"] is True
        w.consider([job("gh:9", "Strategy Intern")], "fast:greenhouse")
        w._dispatch(w.hits)
        assert sent[1]["jobs"][0]["key"] == "gh:9" and sent[1]["sweep"] is False
    finally:
        W.requests.post = saved[0]
        os.environ.clear(); os.environ.update(saved[1])
        env.close()


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"ok   {t.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0



def test_health_and_manufacturing_companies_are_never_alerted():
    m = Matcher()
    for company in ("Oscar Health", "Corcept Therapeutics", "Centene", "CareSource", "Elevance Health", "Baxter",
                    "Setpoint Medical Corporation", "Jacksonhealthcare", "Viking Forest Products", "Central United Cooperative"):
        assert m.classify(job("k", "Product Manager Intern", "New York, NY", company=company), NOW) is None, company
    for company in ("Anduril Industries", "Whoop", "Stripe", "Wealthsimple", "Anthropic", "Thinking Machines Lab", "Lucid Motors"):
        assert m.classify(job("k", "Product Manager Intern", "New York, NY", company=company), NOW), company


if __name__ == "__main__":
    sys.exit(main())

