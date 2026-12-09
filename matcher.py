"""Turn a raw posting into a decision: relevant or not, which family, how loud."""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

HERE = Path(__file__).parent

US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california",
    "CO": "colorado", "CT": "connecticut", "DE": "delaware", "FL": "florida", "GA": "georgia",
    "HI": "hawaii", "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas",
    "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland", "MA": "massachusetts",
    "MI": "michigan", "MN": "minnesota", "MS": "mississippi", "MO": "missouri", "MT": "montana",
    "NE": "nebraska", "NV": "nevada", "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico",
    "NY": "new york", "NC": "north carolina", "ND": "north dakota", "OH": "ohio", "OK": "oklahoma",
    "OR": "oregon", "PA": "pennsylvania", "RI": "rhode island", "SC": "south carolina",
    "SD": "south dakota", "TN": "tennessee", "TX": "texas", "UT": "utah", "VT": "vermont",
    "VA": "virginia", "WA": "washington", "WV": "west virginia", "WI": "wisconsin", "WY": "wyoming",
    "DC": "district of columbia",
}
CA_PROV = {"ON": "ontario", "BC": "british columbia", "QC": "quebec", "AB": "alberta", "MB": "manitoba",
           "SK": "saskatchewan", "NS": "nova scotia", "NB": "new brunswick", "NL": "newfoundland",
           "PE": "prince edward island"}
CA_ABBR = {"ON", "BC", "QC", "AB", "MB", "NS", "NB"}  # province codes safe to read from "City, XX"
US_CITIES = (
    "new york|nyc|manhattan|brooklyn|san francisco|sf bay|bay area|south san francisco|palo alto|"
    "mountain view|menlo park|sunnyvale|san jose|santa clara|cupertino|redwood city|san mateo|oakland|"
    "berkeley|foster city|los angeles|culver city|santa monica|el segundo|irvine|costa mesa|san diego|"
    "seattle|bellevue|redmond|kirkland|portland|austin|dallas|houston|plano|san antonio|denver|boulder|"
    "salt lake city|lehi|phoenix|scottsdale|tempe|chicago|minneapolis|detroit|ann arbor|columbus|"
    "cincinnati|cleveland|indianapolis|st\\.? louis|kansas city|nashville|atlanta|charlotte|raleigh|"
    "durham|miami|tampa|orlando|jacksonville|boston|philadelphia|pittsburgh|washington|"
    "arlington|mclean|reston|baltimore|newark|jersey city|hoboken|stamford|greenwich|bala cynwyd|"
    "las vegas|honolulu|milwaukee|madison|omaha|des moines|boise|richmond|hartford|providence|"
    "buffalo|albany|sacramento|fremont|hawthorne|spartanburg|huntsville|oklahoma city"
)
CA_CITIES = (
    "toronto|vancouver|montreal|montréal|ottawa|calgary|edmonton|waterloo|kitchener|mississauga|"
    "markham|winnipeg|halifax|quebec city|burnaby|guelph|brampton|oakville|etobicoke"
)
FOREIGN_STRONG = (
    "united kingdom|uk|england|scotland|wales|ireland|germany|france|netherlands|spain|portugal|italy|"
    "switzerland|sweden|norway|denmark|finland|poland|czech republic|czechia|romania|hungary|austria|"
    "belgium|greece|turkey|türkiye|israel|uae|united arab emirates|saudi arabia|qatar|egypt|nigeria|kenya|"
    "south africa|india|pakistan|bangladesh|singapore|malaysia|indonesia|thailand|vietnam|philippines|"
    "china|hong kong|taiwan|japan|korea|south korea|australia|new zealand|mexico|brazil|brasil|argentina|"
    "colombia|chile|peru|costa rica|emea|apac|latam|europe|asia|africa|middle east|luxembourg|estonia|"
    "lithuania|latvia|ukraine|serbia|bulgaria|croatia|slovakia|slovenia|cyprus|malta|morocco|kazakhstan|"
    "sri lanka|nepal|ghana|uganda|tunisia|jordan|lebanon|kuwait|bahrain|oman|ecuador|uruguay|panama|"
    "guatemala|dominican republic|iceland|armenia"
)
FOREIGN_CITY = (
    "london|manchester|edinburgh|dublin|berlin|munich|münchen|hamburg|frankfurt|cologne|köln|düsseldorf|"
    "dusseldorf|stuttgart|paris|amsterdam|rotterdam|utrecht|eindhoven|madrid|barcelona|valencia|lisbon|"
    "lisboa|porto|milan|rome|zurich|zürich|geneva|stockholm|gothenburg|oslo|copenhagen|helsinki|warsaw|"
    "krakow|kraków|wroclaw|prague|bucharest|cluj|budapest|vienna|brussels|athens|istanbul|tel aviv|"
    "dubai|abu dhabi|riyadh|doha|cairo|lagos|nairobi|johannesburg|cape town|bangalore|bengaluru|"
    "hyderabad|mumbai|pune|gurgaon|gurugram|noida|chennai|delhi|new delhi|kolkata|ahmedabad|karachi|"
    "lahore|dhaka|kuala lumpur|jakarta|bangkok|ho chi minh|hanoi|manila|shanghai|beijing|shenzhen|"
    "guangzhou|hangzhou|taipei|tokyo|osaka|seoul|sydney|melbourne|brisbane|perth|auckland|wellington|"
    "mexico city|cdmx|guadalajara|monterrey|são paulo|sao paulo|rio de janeiro|buenos aires|bogotá|"
    "bogota|medellín|medellin|santiago|lima|tallinn|vilnius|riga|kyiv|belgrade|sofia|zagreb|bratislava|"
    "casablanca|tbilisi|yerevan|almaty|colombo|kathmandu|accra|kampala|amman|beirut|quito|montevideo|reykjavik|"
    "cork|galway|limerick|belfast|glasgow|leeds|bristol|oxford|nottingham|sheffield|liverpool|newcastle|cardiff|"
    "aberdeen|lyon|marseille|toulouse|lille|hanover|leipzig|dresden|nuremberg|bonn|antwerp|ghent|basel|lausanne|"
    "bern|malmo|malmö|aarhus|espoo|gdansk|gdańsk|poznan|poznań|lodz|łódź|katowice|brno|timisoara|iasi|thessaloniki|"
    "ankara|izmir|haifa|jerusalem|sharjah|jeddah|abuja|mombasa|durban|pretoria|chandigarh|jaipur|kochi|coimbatore|"
    "indore|thane|navi mumbai|trivandrum|thiruvananthapuram|vadodara|lucknow|islamabad|rawalpindi|chittagong|penang|"
    "johor|surabaya|bandung|chiang mai|da nang|cebu|quezon city|makati|taguig|pasig|chengdu|nanjing|wuhan|suzhou|"
    "tianjin|dalian|kaohsiung|hsinchu|yokohama|nagoya|kyoto|fukuoka|busan|incheon|adelaide|canberra|christchurch|"
    "puebla|tijuana|queretaro|querétaro|curitiba|belo horizonte|brasilia|brasília|porto alegre|campinas|rosario|cali|"
    "barranquilla|guayaquil|san salvador|santo domingo|krakau|wien|praha|warszawa|bucuresti|münster|mannheim|"
    "karlsruhe|essen|dortmund|bremen|graz|linz|turin|torino|bologna|florence|naples|seville|bilbao|malaga|málaga"
)
# Location text that names no place at all.
RE_GENERIC_LOC = re.compile(
    r"^\s*$|\b(remote|hybrid|in[- ]office|on[- ]?site|flexible|multiple|various|anywhere|nationwide|global|world(wide)?|"
    r"headquarters?|hq|locations?|tbd|distributed|virtual|silicon valley|east coast|west coast)\b", re.I)
# US towns that share a name with a foreign city, and the states they are in.
HOMONYMS = {
    "vienna": {"VA", "WV"}, "athens": {"GA", "OH", "TX", "AL", "TN"}, "dublin": {"OH", "CA", "GA", "TX", "VA"},
    "melbourne": {"FL", "KY"}, "rome": {"GA", "NY"}, "paris": {"TX", "TN", "KY", "IL"}, "lima": {"OH", "NY"},
    "manchester": {"NH", "CT", "TN"}, "london": {"KY", "OH"}, "berlin": {"CT", "NJ", "NH", "WI", "MD"},
    "geneva": {"IL", "NY", "OH"}, "warsaw": {"IN"}, "delhi": {"NY", "CA"}, "cairo": {"IL", "GA"},
    "milan": {"TN", "MI", "OH", "IL"}, "hamburg": {"NY", "NJ", "PA"}, "amsterdam": {"NY"}, "rotterdam": {"NY"},
    "madrid": {"IA"}, "lisbon": {"OH", "ME", "NH", "CT"}, "prague": {"OK"}, "brussels": {"WI", "IL"},
    "oslo": {"MN"}, "copenhagen": {"NY"}, "valencia": {"CA"}, "wellington": {"FL", "CO", "KS"},
    "brisbane": {"CA"}, "cologne": {"MN"}, "stuttgart": {"AR"}, "bogota": {"NJ"}, "edinburgh": {"IN"},
    "perth": {"NY"}, "santiago": set(), "porto": set(),
}
RE_US_CITY = re.compile(rf"\b({US_CITIES})\b", re.I)
RE_US_ABBR = re.compile(r"\b(NYC|SF|LA|DC|ATL|CHI|SEA|BOS)\b")
RE_CA_CITY = re.compile(rf"\b({CA_CITIES})\b", re.I)
RE_FOREIGN_STRONG = re.compile(rf"\b({FOREIGN_STRONG})\b", re.I)
RE_FOREIGN_CITY = re.compile(rf"\b({FOREIGN_CITY})\b", re.I)
RE_US_WORD = re.compile(r"\b(united states|u\.s\.a?\.?|usa|us|america|nationwide|north america)\b", re.I)
RE_CA_WORD = re.compile(r"\b(canada|canadian)\b", re.I)
RE_REMOTE = re.compile(r"\b(remote|anywhere|distributed|work from home|wfh|virtual)\b", re.I)
RE_STATE_ABBR = re.compile(r"(?:,|\s-|\s|^)\s*([A-Z]{2})\b")
RE_STATE_NAME = re.compile(r"\b(" + "|".join(sorted(US_STATES.values(), key=len, reverse=True)) + r")\b", re.I)
RE_PROV_NAME = re.compile(r"\b(" + "|".join(CA_PROV.values()) + r")\b", re.I)
US_CODES = {"US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA"}
CA_CODES = {"CA", "CAN", "CANADA"}
_SPLIT = re.compile(r"\s*(?:\||;|/|•|\bor\b|\band\b|\n)\s*")


def geo(location: str, country: str = "") -> str:
    """Classify a location as US, CA, REMOTE, OTHER or UNKNOWN."""
    c = (country or "").strip().upper()
    verdicts = {_geo_part(p.strip()) for p in _SPLIT.split((location or "").strip()) if p.strip()}
    if c in US_CODES:
        return "US"
    if c in CA_CODES:
        return "CA"
    order = ("US", "CA") if c else ("US", "CA", "REMOTE")
    for want in order:
        if want in verdicts:
            return want
    if c or "OTHER" in verdicts:
        return "OTHER"
    return "UNKNOWN"


def _geo_part(part: str, title_mode: bool = False) -> str:
    """Classify one fragment. In title_mode the text is a job title, so only
    unmistakable signals count (a city, "City, ST", a country name)."""
    strong = bool(RE_FOREIGN_STRONG.search(part))
    weak_m = RE_FOREIGN_CITY.search(part)
    if RE_CA_WORD.search(part) or RE_CA_CITY.search(part):
        return "CA"
    abbrs = [m.group(1) for m in (re.finditer(r",\s*([A-Z]{2})\b", part) if title_mode else RE_STATE_ABBR.finditer(part))]
    if not strong:
        if weak_m:
            # "Vienna, VA" is Virginia; "Amsterdam, NH" is North Holland
            if any(a in HOMONYMS.get(weak_m.group(1).lower(), set()) for a in abbrs):
                return "US"
            if not title_mode and RE_US_WORD.search(part):
                return "US"
            return "OTHER"
        if any(a in CA_ABBR for a in abbrs) or (not title_mode and RE_PROV_NAME.search(part)):
            return "CA"
        if any(a in US_STATES for a in abbrs) or RE_US_CITY.search(part) or RE_US_ABBR.search(part):
            return "US"
        if not title_mode and (RE_STATE_NAME.search(part) or RE_US_WORD.search(part)):
            return "US"
        if title_mode and re.search(r"\b(united states|usa|u\.s\.)", part, re.I):
            return "US"
    if strong or weak_m:
        return "OTHER"
    if not title_mode and RE_REMOTE.search(part):
        return "REMOTE"
    return "UNKNOWN"


def best_city(location: str, country: str = "") -> str:
    """The first US or Canadian place in a location string, cleaned up for a
    resume header ("San Francisco, CA"). Empty when there is none."""
    for part in _SPLIT.split((location or "").strip()):
        part = part.strip()
        if part and _geo_part(part) in ("US", "CA"):
            p = re.sub(r"\(.*?\)", "", part)
            p = re.sub(r"\b(hybrid|remote|onsite|on-site|in-office|hq|headquarters)\b[\s:-]*", "", p, flags=re.I)
            p = re.sub(r",?\s*(united states( of america)?|usa|us|canada)\s*$", "", p.strip(" ,-"), flags=re.I).strip(" ,-")
            for ab, name in {**US_STATES, **CA_PROV}.items():
                p = re.sub(rf",\s*{name}\s*$", f", {ab}", p, flags=re.I)
            p = {"NYC": "New York, NY", "SF": "San Francisco, CA", "LA": "Los Angeles, CA",
                 "DC": "Washington, DC", "New York City": "New York, NY"}.get(p, p)
            if p and not RE_REMOTE.search(p):
                return p
    return ""


def norm_name(s: str) -> str:
    s = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|technology|labs|group|holdings|plc|the)\b\.?",
               " ", (s or "").lower())
    return re.sub(r"[^a-z0-9]+", "", s)


def _names(text) -> set:
    return {norm_name(x) for x in re.split(r"[,\n]", text or "") if x.strip()}


class Matcher:
    FAMILY_ORDER = ["risk", "markets", "consulting", "product_marketing", "strategy_ops", "product", "gtm",
                    "finance", "venture", "analytics", "partnerships", "supply_chain", "general_business"]

    def __init__(self, filters_path: Path | None = None, tiers_path: Path | None = None):
        self.cfg = c = yaml.safe_load((filters_path or HERE / "filters.yaml").read_text())
        tp = tiers_path or HERE / "tiers.yaml"
        tiers = yaml.safe_load(tp.read_text()) if tp.exists() else {}
        self.tier1, self.tier2 = _names(tiers.get("tier1")), _names(tiers.get("tier2"))
        # Workday tenants are tokens like "ms" or "fmr"; the real names make tiering and alerts work.
        self.workday_names = {str(k).lower(): str(v) for k, v in (tiers.get("workday_names") or {}).items()}
        self.tier_exclude = {str(x).strip().lower() for x in (tiers.get("tier_exclude") or [])}
        rx = lambda pats: [re.compile(p, re.I) for p in (pats or [])]  # noqa: E731
        self.student, self.not_student, self.senior = (rx(c["levels"][k]) for k in ("student", "not_student", "senior"))
        self.ex_hard, self.ex_soft, self.soft_override = rx(c["exclude_hard"]), rx(c["exclude_soft"]), rx(c["soft_override"])
        self.ex_company = rx(c.get("exclude_company"))
        if os.environ.get("EXCLUDE_COMPANY", "").strip():
            self.ex_company.append(re.compile(os.environ["EXCLUDE_COMPANY"].strip(), re.I))
        self.term_bonus = rx(c.get("term_bonus"))
        self.entry_must, self.entry_markers, self.entry_always = (
            rx(c.get(k)) for k in ("entry_must_match", "entry_markers", "entry_always"))
        self.entry_families = set(c.get("entry_families") or [])
        fams = c["families"]
        self.families = [
            (n, fams[n].get("tier", "adjacent"), bool(fams[n].get("student_only")), rx(fams[n]["patterns"]))
            for n in self.FAMILY_ORDER + [x for x in fams if x not in self.FAMILY_ORDER]
            if n in fams and fams[n].get("enabled") is not False
        ]
        # cheap "could this possibly match" test for pre-filtering huge feeds
        self._quick = re.compile(
            r"intern|co-?op|new[- ]?grad|grad|campus|early|apprentice|rotational|fellow|student|associate|analyst|"
            r"junior|strateg|biz\s?ops|operations|chief of staff|special projects|founder|generalist|product|"
            r"program|market|gtm|growth|venture|trading", re.I)

    def quick(self, title: str, country: str = "") -> bool:
        c = (country or "").upper()
        return not (c and c not in US_CODES | CA_CODES) and bool(self._quick.search(title or ""))

    def tier(self, company: str, board: str = "") -> int:
        raw = (board or "").strip().lower()
        if raw in self.tier_exclude or norm_name(company) in self.tier_exclude:
            return 0
        n = norm_name(company)
        # a Workday tenant token (aptos|wd108|...) is not a company name: tier those by their name only
        b = "" if "|" in raw else norm_name(raw)
        if n in self.tier1 or (b and b in self.tier1):
            return 1
        if n in self.tier2 or (b and b in self.tier2):
            return 2
        return 0

    @staticmethod
    def _stale_term(text: str, now: datetime) -> bool:
        """True when the text names a term that has already started."""
        t = text.lower()
        years = [int(y) for y in re.findall(r"\b(20[12]\d)\b", t)]
        years += [2000 + int(y) for y in re.findall(r"(?:summer|winter|spring|fall|autumn)\s+'?(\d\d)\b", t)]
        if not years:
            return False
        y, m = now.year, now.month
        if max(years) != y:
            return max(years) < y
        if "winter" in t:
            return False  # "Winter <this year>" usually means the term starting in Dec or Jan
        if "spring" in t:
            return m >= 2
        if "summer" in t:
            return m >= 6
        if "fall" in t or "autumn" in t:
            return m >= 10
        return m >= 9  # a bare current year late in the year is last cycle's posting

    def classify(self, job: dict, now: float | None = None) -> dict | None:
        """Return a decision dict when the posting is worth an alert, else None."""
        title = (job.get("title") or "").strip()
        if not title:
            return None
        company, extra = job.get("company") or "", job.get("extra") or {}
        hay = f"{title} {extra.get('commitment', '')} {extra.get('level', '')}".strip()
        if any(p.search(company) for p in self.ex_company) or any(p.search(title) for p in self.ex_hard):
            return None
        if any(p.search(title) for p in self.ex_soft) and not any(p.search(title) for p in self.soft_override):
            return None

        g = geo(job.get("location") or "", job.get("country") or "")
        if g == "UNKNOWN":
            # some boards put the city in the title ("Product Manager Intern - Austin, TX")
            tg = _geo_part(title, title_mode=True)
            g = tg if tg in ("US", "CA", "OTHER") else ("REMOTE" if job.get("remote") else g)
        if g == "UNKNOWN" and not RE_GENERIC_LOC.search(job.get("location") or "") and \
                self.tier(company, job.get("board") or "") == 0:
            # A named place that is not recognisably US or Canadian. US and Canadian
            # postings nearly always carry a state or province, so this is almost
            # always abroad. Tier-listed companies are kept regardless.
            return None
        if g not in set(self.cfg["geo"]["allow"]):
            return None

        is_student = any(p.search(hay) for p in self.student) or bool(extra.get("terms"))
        now = now or time.time()
        if is_student:
            if any(p.search(title) for p in self.not_student) and not re.search(
                    r"\b(bachelor|undergrad|bs/|ba/|b\.s|b\.a)", title, re.I):
                return None
            if re.search(r"\b(senior|sr\.?|staff(?<!of staff)|principal|director|head of|vp|vice president)\b", title, re.I):
                return None
            if self._stale_term(f"{title} {extra.get('terms', '')}", datetime.fromtimestamp(now, tz=timezone.utc)):
                return None

        family = tier_name = None
        for name, ftier, student_only, pats in self.families:
            if (not student_only or is_student) and any(p.search(title) for p in pats):
                family, tier_name = name, ftier
                break
        if not family:
            return None

        if is_student:
            level = "student"
        else:
            if (not self.cfg.get("entry_fulltime", True) or family not in self.entry_families
                    or any(p.search(title) for p in self.senior)
                    or not any(p.search(title) for p in self.entry_must)
                    or not (any(p.search(title) for p in self.entry_markers)
                            or any(p.search(title) for p in self.entry_always))):
                return None
            level = "entry"

        sc, t = self.cfg["score"], self.tier(company, job.get("board") or "")
        score = sc[tier_name] + (sc["student"] if level == "student" else sc["entry"])
        score += sc["tier1"] if t == 1 else sc["tier2"] if t == 2 else 0
        if level == "student" and any(p.search(f"{hay} {extra.get('terms', '')}") for p in self.term_bonus):
            score += sc["term"]
        if job.get("posted") and now - job["posted"] <= sc["fresh_hours"] * 3600:
            score += sc["fresh"]
        pr = self.cfg["priority"]
        return {"family": family, "family_tier": tier_name, "level": level, "geo": g, "tier": t, "score": score,
                "priority": 1 if score >= pr["p1"] else 2 if score >= pr["p2"] else 3}


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def role_key(job: dict) -> str:
    """Company + title with no location: one role opened in several cities."""
    return f"ro:{norm_name(job.get('company') or '')}|{_slug(job.get('title'))}"


def fuzzy_key(job: dict) -> str:
    """Second de-dupe key: the same role reached through two different links."""
    loc = " ".join(_slug((job.get("location") or "").split("|")[0]).split()[:2])
    return f"fz:{norm_name(job.get('company') or '')}|{_slug(job.get('title'))}|{loc}"
