#!/usr/bin/env python3
"""Maintain the company board lists in companies/.

    python tools/lists.py build --riley DIR --storesignal DIR --gilmetdinov DIR
        Merge three public datasets into companies/*.txt:
          Riley-Dorrington/job-board-aggregator (MIT)
          storesignalhq/ats-job-boards          (CC BY 4.0: "StoreSignal ATS job boards directory")
          gilmetdinov/ats-job-boards            (MIT)
    python tools/lists.py verify greenhouse lever ashby smartrecruiters
        Hit every board once and drop the ones that no longer exist.
    python tools/lists.py hot
        Rebuild companies/hot.txt (tier-listed boards, checked every run).
    python tools/lists.py add greenhouse stripe
        Add one board by hand.
"""
import csv
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMP = ROOT / "companies"
sys.path.insert(0, str(ROOT))

# Boards confirmed by hand (targets and boards found by earlier runs).
MINE = {
    "greenhouse": "datadog cloudflare doordashusa instacart stripe coinbase lyft optiverus janestreet spacex drweng "
                  "gardacp roblox axq point72 schonfeld virtu appian figureai robinhood airbnb brex databricks scaleai "
                  "anthropic pinterest andurilindustries affirm chime discord reddit duolingo flexport faire samsara "
                  "verkada gusto carta vanta waymo addepar epicgames figma sofi block walleyecapital-external-students",
    "lever": "palantir wintermute-trading altaml plaid kraken zoox spotify shieldai",
    "ashby": "kalshi Etched polymarket ramp openai notion linear cursor perplexity harvey sierra decagon elevenlabs "
             "replit vercel deel mercury clay n1 whatnot lovable physicalintelligence",
}


def read(kind):
    p = COMP / f"{kind}.txt"
    return [x.strip() for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def write(kind, items, guard: bool = True):
    seen = {}
    for x in sorted(items, key=str.lower):
        if x and not re.search(r"\s", x):
            seen.setdefault(x.lower(), x)
    old = [x for x in read(kind) if not x.startswith("#")]
    if guard and old and len(seen) < 0.8 * len(old):   # a dataset that went missing must never shrink a list
        print(f"::error::{kind}: the new list has {len(seen)} boards, the current one {len(old)}; not written")
        sys.exit(1)
    (COMP / f"{kind}.txt").write_text("\n".join(seen.values()) + "\n")
    return len(seen)


def build(args):
    opt = dict(zip(args[::2], args[1::2]))
    # start from the lists as they are: datasets only add boards; verify and the watcher's 3-strike prune remove them
    sets = {k: set(x for x in read(k) if not x.startswith("#")) | set(MINE.get(k, "").split())
            for k in ("greenhouse", "lever", "ashby", "smartrecruiters", "workday")}
    names = {}
    pre = {"greenhouse": "gh", "lever": "lv", "ashby": "ab", "smartrecruiters": "sr"}
    if "--riley" in opt:
        d = Path(opt["--riley"]) / "data"
        for kind in ("greenhouse", "lever", "ashby", "workday"):
            sets[kind] |= set(json.loads((d / f"{kind}_companies.json").read_text()))
    if "--storesignal" in opt:
        with open(Path(opt["--storesignal"]) / "boards.csv", newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if row["ats"] in pre:
                    sets[row["ats"]].add(row["slug"])
                    names[f"{pre[row['ats']]}:{row['slug']}"] = row["company_name"]
    if "--gilmetdinov" in opt:
        for kind in pre:
            p = Path(opt["--gilmetdinov"]) / "data" / f"{kind}.csv"
            if p.exists():
                with open(p, newline="", encoding="utf-8") as fh:
                    sets[kind] |= {row["token"] for row in csv.DictReader(fh)}
    COMP.mkdir(exist_ok=True)
    for kind, items in sets.items():
        print(kind, write(kind, {str(x).strip() for x in items}))
    (COMP / "names.json").write_text(json.dumps(names, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
    print("names", len(names))


def verify(kinds):
    import sources as S
    names = json.loads((COMP / "names.json").read_text()) if (COMP / "names.json").exists() else {}
    for kind in kinds:
        boards, dead, t = read(kind), set(), time.time()
        jobs, stats = S.fetch_many(kind, boards, names,
                                   on_result=lambda b, got, st: dead.add(b) if st == 404 else None)
        if stats["blocked"] > 50 or stats["skipped"]:
            print(kind, "pass incomplete, list left alone:", stats)
            continue
        n = write(kind, [b for b in boards if b not in dead])
        print(f"{kind}: {len(boards)} -> {n} live boards, {len(jobs)} postings, {stats}, {time.time() - t:.0f}s", flush=True)


def hot(_):
    from matcher import Matcher
    m = Matcher()
    names = json.loads((COMP / "names.json").read_text()) if (COMP / "names.json").exists() else {}
    names.update({f"wd:{k}": v for k, v in m.workday_names.items()})
    pre = {"greenhouse": "gh", "lever": "lv", "ashby": "ab", "smartrecruiters": "sr"}
    out = []
    for kind in ("greenhouse", "ashby", "lever", "smartrecruiters"):
        out += [f"{kind}:{b}" for b in read(kind) if m.tier(names.get(f"{pre[kind]}:{b}", "") or b, b)]
    out += [f"workday:{s}" for s in read("workday")
            if m.tier(names.get("wd:" + s.split("|")[0].lower(), "") or s.split("|")[0], s.split("|")[0])]
    (COMP / "hot.txt").write_text("\n".join(out) + "\n")
    print("hot boards:", len(out))


def add(args):
    kind, board = args
    print(kind, write(kind, read(kind) + [board]))


if __name__ == "__main__":
    cmd, rest = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("", [])
    {"build": build, "verify": verify, "hot": hot, "add": add}.get(cmd, lambda _: print(__doc__))(rest)
