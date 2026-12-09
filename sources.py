"""Fetchers for every job source the watcher reads.

Each fetcher returns (jobs, status). A job is a dict:
    key       stable id for de-duplication ("gh:8172510", "lv:<uuid>", ...)
    ats       source system
    board     company token on that system
    company   display name
    title     posting title
    location  location text (several joined with " | ")
    country   ISO-2 hint when the source gives one, else ""
    remote    True / None
    url       link to the posting
    posted    epoch seconds when it went live (None if unknown)
    extra     source-specific hints (employment type, terms, department)

Only public, unauthenticated endpoints are used: the same ones the companies'
own career pages call. No logins, nothing behind auth.
"""
from __future__ import annotations

import gzip
import json
import random
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
TIMEOUT = (8, 25)
_local = threading.local()


def session() -> requests.Session:
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Accept": "application/json"})
        s.mount("https://", requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16))
        _local.s = s
    return s


# ------------------------------------------------------------------ helpers
def iso_to_epoch(value) -> float | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000.0 if value > 1e11 else 1.0)
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def pretty(slug: str) -> str:
    s = re.sub(r"\s+\d+$", "", re.sub(r"[-_]+", " ", slug).strip())
    if s.isalpha() and len(s) <= 4:
        return s.upper()  # rbc, bmo, ibm, sap
    return s.title() if s.islower() else s


_GH_ID = re.compile(r"(?:gh_jid=|token=|/jobs/)(\d{5,})")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def canon_key(url: str) -> str:
    """Stable key for a posting URL, so a job seen through two sources (a company
    board and an aggregator list) is only alerted once."""
    low = (url or "").strip().lower()
    if "greenhouse.io" in low or "gh_jid=" in low:
        m = _GH_ID.search(low)
        if m:
            return f"gh:{m.group(1)}"
    if "lever.co" in low:
        m = re.search(_UUID, low)
        if m:
            return f"lv:{m.group(0)}"
    if "ashbyhq.com" in low:
        m = re.search(_UUID, low)
        if m:
            return f"ab:{m.group(0)}"
    if "myworkdayjobs.com" in low or "myworkdaysite.com" in low:
        host = re.sub(r"^https?://", "", low).split("/")[0]
        path = low.split("?")[0].split("#")[0]
        path = re.sub(r"/apply(/.*)?$", "", path).rstrip("/")
        m = re.search(r"/recruiting/([^/]+)/", path)
        tenant = m.group(1) if ("myworkdaysite.com" in host and m) else host.split(".")[0]
        tail = path.split("/")[-1]
        m = re.search(r"_([a-z]{0,6}-?\d[\w-]*)$", tail)
        req = re.sub(r"-\d$", "", m.group(1) if m else tail)
        return f"wd:{tenant}:{req}"
    if "smartrecruiters.com" in low:
        m = re.search(r"/(\d{9,})", low)
        if m:
            return f"sr:{m.group(1)}"
    if "workable.com" in low:
        m = re.search(r"/j/([a-z0-9]{8,})", low)
        if m:
            return f"wk:{m.group(1)}"
    core = re.sub(r"^https?://(www\.)?", "", low).split("#")[0].rstrip("/")
    path, _, query = core.partition("?")
    path = path.rstrip("/")
    if query:
        # The id may live in the query string (UltiPro, Taleo, Avature, ADP, iCIMS...): keep the
        # id-like parameters, minus tracking ones, so one employer's postings do not collapse into one key.
        parts = [q for q in query.split("&") if q.partition("=")[2] and not _TRACKING.match(q.partition("=")[0])]
        idp = [q for q in parts if _IDPARAM.search(q.partition("=")[0])]
        keep = idp or ([] if re.search(r"\d{3,}|" + _UUID, path) else parts)
        if keep:
            return f"url:{path}?{'&'.join(sorted(keep))}"
    return f"url:{path}"


_IDPARAM = re.compile(r"(id|job|req|token|jid|rid|posting|position|vacancy|requisition|opportunity|code|number)$", re.I)
_TRACKING = re.compile(r"^(utm_\w+|source|src|ref|referrer|referer|gh_src|lever-source|lever-origin|fbclid|gclid|"
                       r"mc_cid|mc_eid|trk|trackingtag|sourcetype|campaign|medium|lang|locale|mode|page|p|s)$", re.I)


def _get(url, **kw):
    return session().get(url, timeout=TIMEOUT, **kw)


def _retrying(fn, tries=2, base=1.0):
    """Call fn(); on 429/5xx or a network error wait briefly and try again."""
    last = None
    for attempt in range(tries + 1):
        try:
            r = fn()
        except requests.RequestException as e:
            last = e
            if attempt < tries:
                time.sleep(base * (attempt + 1) + random.random())
            continue
        if r.status_code in (429, 500, 502, 503, 504) and attempt < tries:
            ra = r.headers.get("Retry-After")
            wait = float(ra) if ra and ra.isdigit() else base * (2 ** attempt)
            time.sleep(min(wait, 20) + random.random())
            last = r
            continue
        return r
    if isinstance(last, requests.Response):
        return last
    raise last if last else RuntimeError("request failed")


def _job(key, ats, board, company, title, location, url, posted, country="", remote=None, **extra):
    return {
        "key": key, "ats": ats, "board": board, "company": (company or "").strip(),
        "title": (title or "").strip(), "location": (location or "").strip(), "country": country or "",
        "remote": remote, "url": url or "", "posted": posted, "extra": extra,
    }


# --------------------------------------------------------------- Greenhouse
def greenhouse(board: str, names: dict | None = None):
    r = _retrying(lambda: _get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"))
    if r.status_code != 200:
        return [], r.status_code
    out = []
    for j in r.json().get("jobs", []):
        jid = j.get("id")
        if not jid:
            continue
        out.append(_job(
            f"gh:{jid}", "greenhouse", board,
            j.get("company_name") or (names or {}).get("gh:" + board) or pretty(board),
            j.get("title"), (j.get("location") or {}).get("name"),
            j.get("absolute_url") or f"https://job-boards.greenhouse.io/{board}/jobs/{jid}",
            iso_to_epoch(j.get("first_published")) or iso_to_epoch(j.get("updated_at")),
        ))
    return out, 200


# -------------------------------------------------------------------- Lever
def lever(board: str, names: dict | None = None):
    r = _retrying(lambda: _get(f"https://api.lever.co/v0/postings/{board}?mode=json"))
    if r.status_code != 200:
        return [], r.status_code
    data = r.json()
    if not isinstance(data, list):
        return [], 200
    out = []
    for j in data:
        cat = j.get("categories") or {}
        locs = cat.get("allLocations") or ([cat.get("location")] if cat.get("location") else [])
        out.append(_job(
            f"lv:{j.get('id')}", "lever", board, (names or {}).get("lv:" + board) or pretty(board),
            j.get("text"), " | ".join(x for x in locs if x), j.get("hostedUrl"),
            iso_to_epoch(j.get("createdAt")), country=(j.get("country") or "").upper(),
            remote=(j.get("workplaceType") == "remote") or None,
            commitment=cat.get("commitment") or "", dept=cat.get("team") or "",
        ))
    return out, 200


# -------------------------------------------------------------------- Ashby
_ASHBY_Q = (
    "query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) { jobBoard: "
    "jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) { "
    "jobPostings { id title locationName employmentType workplaceType "
    "secondaryLocations { locationName } } } }"
)


def ashby_light(board: str, names: dict | None = None):
    """Small listing (no descriptions, no dates). Used for the wide sweep."""
    payload = {"operationName": "ApiJobBoardWithTeams",
               "variables": {"organizationHostedJobsPageName": board}, "query": _ASHBY_Q}
    r = _retrying(lambda: session().post(
        "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams", json=payload, timeout=TIMEOUT))
    if r.status_code != 200:
        return [], r.status_code
    try:
        body = r.json()
    except ValueError:
        return [], "badjson"
    if not isinstance(body, dict) or "data" not in body or body.get("errors"):
        return [], "gqlerror"  # Ashby changed or refused the query: not a dead board
    board_obj = (body.get("data") or {}).get("jobBoard")
    if board_obj is None:  # the organisation no longer has a board
        return [], 404
    out = []
    for j in board_obj.get("jobPostings") or []:
        locs = [j.get("locationName") or ""] + [
            (s or {}).get("locationName") or "" for s in (j.get("secondaryLocations") or [])]
        out.append(_job(
            f"ab:{j.get('id')}", "ashby", board, (names or {}).get("ab:" + board) or pretty(board),
            j.get("title"), " | ".join(x for x in locs if x),
            f"https://jobs.ashbyhq.com/{board}/{j.get('id')}", None,
            remote=(j.get("workplaceType") == "Remote") or None, commitment=j.get("employmentType") or "",
        ))
    return out, 200


def ashby_full(board: str, names: dict | None = None):
    """Official posting API. Larger, but carries the publish time and description."""
    r = _retrying(lambda: _get(f"https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true"))
    if r.status_code != 200:
        return [], r.status_code
    out = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [(s or {}).get("location") or "" for s in (j.get("secondaryLocations") or [])]
        country = (((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or "")
        out.append(_job(
            f"ab:{j.get('id')}", "ashby", board, (names or {}).get("ab:" + board) or pretty(board),
            j.get("title"), " | ".join(x for x in locs if x),
            j.get("jobUrl") or f"https://jobs.ashbyhq.com/{board}/{j.get('id')}",
            iso_to_epoch(j.get("publishedAt")), country=country, remote=bool(j.get("isRemote")) or None,
            commitment=j.get("employmentType") or "", dept=j.get("department") or "",
            description=j.get("descriptionPlain") or "",
        ))
    return out, 200


# ---------------------------------------------------------- SmartRecruiters
def smartrecruiters(board: str, names: dict | None = None, max_pages: int = 4, since_days: float = 3):
    """Postings created or changed in the last since_days (updatedAfter), any title.
    If the API ignores the filter (a huge total), fall back to q=intern as before,
    so a 25,000-job retailer never costs more than a few pages."""
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - since_days * 86400))
    out, offset, params = [], 0, {"limit": 100, "updatedAfter": since}
    for _ in range(max_pages):
        r = _retrying(lambda: _get(f"https://api.smartrecruiters.com/v1/companies/{board}/postings",
                                   params={**params, "offset": offset}))
        if r.status_code == 400 and "updatedAfter" in params:
            params = {"limit": 100, "q": "intern"}
            continue
        if r.status_code != 200:
            return out, r.status_code
        d = r.json()
        if offset == 0 and "updatedAfter" in params and (d.get("totalFound") or 0) > 1500:
            params = {"limit": 100, "q": "intern"}  # the filter was ignored
            continue
        for j in d.get("content") or []:
            loc = j.get("location") or {}
            out.append(_job(
                f"sr:{j.get('id')}", "smartrecruiters", board,
                (j.get("company") or {}).get("name") or (names or {}).get("sr:" + board) or pretty(board),
                j.get("name"),
                loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x),
                f"https://jobs.smartrecruiters.com/{board}/{j.get('id')}", iso_to_epoch(j.get("releasedDate")),
                country=(loc.get("country") or "").upper(), remote=bool(loc.get("remote")) or None,
                commitment=(j.get("typeOfEmployment") or {}).get("label") or "",
                level=(j.get("experienceLevel") or {}).get("label") or "",
            ))
        offset += 100
        if offset >= (d.get("totalFound") or 0):
            break
    return out, 200


# ------------------------------------------------------------------ Workday
def _workday_age_days(text: str) -> float | None:
    t = (text or "").lower()
    if "today" in t:
        return 0.0
    if "yesterday" in t:
        return 1.0
    m = re.search(r"(\d+)\+?\s+day", t)
    return float(m.group(1)) if m else None


def workday(slug: str, names: dict | None = None, max_age_days: float = 3, max_pages: int = 6):
    """slug is 'tenant|wdN|site'. Postings come newest first, so paging stops as
    soon as a page is older than max_age_days."""
    try:
        tenant, wd, site = slug.split("|")
    except ValueError:
        return [], None
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "Origin": base, "Referer": f"{base}/{site}"}
    out, offset, now = [], 0, time.time()
    for _ in range(max_pages):
        body = {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""}
        r = _retrying(lambda: session().post(f"{base}/wday/cxs/{tenant}/{site}/jobs", json=body,
                                             headers=headers, timeout=TIMEOUT), tries=1)
        if r.status_code != 200:
            if r.headers.get("Cf-Mitigated", "").lower() == "challenge":
                return out, "challenge"
            return out, r.status_code
        try:
            posts = r.json().get("jobPostings") or []
        except ValueError:
            return out, 200
        if not posts:
            break
        oldest = 0.0
        for j in posts:
            age = _workday_age_days(j.get("postedOn") or "")
            if age is not None:
                oldest = max(oldest, age)
            path = j.get("externalPath") or ""
            req = re.sub(r"-\d$", "", str((j.get("bulletFields") or [""])[0] or path.rsplit("_", 1)[-1]).lower())
            out.append(_job(
                f"wd:{tenant.lower()}:{req}", "workday", slug,
                (names or {}).get("wd:" + tenant) or pretty(tenant), j.get("title"), j.get("locationsText"),
                f"{base}/{site}{path}", (now - age * 86400) if age is not None else None,
                posted_text=j.get("postedOn") or "",
            ))
        if oldest > max_age_days:
            break
        offset += 20
        time.sleep(0.25 + random.random() * 0.4)
    return out, 200


# ----------------------- Workable: one public feed with every customer's jobs
WORKABLE_FEED = "https://www.workable.com/boards/workable.xml"


def workable_feed(keep, max_age_days: float = 4, max_seconds: float = 420):
    """Stream the feed and return only postings keep(title, country) accepts, so
    the whole feed never sits in memory."""
    out, now, started = [], time.time(), time.time()
    with session().get(WORKABLE_FEED, stream=True, timeout=(10, 60)) as r:
        if r.status_code != 200:
            return out, r.status_code
        r.raw.decode_content = True
        cur: dict = {}
        for _, el in ET.iterparse(r.raw, events=("end",)):
            tag = el.tag
            if tag == "job":
                title, country = cur.get("title", ""), cur.get("country", "").upper()
                if title and keep(title, country):
                    posted = None
                    try:
                        posted = parsedate_to_datetime(cur.get("date", "")).timestamp()
                    except Exception:
                        pass
                    if posted is None or now - posted <= max_age_days * 86400:
                        url = cur.get("url", "")
                        out.append(_job(
                            canon_key(url) if url else f"wk:{cur.get('referencenumber', '')}", "workable", "",
                            cur.get("company", ""), title,
                            ", ".join(x for x in (cur.get("city"), cur.get("state"), country) if x),
                            url, posted, country=country, remote=cur.get("remote", "").lower() == "true" or None,
                        ))
                cur = {}
                el.clear()
                if time.time() - started > max_seconds:
                    return out, "timeout"
            elif tag in ("title", "date", "referencenumber", "url", "company", "city", "state", "country", "remote"):
                cur[tag] = (el.text or "").strip()
            elif tag == "description":
                el.clear()
    return out, 200


# ------------------- Aggregator lists (they track custom career sites as well)
SIMPLIFY_URLS = [
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json",
]


def simplify(urls=None, max_age_days: float = 4, deadline: float | None = None):
    out, now, status = [], time.time(), None
    for url in urls or SIMPLIFY_URLS:
        if deadline and time.time() > deadline:
            return out, "timeout"
        try:
            r = _retrying(lambda: session().get(url, timeout=(10, 90)))
        except Exception:
            continue
        if r.status_code != 200:
            status = status or r.status_code
            continue
        status = 200
        for j in r.json():
            if not j.get("active", True) or not j.get("is_visible", True):
                continue
            posted = j.get("date_posted")
            if posted and now - float(posted) > max_age_days * 86400:
                continue
            link = j.get("url") or ""
            out.append(_job(
                canon_key(link), "simplify", "", j.get("company_name"), j.get("title"),
                " | ".join(j.get("locations") or []), link, float(posted) if posted else None,
                terms=", ".join(j.get("terms") or []), category=j.get("category") or "", from_list=True,
            ))
    return out, status


CATCHALL_BASE = "https://riley-dorrington.github.io/job-board-data/data/chunks"


def catchall(keep, max_age_days: float = 3, skip_ats=("Greenhouse", "Lever", "Ashby"), deadline: float | None = None):
    """Daily backstop: an open dataset (MIT, Riley Dorrington's job-board-aggregator)
    republishing about 1.3M postings a day, including iCIMS, BambooHR, Paylocity
    and Workday boards this watcher does not poll itself. It is someone else's
    data, so every failure here is swallowed and the watcher carries on."""
    out, now = [], time.time()
    try:
        m = _retrying(lambda: session().get(f"{CATCHALL_BASE}/jobs_manifest.json", timeout=(10, 60))).json()
    except Exception:
        return out, None
    for name in m.get("chunks", []):
        if deadline and time.time() > deadline:
            return out, "timeout"   # the run's budget is spent: what was read still counts, the source is not baselined
        try:
            raw = _retrying(lambda: session().get(f"{CATCHALL_BASE}/{name}", timeout=(10, 60))).content
            try:
                rows = json.loads(gzip.decompress(raw))
            except OSError:
                rows = json.loads(raw)
        except Exception:
            continue
        for j in rows:
            if j.get("ats") in skip_ats or j.get("is_recruiter"):
                continue
            title = j.get("title") or ""
            if not keep(title, ""):
                continue
            first = iso_to_epoch(j.get("first_seen")) or iso_to_epoch(j.get("updated_at"))
            if first and now - first > max_age_days * 86400:
                continue
            link = j.get("url") or ""
            out.append(_job(canon_key(link), (j.get("ats") or "catchall").lower(), "", pretty(j.get("company") or ""),
                            title, j.get("location"), link, first, remote=j.get("remote") or None, from_list=True))
    return out, 200


def adzuna(app_id: str, app_key: str, queries, countries=("us", "ca"), max_days_old: int = 2):
    """Optional: a job search engine with a free API key. Reaches employers on
    systems nothing else here covers. Needs ADZUNA_APP_ID and ADZUNA_APP_KEY."""
    out = []
    for country in countries:
        for q in queries:
            try:
                r = _retrying(lambda: session().get(
                    f"https://api.adzuna.com/v1/api/jobs/{country}/search/1",
                    params={"app_id": app_id, "app_key": app_key, "results_per_page": 50, "what_phrase": q,
                            "max_days_old": max_days_old, "sort_by": "date", "content-type": "application/json"},
                    timeout=TIMEOUT))
            except Exception:
                continue
            if r.status_code != 200:
                continue
            for j in r.json().get("results", []):
                out.append(_job(
                    f"az:{j.get('id')}", "adzuna", "", (j.get("company") or {}).get("display_name"),
                    re.sub(r"</?strong>", "", j.get("title") or ""), (j.get("location") or {}).get("display_name"),
                    j.get("redirect_url"), iso_to_epoch(j.get("created")), country=country.upper(), from_list=True,
                ))
            time.sleep(0.4)
    return out, 200


# ----------------------------------------------------- job description text
# ---------------------------------------------------------- parallel runner
class RateLimiter:
    """Spaces requests evenly across all worker threads (requests per second)."""

    def __init__(self, per_second: float):
        self.gap, self.lock, self.next_at = 1.0 / per_second, threading.Lock(), 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next_at)
            self.next_at = at + self.gap
        if at > now:
            time.sleep(at - now)

    def pause(self, seconds: float):
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic() + seconds)


FETCHERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby_light, "ashby_full": ashby_full,
            "smartrecruiters": smartrecruiters, "workday": workday}
# Worker threads per system, and a requests-per-second ceiling where the system
# throttles. Measured from one address: Greenhouse allows a burst of roughly
# 9,500 requests and then answers 429 until it refills (about 25 to 30 a second);
# Ashby answers 429 when hit much faster than 5 requests a second.
WORKERS = {"greenhouse": 16, "lever": 16, "ashby": 6, "ashby_full": 3, "smartrecruiters": 6, "workday": 16}
RATE = {"greenhouse": 30.0, "ashby": 5.0, "ashby_full": 2.0, "smartrecruiters": 8.0}


def fetch_many(kind: str, boards, names=None, deadline: float | None = None, on_result=None):
    """Fetch many boards of one kind in parallel. Returns (jobs, stats)."""
    fn = FETCHERS[kind]
    jobs, stats = [], {"ok": 0, "empty": 0, "dead": 0, "blocked": 0, "error": 0, "skipped": 0}
    boards = list(boards)
    if not boards:
        return jobs, stats
    stop = threading.Event()
    limiter = RateLimiter(RATE[kind]) if kind in RATE else None

    def one(b):
        if stop.is_set() or (deadline and time.time() > deadline):
            return b, None, "skipped"
        if limiter:
            limiter.wait()
        try:
            got, status = fn(b, names)
            if status in (403, 429) and limiter:
                limiter.pause(15)  # everyone backs off, then one more try
                limiter.wait()
                got, status = fn(b, names)
            return b, got, status
        except Exception as e:  # noqa: BLE001
            return b, [], f"error:{type(e).__name__}"

    blocked_streak = error_streak = 0
    one_host = kind != "workday"  # every Workday tenant is its own host with its own bot protection
    with ThreadPoolExecutor(max_workers=WORKERS.get(kind, 8)) as ex:
        for f in as_completed([ex.submit(one, b) for b in boards]):
            b, got, status = f.result()
            if status == "skipped":
                stats["skipped"] += 1
                continue
            if status == 200:
                stats["ok" if got else "empty"] += 1
                blocked_streak = error_streak = 0
            elif status == 404:
                stats["dead"] += 1
                blocked_streak = error_streak = 0
            elif status in (403, 429, "challenge"):
                stats["blocked"] += 1
                blocked_streak += 1
                if one_host and blocked_streak >= 25:  # the host is refusing us; stop hammering it
                    stop.set()
            else:
                stats["error"] += 1
                error_streak += 1
                if error_streak >= 40:  # the system (or the network) is down; save the budget for the rest
                    stop.set()
            if got:
                jobs.extend(got)
            if on_result:
                on_result(b, got, status)
    return jobs, stats
