#!/usr/bin/env python3
"""
job-watch fetcher.

Reads companies.yml, pulls each company's public job board, keeps only the
roles that match the watch criteria, merges with the previous snapshot in
data/jobs.json (so we know what's new and what closed), and writes the result.

Standard library only -- runs anywhere Python 3.9+ is installed.

Usage:
    python3 scripts/fetch_jobs.py            # fetch all companies
    python3 scripts/fetch_jobs.py Samsara    # fetch one company (others kept as-is)
"""

import html
import json
import os
import re
import sys
import urllib.request
import urllib.parse
import urllib.error
import zlib
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPANIES_FILE = os.path.join(ROOT, "companies.yml")
DATA_FILE = os.path.join(ROOT, "data", "jobs.json")
PINNED_FILE = os.path.join(ROOT, "data", "pinned.json")   # roles kept open by hand after they left the board
CHANGES_FILE = os.path.join(ROOT, "data", "changes.log")

# ---------------------------------------------------------------- criteria --

TITLE_KEYWORDS = ["product"]          # title must contain one of these (case-insensitive)
TITLE_EXCLUDE_WORDS = ["design", "designer", "marketing", "engineer", "engineers", "engineering", "intern", "interns", "internship", "internships", "counsel", "marketer", "marketers"]      # ...and must not contain any of these as a standalone word
KEEP_CLOSED_DAYS = 30                 # how long closed roles stay visible on the dashboard

# ------------------------------------------------------------- helpers -----

def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def log(msg):
    print(msg, file=sys.stderr)


def read_companies(path=COMPANIES_FILE):
    """Tiny parser for the flat list-of-blocks format used in companies.yml.
    Avoids a PyYAML dependency so the script runs on a bare Python install."""
    companies, cur = [], None
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = re.sub(r"(^|\s)#.*$", "", raw).rstrip()     # comments start at "#" after a space; URLs may contain "#"
            if not line.strip():
                continue
            m = re.match(r"^-\s+(\w+):\s*(.*)$", line)
            if m:
                cur = {m.group(1): m.group(2).strip().strip('"\'')}
                companies.append(cur)
                continue
            m = re.match(r"^\s+(\w+):\s*(.*)$", line)
            if m and cur is not None:
                cur[m.group(1)] = m.group(2).strip().strip('"\'')
    for c in companies:
        for k in ("name", "ats", "board"):
            if k not in c:
                raise SystemExit(f"companies.yml: entry {c} is missing '{k}'")
        c["ats"] = c["ats"].lower()
    return companies


_AIA_CTX = {}


def _aia_context(host):
    """Some career sites (e.g. apply.ford.com) send their certificate without the intermediate.
    Browsers fill the gap from the certificate's "CA Issuers" link; Python doesn't. Do the same
    here: download that intermediate and add it to an otherwise normal, fully-verifying context."""
    if host in _AIA_CTX:
        return _AIA_CTX[host]
    import ssl, tempfile
    leaf = ssl.get_server_certificate((host, 443))
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
        f.write(leaf)
    info = ssl._ssl._test_decode_cert(f.name)          # stdlib helper; exposes the CA Issuers URL
    os.unlink(f.name)
    ctx = ssl.create_default_context()
    for issuer_url in info.get("caIssuers") or ():
        with urllib.request.urlopen(issuer_url, timeout=20) as r:
            der = r.read()
        pem = der.decode() if der.startswith(b"-----") else ssl.DER_cert_to_PEM_cert(der)
        ctx.load_verify_locations(cadata=pem)
    _AIA_CTX[host] = ctx
    return ctx


_BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"


def fetch_text(url, timeout=30, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "job-watch/1.0 (+github)", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace"), r
    except urllib.error.URLError as e:
        if "CERTIFICATE_VERIFY_FAILED" not in str(e) or "local issuer" not in str(e):
            raise
        host = urllib.parse.urlsplit(url).hostname
        with urllib.request.urlopen(req, timeout=timeout, context=_aia_context(host)) as r:
            return r.read().decode("utf-8", "replace"), r


def fetch_json(url, timeout=30, headers=None):
    body, r = fetch_text(url, timeout, headers)
    try:
        return json.loads(body)
    except ValueError:
        raise ValueError(f"not JSON (HTTP {r.status}, {r.headers.get('Content-Type')}): {body[:300]!r}") from None


def strip_html(s):
    if not s:
        return ""
    s = html.unescape(s)
    s = re.sub(r"<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"[ \t]+", " ", s)


# ------------------------------------------------------ classification -----

US_STATES = {
    "puerto rico","guam","us virgin islands","washington dc","washington d.c.",
    "alabama","alaska","arizona","arkansas","california","colorado","connecticut","delaware",
    "florida","georgia","hawaii","idaho","illinois","indiana","iowa","kansas","kentucky",
    "louisiana","maine","maryland","massachusetts","michigan","minnesota","mississippi",
    "missouri","montana","nebraska","nevada","new hampshire","new jersey","new mexico",
    "new york","north carolina","north dakota","ohio","oklahoma","oregon","pennsylvania",
    "rhode island","south carolina","south dakota","tennessee","texas","utah","vermont",
    "virginia","washington","west virginia","wisconsin","wyoming","district of columbia",
}
US_STATE_ABBR = {
    "AL","AK","AZ","AR","CA","CO","CT","DE","FL","GA","HI","ID","IL","IN","IA","KS","KY","LA",
    "ME","MD","MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ","NM","NY","NC","ND","OH","OK",
    "OR","PA","RI","SC","SD","TN","TX","UT","VT","VA","WA","WV","WI","WY","DC",
}
US_CITIES = {
    "san francisco","new york","nyc","los angeles","san diego","seattle","austin","denver",
    "chicago","boston","atlanta","phoenix","dallas","houston","miami","portland","nashville",
    "charlotte","washington, d.c.","washington dc","salt lake city","minneapolis","detroit",
    "philadelphia","raleigh","durham","pittsburgh","las vegas","san jose","palo alto",
    "mountain view","menlo park","sunnyvale","santa clara","oakland","irvine","orange county",
    "sacramento","boulder","kansas city","st. louis","columbus","indianapolis","tampa",
    "orlando","baltimore","richmond","buffalo","rochester","madison","milwaukee","omaha",
    "tempe","scottsdale","bay area","sf bay area","sf","silicon valley",
}
NON_US_MARKERS = {
    "canada","toronto","vancouver","montreal","calgary","ottawa","mexico","mexico city",
    "guadalajara","monterrey","united kingdom","uk","england","london","ireland","dublin",
    "germany","berlin","munich","france","paris","netherlands","amsterdam","spain","madrid",
    "barcelona","italy","milan","poland","warsaw","krakow","portugal","lisbon","sweden",
    "stockholm","denmark","copenhagen","norway","finland","switzerland","zurich","austria",
    "belgium","brussels","czech","prague","romania","bucharest","hungary","budapest",
    "israel","tel aviv","uae","dubai","abu dhabi","saudi","riyadh","qatar","egypt","cairo",
    "india","bangalore","bengaluru","hyderabad","pune","mumbai","delhi","gurgaon","chennai",
    "pakistan","islamabad","lahore","karachi","singapore","japan","tokyo","china","shanghai",
    "beijing","hong kong","taiwan","taipei","korea","seoul","australia","sydney","melbourne",
    "new zealand","brazil","sao paulo","são paulo","argentina","buenos aires","colombia",
    "bogota","chile","santiago","peru","lima","south africa","nigeria","kenya","philippines",
    "manila","vietnam","indonesia","malaysia","thailand","bangkok","emea","apac","latam",
    "dach","benelux","nordics","europe","bulgaria","sofia","costa rica","turkey","istanbul","ukraine","kyiv",
    "greece","athens","morocco","bangladesh","dhaka","sri lanka","colombo","south korea","czech republic",
    "united arab emirates","saudi arabia","hong kong","north america", "canada","ontario","quebec","british columbia","alberta","manitoba","saskatchewan","nova scotia","new brunswick",
}


# Every non-US country name: a location whose last part is one of these is not US.
WORLD_COUNTRIES = {c.lower() for c in """Afghanistan,Albania,Algeria,Andorra,Angola,Argentina,Armenia,Australia,Austria,Azerbaijan,Bahamas,Bahrain,
Bangladesh,Barbados,Belarus,Belgium,Belize,Benin,Bhutan,Bolivia,Bosnia and Herzegovina,Botswana,Brazil,Brunei,Bulgaria,Burkina Faso,
Burundi,Cambodia,Cameroon,Canada,Cape Verde,Chad,Chile,China,Colombia,Congo,Costa Rica,Croatia,Cuba,Cyprus,Czechia,Czech Republic,
Denmark,Djibouti,Dominican Republic,Ecuador,Egypt,El Salvador,Estonia,Eswatini,Ethiopia,Fiji,Finland,France,Gabon,Gambia,Georgia (country),
Germany,Ghana,Greece,Guatemala,Guinea,Guyana,Haiti,Honduras,Hong Kong,Hungary,Iceland,India,Indonesia,Iran,Iraq,Ireland,Israel,Italy,
Ivory Coast,Côte d'Ivoire,Jamaica,Japan,Jordan,Kazakhstan,Kenya,Korea,Republic of Korea,South Korea,Kosovo,Kuwait,Kyrgyzstan,Laos,Latvia,
Lebanon,Lesotho,Liberia,Libya,Liechtenstein,Lithuania,Luxembourg,Macau,Macao,Madagascar,Malawi,Malaysia,Maldives,Mali,Malta,Mauritius,
Mexico,Moldova,Monaco,Mongolia,Montenegro,Morocco,Mozambique,Myanmar,Namibia,Nepal,Netherlands,New Zealand,Nicaragua,Niger,Nigeria,
North Macedonia,Norway,Oman,Pakistan,Panama,Papua New Guinea,Paraguay,Peru,Philippines,Poland,Portugal,Qatar,Romania,Russia,
Russian Federation,Rwanda,Saudi Arabia,Senegal,Serbia,Singapore,Slovakia,Slovenia,South Africa,Spain,Sri Lanka,Sudan,Suriname,Sweden,
Switzerland,Syria,Taiwan,Tajikistan,Tanzania,Thailand,Togo,Trinidad and Tobago,Tunisia,Turkey,Türkiye,Turkmenistan,Uganda,Ukraine,
United Arab Emirates,United Kingdom,Great Britain,England,Scotland,Wales,Northern Ireland,Uruguay,Uzbekistan,Venezuela,Vietnam,Viet Nam,
Yemen,Zambia,Zimbabwe""".replace("\n", "").split(",")}


def _tokens(s):
    return [t.strip() for t in re.split(r"[,;\-/|()]+|\s{2,}", s) if t.strip()]


def classify_us(location_text):
    """Return True (US), False (not US) or None (can't tell)."""
    low = location_text.lower()
    if re.search(r"\b(united states|usa|u\.s\.a?\.?|us only|us-based)\b", low):
        return True
    if re.search(r"(^|[\s\-,(])us([\s\-,)]|$)", low):            # "Remote - US", "US Remote"
        return True
    if any(t.strip().lower() in US_STATES for t in re.split(r"[,;|]", low)):   # "Albuquerque, New Mexico" before the "mexico" marker
        return True
    if any(re.search(r"\b" + re.escape(m) + r"\b", low) for m in NON_US_MARKERS):
        return False
    last = re.split(r"[,;|]", low)[-1].strip()
    if last not in US_STATES and (last in WORLD_COUNTRIES or any(re.search(r"\b" + re.escape(c) + r"\b", last) for c in WORLD_COUNTRIES if len(c) > 5)):
        return False
    toks = [t.lower() for t in _tokens(location_text)]
    if any(t in US_STATES or t in US_CITIES for t in toks):
        return True
    if any(t.strip().upper() in US_STATE_ABBR for t in _tokens(location_text) if len(t.strip()) == 2):
        return True
    if re.search(r"\bremote\b", low) and not toks[1:]:
        return None                                              # bare "Remote" -- can't tell
    # "City, Region" with no US state, state code or country anywhere (e.g. "Ho Chi Minh City, Ho Chi Minh"):
    # US postings name their state, so this is a foreign location whose country was left off.
    parts = [x.strip() for x in re.split(r"[,;|]", low) if x.strip()]
    if len(parts) >= 2 and not re.search(r"remote|hybrid|multiple|various|anywhere|virtual|nationwide", low):
        return False
    return None


def classify_remote(location_text, title, metadata_text="", content_text=""):
    """Return (value, confidence). value in remote|hybrid|onsite|unknown."""
    loc = f"{location_text} {title}".lower()
    if "hybrid" in loc:
        return "hybrid", "high"
    if re.search(r"\bremote\b", loc):
        return "remote", "high"
    if re.search(r"\b(on-?site|in[- ]office)\b", loc):
        return "onsite", "high"
    meta = metadata_text.lower()
    tag = re.search(r"#li-(remote|hybrid|onsite)", content_text.lower())      # LinkedIn workplace tags are reliable
    if tag:
        return tag.group(1), "medium"
    if "hybrid" in meta:
        return "hybrid", "medium"
    if re.search(r"\bremote\b", meta):
        return "remote", "medium"
    if re.search(r"\b(on-?site|in[- ]office)\b", meta):
        return "onsite", "medium"
    body = content_text.lower()
    if re.search(r"\b(fully remote|remote-first|remote first|this (role|position) is remote|work remotely|remote (role|position|opportunity))\b", body):
        return "remote", "low"
    if re.search(r"\bhybrid\b", body):
        return "hybrid", "low"
    if re.search(r"\b(on-?site|in[- ]office|in the office)\b", body) and re.search(r"\b(days? (a|per) week|5 days)\b", body):
        return "onsite", "low"
    return "unknown", "none"


SALARY_RE = re.compile(
    r"\$\s?(\d{2,3}(?:,\d{3})+|\d{5,6}(?![\d,])|\d{2,3}(?:\.\d)?\s?[kK])(?:\.\d{2})?\s*(?:USD\s*)?(?:-|–|—|to)\s*\$?\s?(\d{2,3}(?:,\d{3})+|\d{5,6}(?![\d,])|\d{2,3}(?:\.\d)?\s?[kK])"
)


def _money(s):
    s = s.replace(",", "").replace(" ", "")
    if s[-1] in "kK":
        return int(float(s[:-1]) * 1000)
    return int(s)


SALARY_USD_RE = re.compile(r"(?:USD\s*\$?\s*)?(\d{2,3},\d{3})\s*(?:USD)?\s*(?:-|–|—|to)\s*\$?\s*(\d{2,3},\d{3})\s*USD\b")


def salary_from_text(text):
    for m in SALARY_USD_RE.finditer(text):
        lo, hi = _money(m.group(1)), _money(m.group(2))
        if 40_000 <= lo <= hi <= 2_000_000:
            return {"min": lo, "max": hi, "currency": "USD", "source": "description"}
    for m in SALARY_RE.finditer(text):
        lo, hi = _money(m.group(1)), _money(m.group(2))
        if 40_000 <= lo <= hi <= 2_000_000:
            return {"min": lo, "max": hi, "currency": "USD", "source": "description"}
    return None


# --------------------------------------------------------------- adapters --
# Each adapter returns a list of normalized job dicts for a company.

def fetch_greenhouse(company):
    board = company["board"]
    data = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true")
    out = []
    for j in data.get("jobs", []):
        title = j.get("title", "") or ""
        if title_matches(title):
            # The list endpoint omits pay ranges; the per-job endpoint has them.
            try:
                detail = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{j['id']}?pay_transparency=true")
                for k in ("content", "pay_input_ranges", "metadata", "offices", "location"):
                    if detail.get(k) is not None:
                        j[k] = detail[k]
            except Exception as e:          # noqa: BLE001 - enrichment is best-effort
                log(f"[{company['name']}] detail fetch failed for {j.get('id')}: {e}")
        loc = (j.get("location") or {}).get("name", "") or ""
        offices = [o.get("name", "") for o in (j.get("offices") or []) if o.get("name")]
        office_locs = [o.get("location", "") for o in (j.get("offices") or []) if o.get("location")]
        meta_text = " ".join(f"{m.get('name','')}: {m.get('value','')}" for m in (j.get("metadata") or []) if m.get("value"))
        content = strip_html(j.get("content", ""))
        salary = None
        ranges = j.get("pay_input_ranges") or j.get("pay_ranges") or []
        if ranges:
            r = ranges[0]
            lo = r.get("min_cents"); hi = r.get("max_cents")
            if lo is not None and hi is not None:
                salary = {"min": lo // 100, "max": hi // 100,
                          "currency": r.get("currency_type", "USD"), "source": "posting"}
        if salary is None:
            salary = salary_from_text(content)
        out.append({
            "job_id": str(j.get("id")),
            "req_id": j.get("requisition_id") or None,
            "title": title,
            "location": loc,
            "location_detail": " | ".join(x for x in office_locs or offices if x),
            "department": ", ".join(d.get("name", "") for d in (j.get("departments") or []) if d.get("name")),
            "published_at": j.get("first_published"),
            "updated_at": j.get("updated_at"),
            "url": j.get("absolute_url"),
            "salary": salary,
            "_meta_text": meta_text,
            "_content": content,
        })
    return out


def fetch_lever(company):
    board = company["board"]
    data = fetch_json(f"https://api.lever.co/v0/postings/{board}?mode=json")
    out = []
    for j in data:
        cats = j.get("categories") or {}
        loc = cats.get("location", "") or ""
        all_locs = j.get("allLocations") or []
        content = strip_html(j.get("descriptionPlain") or j.get("description") or "")
        created = j.get("createdAt")
        published = datetime.fromtimestamp(created / 1000, tz=timezone.utc).isoformat() if created else None
        salary = None
        sr = j.get("salaryRange") or {}
        if sr.get("min") and sr.get("max"):
            salary = {"min": int(sr["min"]), "max": int(sr["max"]), "currency": sr.get("currency", "USD"), "source": "posting"}
        if salary is None:
            salary = salary_from_text(content)
        out.append({
            "job_id": j.get("id"),
            "req_id": None,
            "title": j.get("text", ""),
            "location": loc,
            "location_detail": " | ".join(all_locs),
            "department": " / ".join(x for x in (cats.get("team"), cats.get("department")) if x),
            "published_at": published,
            "updated_at": None,
            "url": j.get("hostedUrl"),
            "salary": salary,
            "_meta_text": f"workplaceType: {j.get('workplaceType','')}",
            "_content": content,
        })
    return out


def fetch_ashby(company):
    board = company["board"]
    data = fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true")
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location", "") or ""
        secondary = [s.get("location", "") for s in (j.get("secondaryLocations") or [])]
        content = strip_html(j.get("descriptionHtml") or j.get("descriptionPlain") or "")
        salary = None
        comp = j.get("compensation") or {}
        tiers = comp.get("compensationTiers") or []
        for t in tiers:
            for c in t.get("components") or []:
                if c.get("compensationType") == "Salary" and c.get("minValue") and c.get("maxValue"):
                    salary = {"min": int(c["minValue"]), "max": int(c["maxValue"]),
                              "currency": c.get("currencyCode", "USD"), "source": "posting"}
                    break
            if salary:
                break
        if salary is None and comp.get("compensationTierSummary"):
            salary = salary_from_text(comp["compensationTierSummary"])
        if salary is None:
            salary = salary_from_text(content)
        wt = j.get("workplaceType") or ""
        meta = f"workplaceType: {wt}" + (" remote" if j.get("isRemote") else "")
        out.append({
            "job_id": j.get("id"),
            "req_id": None,
            "title": j.get("title", ""),
            "location": loc,
            "location_detail": " | ".join(x for x in secondary if x),
            "department": " / ".join(x for x in (j.get("department"), j.get("team")) if x),
            "published_at": j.get("publishedAt"),
            "updated_at": None,
            "url": j.get("jobUrl") or j.get("applyUrl"),
            "salary": salary,
            "_meta_text": meta,
            "_content": content,
        })
    return out


COUNTRY_NAMES = {'US': 'United States', 'CA': 'Canada', 'MX': 'Mexico', 'BR': 'Brazil', 'AR': 'Argentina', 'CL': 'Chile', 'CO': 'Colombia', 'PE': 'Peru', 'CR': 'Costa Rica', 'GB': 'United Kingdom', 'UK': 'United Kingdom', 'IE': 'Ireland', 'DE': 'Germany', 'FR': 'France', 'ES': 'Spain', 'PT': 'Portugal', 'IT': 'Italy', 'NL': 'Netherlands', 'BE': 'Belgium', 'CH': 'Switzerland', 'AT': 'Austria', 'SE': 'Sweden', 'NO': 'Norway', 'DK': 'Denmark', 'FI': 'Finland', 'PL': 'Poland', 'CZ': 'Czech Republic', 'RO': 'Romania', 'BG': 'Bulgaria', 'HU': 'Hungary', 'GR': 'Greece', 'TR': 'Turkey', 'UA': 'Ukraine', 'IL': 'Israel', 'AE': 'United Arab Emirates', 'SA': 'Saudi Arabia', 'QA': 'Qatar', 'EG': 'Egypt', 'ZA': 'South Africa', 'NG': 'Nigeria', 'KE': 'Kenya', 'MA': 'Morocco', 'IN': 'India', 'PK': 'Pakistan', 'BD': 'Bangladesh', 'LK': 'Sri Lanka', 'SG': 'Singapore', 'MY': 'Malaysia', 'ID': 'Indonesia', 'TH': 'Thailand', 'VN': 'Vietnam', 'PH': 'Philippines', 'JP': 'Japan', 'KR': 'South Korea', 'CN': 'China', 'HK': 'Hong Kong', 'TW': 'Taiwan', 'AU': 'Australia', 'NZ': 'New Zealand'}


NON_US_MARKERS |= {v.lower() for k, v in COUNTRY_NAMES.items() if k != "US"}


def fetch_smartrecruiters(company):
    """SmartRecruiters public Posting API (no auth). board = the company identifier
    in https://api.smartrecruiters.com/v1/companies/<identifier>/postings"""
    board = company["board"]
    base = f"https://api.smartrecruiters.com/v1/companies/{board}/postings"
    items, offset = [], 0
    while True:
        page = fetch_json(f"{base}?limit=100&offset={offset}")
        items.extend(page.get("content", []))
        offset += 100
        if offset >= int(page.get("totalFound", 0)) or not page.get("content"):
            break
    out = []
    for j in items:
        title = j.get("name", "") or ""
        loc = j.get("location") or {}
        code = (loc.get("country") or "").upper()
        country = COUNTRY_NAMES.get(code, f"country {code}" if code else "")
        parts, seen = [], set()
        for x in (loc.get("city"), loc.get("region"), country):
            if x and x.lower() not in seen:
                parts.append(x); seen.add(x.lower())
        loc_name = ", ".join(parts)
        flags = []
        if loc.get("remote"):
            flags.append("Remote")
        if loc.get("hybrid"):
            flags.append("Hybrid")
        if flags:
            loc_name = f"{' / '.join(flags)} - {loc_name}" if loc_name else " / ".join(flags)
        content, url, salary = "", f"https://jobs.smartrecruiters.com/{board}/{j.get('id')}", None
        if title_matches(title):
            try:
                d = fetch_json(f"{base}/{j.get('id')}")
                secs = (d.get("jobAd") or {}).get("sections") or {}
                content = strip_html(" ".join((secs.get(k) or {}).get("text", "") for k in
                                              ("jobDescription", "qualifications", "additionalInformation", "companyDescription")))
                # postingUrl is the job description page; applyUrl skips straight to the form
                url = d.get("postingUrl") or url
                salary = salary_from_text(content)
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {j.get('id')}: {e}")
        meta = " ".join(f"{c.get('fieldLabel','')}: {c.get('valueLabel','')}" for c in (j.get("customField") or []) if c.get("valueLabel"))
        out.append({
            "job_id": str(j.get("id")),
            "req_id": j.get("refNumber") or None,
            "title": title,
            "location": loc_name,
            "location_detail": "",
            "department": (j.get("department") or {}).get("label", "") or "",
            "published_at": j.get("releasedDate"),
            "updated_at": None,
            "url": url,
            "salary": salary,
            "_meta_text": meta + (" remote" if loc.get("remote") else "") + (" hybrid" if loc.get("hybrid") else ""),
            "_content": content,
        })
    return out


import http.cookiejar
_WD_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
_WD_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) job-watch/1.0", "Accept": "application/json",
               "Accept-Language": "en-US,en;q=0.9"}


def _retry(fn, tries=4):
    import time
    for i in range(tries):
        try:
            return fn()
        except Exception as e:          # noqa: BLE001 - transient 5xx / timeouts are common on Workday
            if i == tries - 1:
                raise
            wait = 2 * (i + 1)
            if getattr(e, "code", None) == 429:      # "Too Many Requests": back off properly, as long as the site asks (max 60s)
                after = (e.headers.get("Retry-After") or "") if e.headers else ""
                wait = min(60, int(after) if after.isdigit() else 15 * (i + 1))
            log(f"  retry {i + 1} in {wait}s after: {e}")
            time.sleep(wait)


WORKDAY_GAP = 1.0                     # seconds between Workday requests; it rate-limits across all its customers' boards
_wd_last = [0.0]


def _pace(url):
    import time
    if (urllib.parse.urlsplit(url).hostname or "").endswith(".myworkdayjobs.com"):
        time.sleep(max(0.0, _wd_last[0] + WORKDAY_GAP - time.monotonic()))
        _wd_last[0] = time.monotonic()


def wd_get(url, timeout=60, as_json=True, tries=4):
    def go():
        _pace(url)
        req = urllib.request.Request(url, headers=_WD_HEADERS)
        with _WD_OPENER.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if as_json else raw
    return _retry(go, tries)


def fetch_json_post(url, body, timeout=60):
    def go():
        _pace(url)
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={**_WD_HEADERS, "Content-Type": "application/json"})
        with _WD_OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    return _retry(go)


PREV_BY_COMPANY = {}                  # company name -> rows of the last snapshot (filled by main)
_ROW_FIELDS = ("job_id", "req_id", "title", "location", "location_detail", "department", "published_at", "updated_at", "url", "salary")


def previous_row(company, url_end):
    """The last snapshot's row for a posting, by the end of its URL (open or recently closed)."""
    return next((j for j in PREV_BY_COMPANY.get(company["name"], []) if (j.get("url") or "").rstrip("/").endswith(url_end.rstrip("/"))), None)


def reuse_row(prev, title):
    """A still-listed posting whose page wasn't (or couldn't be) opened this time: keep what we already know."""
    r = {k: prev.get(k) for k in _ROW_FIELDS}
    r.update(title=title or prev["title"], _meta_text="", _content="", _remote=(prev.get("remote"), prev.get("remote_confidence")))
    if prev.get("partial"):
        r["partial"] = True
    return r


def foreign_only(loc):
    """True only when a single location plainly names a foreign country first or last ("India, Pune")."""
    parts = [x.strip() for x in loc.split(",") if x.strip()]
    if not parts or any(x.lower() in US_STATES or x.upper() in US_STATE_ABBR | {"US", "USA"} or "united states" in x.lower() for x in parts):
        return False
    return parts[0].lower() in WORLD_COUNTRIES or parts[-1].lower() in WORLD_COUNTRIES


DEBUG = os.environ.get("JOBWATCH_DEBUG") == "1"


def debug_dump(company, payload):
    if not DEBUG:
        return
    os.makedirs(os.path.join(ROOT, "data", "debug"), exist_ok=True)
    with open(os.path.join(ROOT, "data", "debug", f"{company['name'].replace(' ', '_')}.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=1, ensure_ascii=False, default=str)


def fetch_workday(company):
    """Workday hosted career sites.  board = "<tenant>.<wd#>/<site>", e.g. "hitachi.wd1/hitachi"
    for https://hitachi.wd1.myworkdayjobs.com/hitachi .  Optional "filter": comma-separated
    substrings; a posting is kept only if one of them appears in its detail (e.g. the hiring
    company name on a shared group-wide board)."""
    tenant_host, site = company["board"].split("/", 1)
    tenant = tenant_host.split(".")[0]
    base = f"https://{tenant_host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    filters = [x.strip().lower() for x in company.get("filter", "").split(",") if x.strip()]
    search = "" if company.get("scan", "").lower() == "all" else " ".join(TITLE_KEYWORDS)
    # optional facets, e.g.  facets: jobFamilyGroup=abc123,def456; locationCountry=xyz
    facets = {}
    for part in company.get("facets", "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            facets[k.strip()] = [x.strip() for x in v.split(",") if x.strip()]
    postings, offset, first_page, pages = [], 0, None, []
    try:
        wd_get(f"https://{tenant_host}.myworkdayjobs.com/{site}", as_json=False)     # establishes the session cookie
    except Exception as e:          # noqa: BLE001
        log(f"[{company['name']}] cookie warm-up failed: {e}")
    while True:
        page = fetch_json_post(f"{base}/jobs", {"appliedFacets": facets, "limit": 20, "offset": offset, "searchText": search})
        pages.append((offset, len(page.get("jobPostings") or []), page.get("total")))
        if first_page is None:
            first_page = page
        items = page.get("jobPostings") or []
        postings.extend(items)
        offset += 20
        total = int((first_page or {}).get("total") or 0)          # later pages report total=0
        if not items or offset >= total or offset > 6000:
            break
    if len(postings) < 0.9 * min(total, 6000):                     # a cut-off list would wrongly close everything missing from it
        raise ValueError(f"Workday returned only {len(postings)} of {total} postings")
    company["_board_total"] = len(postings)
    def known(jp):                                                 # new roles first, so a rate limit costs re-checks rather than news
        p = previous_row(company, jp["externalPath"]) if title_matches(jp.get("title") or "") and jp.get("externalPath") else None
        return bool(p and not p.get("partial"))
    postings.sort(key=known)
    out, first_detail, orgs, fails = [], None, {}, 0
    for jp in postings:
        title = jp.get("title", "") or ""
        if not title_matches(title):
            continue
        path = jp.get("externalPath") or ""
        # Open as few pages as possible, or Workday starts refusing them (HTTP 429): skip plainly foreign roles, and
        # reuse what we know about roles already in the snapshot, re-reading each of those once a week.
        listed = jp.get("locationsText") or ""
        if foreign_only(listed):
            continue
        prev = previous_row(company, path) if path else None
        if prev and not prev.get("partial") and prev.get("title") == title and zlib.crc32(path.encode()) % 7 != datetime.now(timezone.utc).weekday():
            out.append(reuse_row(prev, title))
            continue
        d = None
        if fails < 3:                                              # three refusals in a row: stop asking this board for pages
            try:
                d = wd_get(f"{base}{path}", tries=2)
                fails = 0
            except Exception as e:          # noqa: BLE001
                fails += 1
                log(f"[{company['name']}] detail fetch failed for {path}: {e}")
        if d is None:                                              # still listed, so never drop it (that would show it as closed)
            place = path.split("/")[2] if path.count("/") >= 3 else ""
            if prev:
                out.append(reuse_row(prev, title))
            elif not filters and not foreign_only(place.replace("-", ",")):
                if not listed or re.match(r"\d+ Locations", listed):
                    listed = re.sub(r"-+", " ", place).strip()
                jid = re.sub(r"-\d{1,2}$", "", path.rsplit("_", 1)[-1])
                out.append({"job_id": jid, "req_id": jid, "title": title, "location": listed, "location_detail": "", "department": "",
                            "published_at": None, "updated_at": None, "url": f"https://{tenant_host}.myworkdayjobs.com/{site}{path}",
                            "salary": None, "partial": True, "_meta_text": "", "_content": ""})     # details filled in by a later sweep
            continue
        info = d.get("jobPostingInfo") or {}
        if first_detail is None:
            first_detail = d
        content = strip_html(info.get("jobDescription", ""))
        org = (d.get("hiringOrganization") or {}).get("name", "") if isinstance(d.get("hiringOrganization"), dict) else ""
        orgs[org] = orgs.get(org, 0) + 1
        hay = (org + " " + content[:1500]).lower()
        if filters and not any(f in hay for f in filters):
            continue
        locs = [info.get("location", "")] + [x for x in (info.get("additionalLocations") or []) if x]
        country = (info.get("country") or {}).get("descriptor", "") if isinstance(info.get("country"), dict) else ""
        loc_name = "; ".join(x for x in locs if x) or jp.get("locationsText", "") or ""
        if not loc_name:                                   # fall back to the requisition location, then the description's "Location:" line
            rl = info.get("jobRequisitionLocation") or {}
            loc_name = re.sub(r"^\([A-Z]+\)", "", rl.get("descriptor", "") or "").replace("_", " ").strip()
            if not country and isinstance(rl.get("country"), dict):
                country = rl["country"].get("descriptor", "") or COUNTRY_NAMES.get(rl["country"].get("alpha2Code", ""), "")
            m = re.search(r"Location:\s*(.+?)\s*(?:Job ID|Req(?:uisition)? ID|Date Posted|$)", content[:600])
            if m and len(m.group(1)) < 80:
                loc_name = m.group(1).strip(" .,:") or loc_name
        if country and country.lower().split(" of ")[0] not in loc_name.lower():     # "United States of America" vs "United States"
            loc_name = f"{loc_name}, {country}" if loc_name else country
        remote_type = (info.get("remoteType") or "")
        published = info.get("startDate") or None          # YYYY-MM-DD (Workday gives no time of day)
        m = re.search(r"Posted\s+(Today|Yesterday|(\d+)\+?\s+Days?\s+Ago)", jp.get("postedOn", "") or info.get("postedOn", "") or "", re.I)
        if m:                                              # some tenants bump startDate on every refresh; "Posted N Days Ago" is steadier
            days = 0 if m.group(1).lower() == "today" else 1 if m.group(1).lower() == "yesterday" else int(m.group(2))
            derived = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
            if "+" not in m.group(0) and (not published or derived < published):
                published = derived
        out.append({
            "job_id": info.get("jobReqId") or path.rsplit("_", 1)[-1] or path,
            "req_id": info.get("jobReqId") or None,
            "title": title,
            "location": loc_name,
            "location_detail": "",
            "department": org,
            "published_at": published,
            "updated_at": None,
            "url": info.get("externalUrl") or f"https://{tenant_host}.myworkdayjobs.com/{site}{path}",
            "salary": salary_from_text(content),
            "_meta_text": f"remoteType: {remote_type} timeType: {info.get('timeType', '')} postedOn: {jp.get('postedOn', '')} "
                          + ("remote" if re.search(r"Remote:\s*Yes", content[:800]) or remote_type.lower() in ("virtual", "remote") else "")
                          + (" hybrid" if remote_type.lower() == "hybrid" else ""),
            "_content": content,
        })
    debug_dump(company, {"first_page_keys": list((first_page or {}).keys()), "first_postings": postings[:3],
                         "facets": [(f.get("facetParameter"), [(v.get("descriptor"), v.get("id")) for v in (f.get("values") or [])[:15]])
                                    for f in ((first_page or {}).get("facets") or [])],
                         "first_detail": first_detail, "kept": len(out), "scanned": len(postings),
                         "orgs_of_title_matches": orgs, "total_reported": (first_page or {}).get("total"), "pages": pages[:12],
                         "kept_rows": [{k: v for k, v in r.items() if k != "_content"} | {"_content_head": r["_content"][:500]} for r in out],
                         "pay_snippets": [[r["_content"][max(0, m.start() - 120): m.end() + 60] for m in list(re.finditer(r"USD|\$\s?\d", r["_content"]))[:3]] for r in out[:6]]})
    return out


def fetch_phenom(company):
    """Phenom People career sites (URLs like https://<host>/<country>/<lang>/search-results).
    board = "<host>/<country>/<lang>", e.g. "vgcareers.virgingalactic.com/global/en" """
    host, country, lang = company["board"].split("/", 2)
    base = f"https://{host}"
    body_base = {"lang": f"{lang}_{country}", "deviceType": "desktop", "country": country, "pageName": "search-results",
                 "ddoKey": "refineSearch", "sortBy": "", "subsearch": "", "jobs": True, "counts": True,
                 "all_fields": ["category", "country", "state", "city", "type"], "size": 50, "clearAll": False,
                 "jdsource": "facets", "isSliderEnable": False, "siteType": "external", "keywords": company.get("keyword") or "",
                 "global": country == "global", "selected_fields": {}}
    jobs, offset, first = [], 0, None
    while True:
        page = fetch_json_post(f"{base}/widgets", {**body_base, "from": offset})
        rs = (page.get("refineSearch") or {})
        data = rs.get("data") or {}
        items = data.get("jobs") or []
        if first is None:
            first = {"keys": list(page.keys()), "rs_keys": list(rs.keys()), "data_keys": list(data.keys()),
                     "totalHits": rs.get("totalHits") or data.get("totalHits"), "sample": items[:2]}
        jobs.extend(items)
        offset += len(items)
        total = int(rs.get("totalHits") or data.get("totalHits") or 0)
        if not items or offset >= total or offset > 5000:
            break
    out = []
    for j in jobs:
        title = j.get("title", "") or ""
        loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x) or (j.get("location") or "")
        content, url = "", j.get("applyUrl") or ""
        seq = j.get("jobSeqNo") or j.get("jobId") or ""
        if title_matches(title):
            # job page: the Phenom "jobDetail" widget returns the full description
            try:
                d = fetch_json_post(f"{base}/widgets", {"lang": f"{lang}_{country}", "deviceType": "desktop", "country": country,
                                                        "pageName": "job-details", "ddoKey": "jobDetail", "jobId": seq, "siteType": "external"})
                jd = (d.get("jobDetail") or {}).get("data") or {}
                jo = jd.get("job") or jd
                content = strip_html(jo.get("description") or jo.get("descriptionTeaser") or "")
                url = jo.get("jobUrl") or url
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {seq}: {e}")
                content = strip_html(j.get("descriptionTeaser") or "")
        # Always link to the Phenom job page (applyUrl drops straight into the application form).
        slug = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-") or "job"
        url = f"{base}/{country}/{lang}/job/{seq}/{slug}" if seq else url
        posted = j.get("postedDate") or j.get("dateCreated") or None
        if isinstance(posted, (int, float)):
            posted = datetime.fromtimestamp(posted / 1000, tz=timezone.utc).isoformat()
        out.append({
            "job_id": str(seq or j.get("reqId") or title),
            "req_id": j.get("reqId") or None,
            "title": title,
            "location": loc,
            "location_detail": "; ".join(x for x in (j.get("multi_location") or []) if isinstance(x, str)),
            "department": j.get("category") or "",
            "published_at": posted,
            "updated_at": None,
            "url": url,
            "salary": salary_from_text(content) if content else None,
            "_meta_text": f"type: {j.get('type', '')} workplace: {j.get('workplaceType', '') or j.get('remote', '')}",
            "_content": content,
        })
    debug_dump(company, {"first_page": first, "scanned": len(jobs), "kept": len([o for o in out if title_matches(o['title'])]),
                         "kept_rows": [{k: v for k, v in r.items() if k != "_content"} | {"_content_head": r["_content"][:400]} for r in out if title_matches(r["title"])]})
    return out


def fetch_jobvite(company):
    """Jobvite career pages (https://jobs.jobvite.com/<token>/jobs).  No JSON feed, so this
    parses the HTML job list and each matching job's page (which carries schema.org JSON-LD)."""
    token = company["board"]
    base = f"https://jobs.jobvite.com/{token}"
    html_list = wd_get(f"{base}/jobs", as_json=False)
    out, first = [], None
    # Each row: <a href="/<token>/job/<id>" class="jv-job-list-name">Title</a> ... <div class="jv-job-list-location">Loc</div>
    rows = re.findall(r'href="(/' + re.escape(token) + r'/job/([^"]+))"[^>]*class="jv-job-list-name"[^>]*>(.*?)</a>(.*?)(?=<a [^>]*class="jv-job-list-name"|</table>|$)',
                      html_list, re.S)
    if not rows:   # alternate markup: name inside an <a> that comes after the class attribute
        rows = re.findall(r'<a[^>]*class="jv-job-list-name"[^>]*href="(/' + re.escape(token) + r'/job/([^"]+))"[^>]*>(.*?)</a>(.*?)(?=<a [^>]*class="jv-job-list-name"|</table>|$)',
                          html_list, re.S)
    for href, jid, title_html, rest in rows:
        title = strip_html(title_html).strip()
        locm = re.search(r'jv-job-list-location[^>]*>(.*?)</', rest, re.S)
        loc = strip_html(locm.group(1)).strip() if locm else ""
        content, published, salary, url = "", None, None, f"{base}/job/{jid}"
        if title_matches(title):
            try:
                page = wd_get(url, as_json=False)
                ld = None
                for blob in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
                    try:
                        obj = json.loads(blob.strip())
                        objs = obj if isinstance(obj, list) else [obj]
                        ld = next((o for o in objs if isinstance(o, dict) and o.get("@type") == "JobPosting"), None)
                        if ld:
                            break
                    except Exception:
                        continue
                if first is None:
                    first = {"ld_keys": list(ld.keys()) if ld else None, "page_head": re.sub(r"\s+", " ", strip_html(page))[:600]}
                if ld:
                    content = strip_html(ld.get("description", ""))
                    published = ld.get("datePosted")
                    jl = ld.get("jobLocation")
                    jl = jl[0] if isinstance(jl, list) and jl else jl
                    addr = (jl or {}).get("address") or {}
                    if isinstance(addr, dict):
                        parts = [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")]
                        loc2 = ", ".join(x for x in parts if isinstance(x, str) and x)
                        if loc2 and len(loc2) > len(loc):
                            loc = loc2
                    if str(ld.get("jobLocationType", "")).upper() == "TELECOMMUTE":
                        loc = f"Remote - {loc}" if loc else "Remote"
                    bs = ld.get("baseSalary") or {}
                    v = bs.get("value") if isinstance(bs, dict) else None
                    if isinstance(v, dict) and v.get("minValue") and v.get("maxValue"):
                        salary = {"min": int(float(v["minValue"])), "max": int(float(v["maxValue"])),
                                  "currency": bs.get("currency", "USD"), "source": "posting"}
                if not content:
                    m = re.search(r'jv-job-detail-description[^>]*>(.*?)<div[^>]*class="jv-job-detail-apply', page, re.S)
                    content = strip_html(m.group(1)) if m else strip_html(page)[:8000]
                if salary is None:
                    salary = salary_from_text(content)
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {jid}: {e}")
        out.append({
            "job_id": jid, "req_id": None, "title": title, "location": loc, "location_detail": "",
            "department": "", "published_at": published, "updated_at": None, "url": url, "salary": salary,
            "_meta_text": "", "_content": content,
        })
    debug_dump(company, {"rows_found": len(rows), "first_detail": first, "sample_rows": [r[2][:80] + " @ " + strip_html(re.search(r'jv-job-list-location[^>]*>(.*?)</', r[3], re.S).group(1) if re.search(r'jv-job-list-location[^>]*>(.*?)</', r[3], re.S) else '?') for r in rows[:5]],
                         "html_head": html_list[:1500] if not rows else None,
                         "job_links": sorted(set(re.findall(r'href="([^"]*?/job/[^"]*)"', html_list)))[:40] if not rows else None,
                         "around_first_job": (lambda i: html_list[max(0, i - 1500): i + 1500] if i >= 0 else None)(html_list.find("/job/")) if not rows else None,
                         "scripts": re.findall(r'<script[^>]+src="([^"]+)"', html_list)[:20] if not rows else None,
                         "json_blobs": [b[:300] for b in re.findall(r'<script[^>]*type="application/(?:ld\+)?json"[^>]*>(.*?)</script>', html_list, re.S)][:5] if not rows else None,
                         "kept_rows": [{k: v for k, v in r.items() if k != "_content"} | {"_content_head": r["_content"][:300]} for r in out if title_matches(r["title"])]})
    return out


def fetch_unknown(company):
    """ats: unknown -- placeholder for a company whose job-board system hasn't been identified yet.
    Returns no jobs; in debug mode it records the careers page's scripts/iframes/links so the
    board behind it can be found."""
    if DEBUG and company.get("url"):
        page = wd_get(company["url"], as_json=False)
        debug_dump(company, {
            "scripts": re.findall(r'<script[^>]+src="([^"]+)"', page)[:40],
            "iframes": re.findall(r'<iframe[^>]+src="([^"]+)"', page)[:10],
            "ats_mentions": sorted(set(re.findall(r'https?://[^"\' <>]*(?:greenhouse|lever\.co|ashbyhq|myworkdayjobs|smartrecruiters|icims|jobvite|bamboohr|rippling|workable|applytojob|phenom|eightfold|successfactors|taleo|ultipro|paylocity|paycom|adp|recruitee|teamtailor|breezy|jazz|comeet|pinpoint|dover|wellfound|gem\.com)[^"\' <>]*', page, re.I)))[:30],
            "data_attrs": re.findall(r'(data-[a-z\-]*(?:board|job|career|token|company)[a-z\-]*="[^"]+")', page, re.I)[:20],
            "fetch_calls": re.findall(r'(?:fetch|axios\.get|\$\.getJSON|XMLHttpRequest)\(["\']([^"\']+)', page)[:20],
            "head": page[:800],
        })
    return []


def fetch_rippling(company):
    """Rippling ATS boards (https://ats.rippling.com/<board>/jobs) via Rippling's public board API."""
    board = company["board"]
    base = f"https://api.rippling.com/platform/api/ats/v1/board/{board}"
    data = wd_get(f"{base}/jobs")
    items = data if isinstance(data, list) else (data.get("items") or data.get("jobs") or data.get("results") or [])
    out, first_detail = [], None
    for j in items:
        title = j.get("name") or j.get("title") or ""
        wl = j.get("workLocation") or j.get("location") or {}
        loc = (wl.get("label") or wl.get("name") or ", ".join(x for x in (wl.get("city"), wl.get("state"), wl.get("country")) if x)) if isinstance(wl, dict) else str(wl or "")
        locs = j.get("workLocations") or []
        extra = "; ".join((x.get("label") or x.get("name") or "") for x in locs if isinstance(x, dict) and (x.get("label") or x.get("name")))
        if not loc and extra:
            loc = extra
        content, salary, published = "", None, j.get("createdAt") or j.get("publishedAt") or j.get("postedAt")
        jid = j.get("uuid") or j.get("id")
        url = j.get("url") or f"https://ats.rippling.com/{board}/jobs/{jid}"
        if title_matches(title):
            try:
                try:
                    d = wd_get(f"{base}/jobs/{jid}")
                except Exception:                       # no detail endpoint: read the public job page instead
                    page = wd_get(url, as_json=False)
                    m = re.search(r"<main[^>]*>(.*?)</main>", page, re.S)
                    d = {"description": (m.group(1) if m else page)}
                if first_detail is None:
                    first_detail = {k: (v if k != "description" else str(v)[:300]) for k, v in d.items()} if isinstance(d, dict) else d
                if isinstance(d, dict):
                    content = strip_html(d.get("description") or d.get("descriptionHtml") or d.get("content") or "")
                    published = d.get("createdAt") or d.get("publishedAt") or d.get("postedAt") or published
                    comp = d.get("compensation") or d.get("salary") or {}
                    if isinstance(comp, dict) and comp.get("min") and comp.get("max"):
                        salary = {"min": int(float(comp["min"])), "max": int(float(comp["max"])), "currency": comp.get("currency", "USD"), "source": "posting"}
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {jid}: {e}")
            if salary is None:
                salary = salary_from_text(content)
        if isinstance(published, (int, float)):
            published = datetime.fromtimestamp(published / (1000 if published > 1e11 else 1), tz=timezone.utc).isoformat()
        dept = j.get("department")
        dept = dept.get("name", "") if isinstance(dept, dict) else (dept or "")
        wt = j.get("employmentType") or ""
        out.append({
            "job_id": str(jid), "req_id": j.get("requisitionId") or None, "title": title, "location": loc,
            "location_detail": extra if extra != loc else "", "department": dept, "published_at": published, "updated_at": None,
            "url": url, "salary": salary,
            "_meta_text": f"type: {wt} " + " ".join(f"{k}: {v}" for k, v in j.items() if isinstance(v, str) and k.lower() in ("workplacetype", "locationtype", "remote")),
            "_content": content,
        })
    debug_dump(company, {"count": len(items), "top_type": type(data).__name__, "top_keys": list(data.keys()) if isinstance(data, dict) else None,
                         "first_items": items[:2], "first_detail": first_detail,
                         "kept_rows": [{k: v for k, v in r.items() if k != "_content"} | {"_content_head": r["_content"][:300]} for r in out if title_matches(r["title"])]})
    return out


def fetch_bamboohr(company):
    """BambooHR career sites (https://<token>.bamboohr.com/careers) via their JSON list/detail endpoints."""
    token = company["board"]
    base = f"https://{token}.bamboohr.com/careers"
    data = wd_get(f"{base}/list")
    items = (data.get("result") or []) if isinstance(data, dict) else (data or [])
    out, first_item, first_detail = [], None, None
    for j in items:
        if first_item is None:
            first_item = j
        title = j.get("jobOpeningName") or j.get("title") or ""
        loc = j.get("location") or {}
        loc_name = ", ".join(x for x in (loc.get("city"), loc.get("state"), loc.get("country") if isinstance(loc, dict) else None) if x) if isinstance(loc, dict) else str(loc or "")
        ats = j.get("atsLocation") if isinstance(j.get("atsLocation"), dict) else {}
        for part in (ats.get("city"), ats.get("state") or ats.get("province"), ats.get("country")):
            if part and part.lower() not in loc_name.lower():
                loc_name = f"{loc_name}, {part}" if loc_name else part
        if not loc_name and isinstance(j.get("locationLabel"), str):
            loc_name = j["locationLabel"]
        remote = bool(j.get("isRemote"))
        if remote:
            loc_name = f"Remote - {loc_name}" if loc_name else "Remote"
        jid = str(j.get("id"))
        url = f"{base}/{jid}"
        content, published, salary = "", j.get("datePosted") or None, None
        if title_matches(title):
            try:
                d = wd_get(f"{base}/{jid}/detail")
                jo = ((d.get("result") or {}).get("jobOpening") or {}) if isinstance(d, dict) else {}
                if first_detail is None:
                    first_detail = {k: (str(v)[:200] if k == "description" else v) for k, v in jo.items()}
                content = strip_html(jo.get("description") or "")
                published = jo.get("datePosted") or published
                comp = jo.get("compensation") or ""
                if isinstance(comp, str) and comp:
                    salary = salary_from_text(comp)
                if salary is None:
                    salary = salary_from_text(content)
                if not loc_name and isinstance(jo.get("location"), dict):
                    lo = jo["location"]; loc_name = ", ".join(x for x in (lo.get("city"), lo.get("state"), lo.get("country")) if x)
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {jid}: {e}")
        out.append({
            "job_id": jid, "req_id": None, "title": title, "location": loc_name, "location_detail": "",
            "department": j.get("departmentLabel") or "", "published_at": published, "updated_at": None,
            "url": url, "salary": salary, "_meta_text": ("remote " if remote else "") + f"type: {j.get('employmentStatusLabel', '')}",
            "_content": content,
        })
    debug_dump(company, {"count": len(items), "first_item": first_item, "first_detail": first_detail,
                         "kept_rows": [{k: v for k, v in r.items() if k != "_content"} | {"_content_head": r["_content"][:300]} for r in out if title_matches(r["title"])]})
    return out


def fetch_oracle(company):
    """Oracle Recruiting Cloud (Candidate Experience) sites, e.g. https://apply.ford.com/en/sites/CX_1/...
    board = "<host>/<siteNumber>", e.g. "apply.ford.com/CX_1".  Uses the public CE REST API with a
    keyword search for "product" (these boards are large), then the usual title filter."""
    host, site = company["board"].split("/", 1)
    api = f"https://{host}/hcmRestApi/resources/latest"
    reqs, offset, total, first = [], 0, None, None
    while True:
        finder = f'findReqs;siteNumber={site},keyword="product",limit=25,offset={offset},sortBy=POSTING_DATES_DESC'
        page = fetch_json(f"{api}/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations"
                          f"&finder={urllib.parse.quote(finder, safe=';=,')}", timeout=45)
        it = (page.get("items") or [{}])[0]
        items = it.get("requisitionList") or []
        if first is None:
            first = {"keys": list(it.keys()), "total": it.get("TotalJobsCount"), "sample": items[:2]}
        total = int(it.get("TotalJobsCount") or 0)
        reqs.extend(items)
        offset += len(items)
        if not items or offset >= total or offset >= 2000:
            break
    out = []
    for j in reqs:
        title = j.get("Title") or ""
        rid = str(j.get("Id") or "")
        sec = [x.get("Name") for x in (j.get("secondaryLocations") or []) if x.get("Name")]
        content, meta = strip_html(j.get("ShortDescriptionStr") or ""), f"workplace: {j.get('WorkplaceType') or ''}"
        if title_matches(title):
            try:
                byid = 'ById;Id="' + rid + '",siteNumber=' + site
                d = fetch_json(f"{api}/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
                               f"&finder={urllib.parse.quote(byid, safe=';=,')}", timeout=45)
                dj = (d.get("items") or [{}])[0]
                content = strip_html(" ".join(dj.get(k) or "" for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                                                         "ExternalQualificationsStr", "CorporateDescriptionStr")))
                meta = f"workplace: {dj.get('WorkplaceType') or j.get('WorkplaceType') or ''} {dj.get('JobSchedule') or ''}"
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {rid}: {e}")
        out.append({
            "job_id": rid,
            "req_id": rid or None,
            "title": title,
            "location": j.get("PrimaryLocation") or "",
            "location_detail": "; ".join(sec),
            "department": j.get("JobFamily") or j.get("Organization") or "",
            "published_at": j.get("PostedDate"),
            "updated_at": None,
            "url": (company.get("link") or f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{{id}}").replace("{id}", rid),
            "salary": salary_from_text(content) if content else None,
            "_meta_text": meta,
            "_content": content,
        })
    debug_dump(company, {"first_page": first, "scanned": len(reqs), "kept": len([o for o in out if title_matches(o["title"])])})
    return out


def fetch_talentbrew(company):
    """Radancy / TalentBrew career sites (URLs like https://<host>/<lang>/search-jobs), e.g. careers.ford.com.
    board = "<host>/<lang>", e.g. "www.careers.ford.com/en", or just "<host>" when the site has no language segment.  The search page has a JSON endpoint that
    returns the result list as HTML; each job page carries schema.org JobPosting data for the details."""
    host, _, lang = company["board"].partition("/")      # lang is optional: jobs.intuit.com has no /en/ segment
    base = f"https://{host}"
    root = f"{base}/{lang}" if lang else base
    hdr = {"User-Agent": _BROWSER_UA, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json, text/javascript, */*"}
    seen, rows, first, page, pages = set(), [], None, 1, 1
    while page <= min(pages, 30):
        q = urllib.parse.urlencode({"ActiveFacetID": 0, "CurrentPage": page, "RecordsPerPage": 100, "Distance": 50,
                                    "RadiusUnitType": 0, "Keywords": "product", "Location": "", "ShowRadius": "False",
                                    "IsPagination": "False" if page == 1 else "True", "CustomFacetName": "", "FacetTerm": "",
                                    "FacetType": 0, "SearchResultsModuleName": "Search Results",
                                    "SearchFiltersModuleName": "Search Filters", "SortCriteria": 0, "SortDirection": 0,
                                    "SearchType": 5, "ResultsType": 0})
        d = fetch_json(f"{root}/search-jobs/results?{q}", timeout=45, headers=hdr)
        h = d.get("results") or ""
        if first is None:
            first = {"keys": list(d.keys()), "html_head": h[:1500]}
        m = re.search(r'data-total-pages="(\d+)"', h)
        pages = int(m.group(1)) if m else 1
        found = 0
        for li in re.split(r"<li\b", h)[1:]:
            a = re.search(r'href="([^"]*/job/[^"]+?/(\d+))"', li)
            if not a or a.group(2) in seen:
                continue
            seen.add(a.group(2)); found += 1
            title = re.search(r"<h2[^>]*>(.*?)</h2>", li, re.S) or re.search(r'class="[^"]*job-title[^"]*"[^>]*>(.*?)<', li, re.S)
            loc = re.search(r'class="[^"]*job-location[^"]*"[^>]*>(.*?)</span>', li, re.S)
            posted = re.search(r'class="[^"]*job-date-posted[^"]*"[^>]*>(.*?)</span>', li, re.S)
            clean = lambda x: re.sub(r"\s+", " ", strip_html(x.group(1))).strip() if x else ""
            href = a.group(1)
            rows.append({"id": a.group(2), "url": href if href.startswith("http") else base + href,
                         "title": clean(title), "location": clean(loc), "posted": clean(posted)})
        if not found:
            break
        page += 1
    out = []
    for r in rows:
        content, meta, salary, posted, loc = "", "", None, None, r["location"]
        if r["posted"]:
            for fmt in ("%m/%d/%Y", "%b. %d, %Y", "%b %d, %Y", "%d/%m/%Y"):
                try: posted = datetime.strptime(r["posted"], fmt).replace(tzinfo=timezone.utc).isoformat(); break
                except ValueError: pass
        if title_matches(r["title"]):
            try:
                page_html, _ = fetch_text(r["url"], timeout=45, headers={"User-Agent": _BROWSER_UA})
                for blob in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page_html, re.S):
                    try: jp = json.loads(blob)
                    except ValueError: continue
                    jp = next((x for x in (jp if isinstance(jp, list) else [jp]) if isinstance(x, dict) and x.get("@type") == "JobPosting"), None)
                    if not jp: continue
                    content = strip_html(jp.get("description") or "")
                    posted = jp.get("datePosted") or posted
                    meta = f"workplace: {jp.get('jobLocationType') or ''} {jp.get('employmentType') or ''}"
                    locs = jp.get("jobLocation") or []
                    for L in (locs if isinstance(locs, list) else [locs]):
                        ad = (L or {}).get("address") or {}
                        c = (ad.get("addressCountry") or {})
                        c = c.get("name") if isinstance(c, dict) else c
                        full = ", ".join(x for x in (ad.get("addressLocality"), ad.get("addressRegion"), c) if x)
                        if full: loc = full if not loc or loc == r["location"] else loc + "; " + full
                    bs = (jp.get("baseSalary") or {}).get("value") or {}
                    if isinstance(bs, dict) and bs.get("minValue") and bs.get("maxValue") and str(bs.get("unitText", "YEAR")).upper() == "YEAR":
                        salary = {"min": float(bs["minValue"]), "max": float(bs["maxValue"]), "currency": (jp.get("baseSalary") or {}).get("currency") or "USD", "source": "posting"}
                    break
                if not content:
                    m = re.search(r'class="[^"]*ats-description[^"]*"[^>]*>(.*?)</section>', page_html, re.S)
                    content = strip_html(m.group(1)) if m else ""
                if not salary and not salary_from_text(content):
                    # some sites (e.g. Kaiser) show pay in a separate block, not in the description
                    body = re.sub(r"<(script|style)\b.*?</\1>", " ", page_html, flags=re.S | re.I)
                    salary = salary_from_text(strip_html(body))
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {r['id']}: {e}")
        out.append({
            "job_id": r["id"], "req_id": None, "title": r["title"], "location": loc or r["location"],
            "location_detail": r["location"] if loc and loc != r["location"] else "",
            "department": "", "published_at": posted, "updated_at": None, "url": r["url"],
            "salary": salary or (salary_from_text(content) if content else None),
            "_meta_text": meta, "_content": content,
        })
    debug_dump(company, {"first_page": first, "pages": pages, "scanned": len(rows),
                         "kept_rows": [{k: v for k, v in o.items() if k != "_content"} for o in out if title_matches(o["title"])][:10]})
    return out


def fetch_paradox(company):
    """Paradox career sites (careers.<company>.com/jobs, assets from cdn.sites.paradox.ai), e.g. careers.hitachi.com.
    board = "<host>".  Optional "sources": comma-separated substrings of the feed's companyName / brandName to keep
    (careers.hitachi.com mixes Hitachi's Workday board with GlobalLogic's own system)."""
    host = company["board"]
    keep = [x.strip().lower() for x in company.get("sources", "").split(",") if x.strip()]
    rows, seen, page, total, first = [], set(), 1, None, None
    while True:
        q = urllib.parse.urlencode({"radius": 25, "keyword": " ".join(TITLE_KEYWORDS), "page_number": page, "enable_kilometers": "false"})
        req = urllib.request.Request(f"https://{host}/api/get-jobs?{q}", method="POST",
                                     data=json.dumps({"disable_switch_search_mode": False, "site_available_languages": ["en", "en-us"]}).encode(),
                                     headers={"User-Agent": _BROWSER_UA, "Content-Type": "application/json", "Accept": "application/json",
                                              "Referer": f"https://{host}/jobs?keyword=product&page_number={page}"})
        d = _retry(lambda: json.loads(urllib.request.urlopen(req, timeout=45).read().decode("utf-8")))
        jobs = d.get("jobs") or []
        total = d.get("totalJob") if total is None else total
        if first is None:
            first = {"totalJob": total, "sample": [{k: j.get(k) for k in ("title", "reference", "companyName", "brandName")} for j in jobs[:5]]}
        new = [j for j in jobs if j.get("uniqueID") not in seen]
        for j in new:
            seen.add(j.get("uniqueID"))
        rows.extend(new)
        page += 1
        if not new or len(seen) >= int(total or 0) or page > 300:
            break
    out = []
    for j in rows:
        src = f"{j.get('companyName') or ''} {j.get('brandName') or ''}".lower()
        if keep and not any(k in src for k in keep):
            continue
        locs = j.get("locations") or []
        loc = "; ".join(x.get("locationText") or ", ".join(y for y in (x.get("city"), x.get("state"), x.get("country")) if y) for x in locs)
        countries = {x.get("country") for x in locs if x.get("country")}
        if countries and not any(c in loc for c in countries):
            loc = f"{loc}, {'; '.join(sorted(countries))}" if loc else "; ".join(sorted(countries))
        cf = {c.get("cfKey"): c.get("value") for c in (j.get("customFields") or [])}
        content = strip_html(j.get("description") or "")
        ref = j.get("reference") or j.get("requisitionID") or j.get("uniqueID")
        out.append({
            "job_id": ref, "req_id": ref, "title": j.get("title") or "",
            "location": loc, "location_detail": "",
            "department": cf.get("cf_legal_name") or j.get("brandName") or "",
            "published_at": j.get("postedDate") or j.get("datePosted") or None, "updated_at": None,
            "url": f"https://{host}/{(j.get('originalURL') or '').lstrip('/')}" if j.get("originalURL") else j.get("applyURL"),
            "salary": salary_from_text(content),
            "_meta_text": f"workplace: {cf.get('cf_remote_type') or ''} {'remote' if j.get('isRemote') else ''}",
            "_content": content,
        })
    debug_dump(company, {"first_page": first, "scanned": len(rows), "kept_sources": len(out),
                         "sources_seen": sorted({f"{j.get('companyName')} | {j.get('brandName')}" for j in rows})[:30]})
    return out


def fetch_globallogic(company):
    """GlobalLogic's own job search (www.globallogic.com/career-search-page/), which robots.txt allows.
    Results are server-rendered cards: <a class="job_box" href=".../careers/<slug>-irc123/"> with
    <span class="job_location"> parts, <span class="job_tag"> work model and an <h4> title ending in the IRC id."""
    base = "https://www.globallogic.com"
    hdr = {"User-Agent": "job-watch/1.0 (+github)"}
    rows, seen, page, first = [], set(), 1, None
    while page <= 60:
        url = f"{base}/career-search-page/" + (f"page/{page}/" if page > 1 else "") + "?keywords=" + urllib.parse.quote(" ".join(TITLE_KEYWORDS))
        h, _ = fetch_text(url, timeout=45, headers=hdr)
        cards = re.findall(r'<a href="(https://www\.globallogic\.com/careers/[^"]+)" class="job_box">(.*?)</a>', h, re.S)
        if first is None:
            first = {"cards": len(cards), "pages": sorted(set(re.findall(r"career-search-page/page/(\d+)/", h)), key=int)[-3:]}
        new = 0
        for href, body in cards:
            if href in seen:
                continue
            seen.add(href); new += 1
            t = re.search(r"<h4>(.*?)</h4>", body, re.S)
            title = re.sub(r"\s+", " ", strip_html(t.group(1))).strip() if t else ""
            m = re.search(r"\s*\b(IRC\d+)\s*$", title, re.I)
            irc = m.group(1).upper() if m else (re.search(r"(irc\d+)", href) or [None, href])[1].upper()
            title = title[:m.start()].strip() if m else title
            locs = [strip_html(x).strip() for x in re.findall(r'<span class="job_location">(.*?)</span>', body, re.S)]
            tags = [strip_html(x).strip() for x in re.findall(r'<span class="job_tag">(.*?)</span>', body, re.S)]
            rows.append({"irc": irc, "url": href, "title": title, "locs": [x for x in locs if x], "tags": tags})
        if not new:
            break
        page += 1
    out = []
    for r in rows:
        locs, content = r["locs"], ""
        # cards list cities then the country, e.g. ["San Jose CA", "United States"]
        location = ", ".join(locs[:-1]) + (", " if len(locs) > 1 else "") + (locs[-1] if locs else "")
        if title_matches(r["title"]):
            try:
                page_html, _ = fetch_text(r["url"], timeout=45, headers=hdr)
                m = re.search(r'<div class="(?:job_description|job-description|single_job_content|content_area)[^"]*"[^>]*>(.*?)</section>', page_html, re.S) \
                    or re.search(r"<main[^>]*>(.*?)</main>", page_html, re.S)
                content = strip_html(m.group(1)) if m else ""
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {r['irc']}: {e}")
        out.append({
            "job_id": r["irc"], "req_id": r["irc"], "title": r["title"],
            "location": location, "location_detail": "",
            "department": "", "published_at": None, "updated_at": None, "url": r["url"],
            "salary": salary_from_text(content) if content else None,
            "_meta_text": "workplace: " + " ".join(r["tags"]),
            "_content": content,
        })
    debug_dump(company, {"first_page": first, "pages_read": page, "scanned": len(rows),
                         "kept": [{k: v for k, v in o.items() if k != "_content"} for o in out if title_matches(o["title"])][:15]})
    return out


def fetch_jibe(company):
    """iCIMS / Jibe career sites (https://<host>/careers-home/jobs) via the site's /api/jobs JSON endpoint.
    board = "<host>", e.g. "careers.rivian.com" """
    host = company["board"]
    base = f"https://{host}/api/jobs"
    items, page, first = [], 1, None
    while True:
        data = wd_get(f"{base}?page={page}&limit=100&sortBy=relevance&descending=false&internal=false&keywords={urllib.parse.quote(' '.join(TITLE_KEYWORDS))}")
        if first is None:
            first = {"keys": list(data.keys()) if isinstance(data, dict) else type(data).__name__, "totalCount": data.get("totalCount") if isinstance(data, dict) else None,
                     "sample": (data.get("jobs") or [None])[0] if isinstance(data, dict) else None}
        jobs = (data.get("jobs") or []) if isinstance(data, dict) else []
        items.extend(jobs)
        total = int((data.get("totalCount") or 0) if isinstance(data, dict) else 0)
        if not jobs or len(items) >= total or page > 60:
            break
        page += 1
    out = []
    for w in items:
        j = w.get("data") if isinstance(w, dict) and isinstance(w.get("data"), dict) else w
        title = j.get("title", "") or ""
        # Prefer the structured city/state/country (location_name can be a bare site name like "Olathe").
        loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x) or j.get("full_location") or j.get("location_name")
        content = strip_html(j.get("description") or "")
        meta = " ".join(f"{k}: {v}" for k, v in j.items() if isinstance(v, str) and k.lower() in ("category", "employment_type", "remote", "workplace_type", "work_location_type", "location_type"))
        for tg in ("tags6", "tags5", "tags4"):      # Jibe sites often carry On-site / Hybrid / Remote in a tags list
            vals = [str(x) for x in (j.get(tg) or []) if re.search(r"on-?site|hybrid|remote", str(x), re.I)]
            if vals:
                meta += " workplacetype: " + " ".join(vals).lower() + (" remote" if any(re.search(r"remote", v, re.I) for v in vals) else "")
        posted = j.get("posted_date") or j.get("create_date") or j.get("update_date") or None
        out.append({
            "job_id": str(j.get("req_id") or j.get("id") or j.get("slug")),
            "req_id": j.get("req_id") or None,
            "title": title, "location": loc or "", "location_detail": "",
            "department": ", ".join(x.strip() for x in (j.get("category") if isinstance(j.get("category"), list) else [j.get("category") or j.get("department") or ""]) if x),
            "published_at": posted, "updated_at": j.get("update_date"),
            "url": ((j.get("meta_data") or {}).get("canonical_url") or f"https://{host}/careers-home/jobs/{j.get('req_id') or j.get('slug')}?lang=en-us"),
            "salary": salary_from_text(content),
            "_meta_text": meta, "_content": content,
        })
    debug_dump(company, {"first": first, "count": len(items),
                         "kept_rows": [{k: v for k, v in r.items() if k != "_content"} | {"_content_head": r["_content"][:300]} for r in out if title_matches(r["title"])][:8]})
    return out


def fetch_workable(company):
    """Workable career pages (https://apply.workable.com/<token>/) via Workable's public jobs API,
    falling back to the older widget endpoint if the v3 list call fails."""
    acct = company["board"]
    items, source = [], "v3"
    try:
        body, seen = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}, 0
        while True:
            data = fetch_json_post(f"https://apply.workable.com/api/v3/accounts/{acct}/jobs", body)
            page = data.get("results") or []
            items += page
            nxt = data.get("nextPage")
            seen += 1
            if not nxt or not page or seen > 50:
                break
            body = {"token": nxt}
    except Exception as e:          # noqa: BLE001
        log(f"[{company['name']}] v3 list failed ({e}); trying widget API")
        source = "widget"
        data = wd_get(f"https://apply.workable.com/api/v1/widget/accounts/{acct}?details=true")
        items = data.get("jobs") or []
    out, first_detail = [], None
    for j in items:
        title = j.get("title") or ""
        sc = j.get("shortcode") or j.get("id")
        if source == "v3":
            locs = j.get("locations") or ([j["location"]] if isinstance(j.get("location"), dict) else [])
            names = [", ".join(x for x in (l.get("city"), l.get("region"), l.get("country")) if x) for l in locs if isinstance(l, dict)]
            names = [n for n in names if n]
            loc, extra = (names[0] if names else ""), "; ".join(names[1:])
            workplace = j.get("workplace") or ""
            remote = bool(j.get("remote")) or workplace == "remote"
            published = j.get("published") or j.get("created")
            dept = j.get("department")
            dept = ", ".join(dept) if isinstance(dept, list) else (dept or "")
            jtype = j.get("type") or ""
        else:
            loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
            extra = "; ".join(", ".join(x for x in (l.get("city"), l.get("region"), l.get("country")) if x)
                              for l in (j.get("locations") or [])[1:] if isinstance(l, dict))
            remote = bool(j.get("telecommuting"))
            workplace = "remote" if remote else ""
            published = j.get("published_on") or j.get("created_at")
            dept = j.get("department") or ""
            jtype = j.get("employment_type") or ""
        if remote and "remote" not in loc.lower():
            loc = f"Remote - {loc}" if loc else "Remote"
        url = j.get("url") or j.get("shortlink") or f"https://apply.workable.com/{acct}/j/{sc}/"
        content, salary = strip_html(j.get("description") or ""), None
        if title_matches(title):
            try:
                d = wd_get(f"https://apply.workable.com/api/v2/accounts/{acct}/jobs/{sc}")
                if first_detail is None and isinstance(d, dict):
                    first_detail = {k: (str(v)[:300] if isinstance(v, str) else v) for k, v in d.items()}
                if isinstance(d, dict):
                    content = strip_html(" ".join(str(d.get(k) or "") for k in ("description", "requirements", "benefits"))) or content
                    published = d.get("published") or published
                    sal = d.get("salary") if isinstance(d.get("salary"), dict) else {}
                    lo, hi = sal.get("salary_from") or sal.get("min"), sal.get("salary_to") or sal.get("max")
                    if lo and hi:
                        salary = {"min": int(float(lo)), "max": int(float(hi)), "currency": sal.get("salary_currency") or sal.get("currency") or "USD", "source": "posting"}
            except Exception as e:          # noqa: BLE001
                log(f"[{company['name']}] detail fetch failed for {sc}: {e}")
            if salary is None:
                salary = salary_from_text(content)
        out.append({
            "job_id": str(sc), "req_id": j.get("code") or None, "title": title, "location": loc,
            "location_detail": extra, "department": dept, "published_at": published, "updated_at": None,
            "url": url, "salary": salary, "_meta_text": f"workplacetype: {workplace} type: {jtype}" + (" remote" if remote else ""),
            "_content": content,
        })
    debug_dump(company, {"source": source, "count": len(items), "first_items": items[:2], "first_detail": first_detail,
                         "kept_rows": [{k: v for k, v in r.items() if k != "_content"} | {"_content_head": r["_content"][:300]} for r in out if title_matches(r["title"])]})
    return out


def _avature_text(html):
    html = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    m = re.search(r'<main\b.*?</main>', html, re.S | re.I)
    return strip_html(m.group(0) if m else html)


def fetch_avature(company):
    """Avature career sites (e.g. https://jobs.siemens.com/en_US/externaljobs).
    board = "<host>/<locale>/<portal>".  The search page is server-rendered HTML, 6 results per page (paged with
    folderOffset).  Avature's keyword search ANDs words and also matches location fields, so `keyword` can narrow
    it to the US (Siemens: "product United States").  Each matching posting is opened for its description."""
    root = "https://" + company["board"].strip("/")
    def get(u):
        def go():
            req = urllib.request.Request(u, headers=_WD_HEADERS)
            with _WD_OPENER.open(req, timeout=60) as r:
                return r.read().decode("utf-8", "replace")
        return _retry(go)
    span = lambda cls, t: (lambda m: html.unescape(m.group(1)).strip() if m else "")(re.search(rf'class="list-item-{cls}">([^<]*)<', t))
    kw = company.get("keyword") or "product"
    rows, seen, offset, pages, total = [], set(), 0, 0, None
    while pages < 250:
        h = get(f"{root}/SearchJobs/?{urllib.parse.urlencode({'search': kw, 'folderOffset': offset})}")
        if total is None:
            m = re.search(r"of\s*([\d,]+)\+?\s*results", h)
            total = int(m.group(1).replace(",", "")) if m else None
        tiles = re.split(r'<article class="article article--result', h)[1:]
        new = 0
        for t in tiles:
            m = re.search(r'<a class="link" href="([^"]+/JobDetail/[^"]+)"[^>]*>\s*(.*?)\s*</a>', t, re.S)
            if not m:
                continue
            url, title = html.unescape(m.group(1)), html.unescape(strip_html(m.group(2))).strip()
            jid = span("jobId", t).replace("Job ID:", "").strip() or url.rstrip("/").split("/")[-1]
            if jid in seen:
                continue
            seen.add(jid); new += 1
            loc = ", ".join(x for x in (span("jobCity", t), span("jobState", t), span("jobCountry", t)) if x)
            rows.append({"job_id": jid, "req_id": jid, "title": title, "location": loc, "location_detail": "",
                         "department": "", "published_at": None, "updated_at": None, "url": url, "salary": None,
                         "_meta_text": "", "_content": ""})
        pages += 1
        offset += 6
        if not tiles or not new or (total and offset >= total):
            break
    first = None
    for r in rows:
        if not title_matches(r["title"]):
            continue
        if r["location"] and not re.search(r"United States|\bUSA?\b", r["location"]):
            continue
        try:
            d = get(r["url"])
            body = re.sub(r"<(script|style)\b.*?</\1>", " ", d, flags=re.S | re.I)
            fields = {strip_html(k).strip().rstrip(":"): strip_html(v).strip()
                      for k, v in re.findall(r'<span class="article__content__view__field__label[^"]*">(.*?)</span>\s*<span class="article__content__view__field__value[^"]*">(.*?)</span>', body, re.S)}
            r["_content"] = strip_html(body)[:30000]
            if not r["location"]:
                r["location"] = fields.get("Location") or fields.get("Locations") or ("United States" if re.search(r"United States", r["_content"]) else "")
            wm = fields.get("Work mode") or ""
            r["_meta_text"] = f"workplacetype: {wm}" + (" remote" if re.search(r"remote", wm, re.I) else "")
            r["published_at"] = fields.get("Posted") or fields.get("Posting date") or None
            r["salary"] = salary_from_text(r["_content"])
            if first is None:
                first = {"fields": fields, "text": r["_content"][:800]}
        except Exception as e:          # noqa: BLE001
            log(f"[{company['name']}] detail fetch failed for {r['job_id']}: {e}")
    debug_dump(company, {"total": total, "pages": pages, "rows": len(rows), "first_detail": first,
                         "kept": [{k: v for k, v in r.items() if k != "_content"} for r in rows if title_matches(r["title"])][:80]})
    return rows


def fetch_eightfold(company):
    """Eightfold "PCSX" career sites (e.g. https://careers.deere.com/careers).
    board = careers host; domain = the site's Eightfold domain (from robots.txt's sitemap line, e.g. johndeere.com).
    Searches US postings for `keyword` (default "product"), 10 per page, then reads each matching posting's description."""
    host, dom = company["board"].strip("/"), company.get("domain") or company["board"]
    base = f"https://{host}/api/pcsx"
    def get(u):
        def go():
            req = urllib.request.Request(u, headers={"User-Agent": _BROWSER_UA, "Accept": "application/json", "Referer": f"https://{host}/careers"})
            with _WD_OPENER.open(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        return _retry(go)
    q = urllib.parse.quote(company.get("keyword") or "product")
    rows, seen, start, total = [], set(), 0, None
    while start < 2000:
        d = get(f"{base}/search?domain={dom}&query={q}&location=United%20States&start={start}&sort_by=timestamp")
        data = d.get("data") or {}
        pos = data.get("positions") or []
        total = data.get("count") if total is None else total
        for p in pos:
            pid = str(p.get("id"))
            if pid in seen:
                continue
            seen.add(pid)
            locs = p.get("standardizedLocations") or p.get("locations") or []
            wl = (p.get("workLocationOption") or "").lower()
            rows.append({"job_id": pid, "req_id": p.get("displayJobId") or p.get("atsJobId"), "title": p.get("name") or "",
                         "location": locs[0] if locs else "", "location_detail": "; ".join(locs[1:]),
                         "department": p.get("department") or "",
                         "published_at": datetime.fromtimestamp(p["postedTs"], timezone.utc).isoformat() if p.get("postedTs") else None,
                         "updated_at": None, "url": f"https://{host}{p.get('positionUrl') or '/careers/job/' + pid}", "salary": None,
                         "_meta_text": f"workplacetype: {wl}" + (" remote" if wl == "remote" else ""), "_content": ""})
        if not pos:
            break
        start += len(pos)
        if total and start >= total:
            break
    for r in rows:
        if not title_matches(r["title"]):
            continue
        try:
            dd = get(f"{base}/position_details?position_id={r['job_id']}&domain={dom}&hl=en")
            dd = dd.get("data") or dd
            r["_content"] = strip_html(dd.get("jobDescription") or "")
            r["salary"] = salary_from_text(r["_content"])
            if dd.get("publicUrl"):
                r["url"] = dd["publicUrl"]
        except Exception as e:      # noqa: BLE001
            log(f"[{company['name']}] detail fetch failed for {r['job_id']}: {e}")
    debug_dump(company, {"total": total, "rows": len(rows),
                         "kept": [{k: v for k, v in r.items() if k != "_content"} for r in rows if title_matches(r["title"])][:40]})
    return rows


def fetch_bendingspoons(company):
    """Bending Spoons' own careers site (https://jobs.bendingspoons.com): the full job list is embedded in the page's
    __NEXT_DATA__ (props.pageProps.list); each posting lives at /positions/<id>."""
    host = "https://jobs.bendingspoons.com"
    req = urllib.request.Request(host + "/", headers=_WD_HEADERS)
    with _WD_OPENER.open(req, timeout=60) as r:
        h = r.read().decode("utf-8", "replace")
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
    lst = (json.loads(m.group(1)).get("props", {}).get("pageProps", {}).get("list") or []) if m else []
    def place(o):       # {"title": "New York (NY)", "country": {"name": "United States"}} -> "New York, NY, United States"
        t = o.get("title") or ""
        mm = re.match(r"\s*(.*?)\s*\(([^)]+)\)\s*$", t)
        city, region = (mm.group(1), mm.group(2)) if mm else (t, "")
        cn = (o.get("country") or {}).get("name") or ""
        if region and region.lower() in (cn.lower(), "uk"):
            region = ""
        return ", ".join(x for x in (city, region, cn) if x)
    out = []
    for it in lst:
        if it.get("isEvent") or (it.get("status") or "active") != "active":
            continue
        locs = [place(o) for o in it.get("officeLocations") or [] if isinstance(o, dict)]
        us_remote = any((c or {}).get("isoCode") == "US" for c in it.get("additionalRemoteWorkCountries") or [])
        us_locs = [l for l in locs if l.endswith("United States")]
        loc = ("Remote - United States" if us_remote else "") or (us_locs[0] if us_locs else (locs[0] if locs else ""))
        content = strip_html(" ".join(str(it.get(k) or "") for k in ("highLevelDescription", "responsibilities", "requirements", "sellingPoints")))
        out.append({"job_id": it["id"], "req_id": None, "title": (it.get("jobTitle") or "").strip(), "location": loc,
                    "location_detail": "; ".join(l for l in locs if l != loc), "department": ", ".join(x.strip() for x in it.get("typesOfWork") or []),
                    "published_at": None, "updated_at": None, "url": f"{host}/positions/{it['id']}", "salary": salary_from_text(content),
                    "_meta_text": "remote" if us_remote else "workplacetype: on-site", "_content": content})
    debug_dump(company, {"count": len(lst), "kept": [{k: v for k, v in r.items() if k != "_content"} for r in out if title_matches(r["title"])]})
    return out


def fetch_breezy(company):
    """Breezy HR boards (https://<board>.breezy.hr) via the board's public /json feed."""
    base = f"https://{company['board']}.breezy.hr"
    items = wd_get(f"{base}/json")
    out = []
    for j in items if isinstance(items, list) else []:
        l = j.get("location") or {}
        country = (l.get("country") or {}).get("name") if isinstance(l.get("country"), dict) else l.get("country")
        state = (l.get("state") or {}).get("name") if isinstance(l.get("state"), dict) else l.get("state")
        loc = ", ".join(x for x in (l.get("city"), state, country) if x) or l.get("name") or ""
        remote = bool(l.get("is_remote")) or "remote" in (l.get("name") or "").lower()
        if remote and "remote" not in loc.lower():
            loc = f"Remote - {loc}" if loc else "Remote"
        sal = j.get("salary") or ""
        out.append({"job_id": str(j.get("id") or j.get("friendly_id")), "req_id": None, "title": j.get("name") or "",
                    "location": loc, "location_detail": "; ".join(x.get("name", "") for x in (j.get("locations") or [])[1:] if isinstance(x, dict)),
                    "department": j.get("department") or "", "published_at": j.get("published_date"), "updated_at": None,
                    "url": j.get("url") or f"{base}/p/{j.get('friendly_id')}", "salary": salary_from_text(str(sal)) if sal else None,
                    "_meta_text": ("remote " if remote else "") + f"type: {(j.get('type') or {}).get('name') if isinstance(j.get('type'), dict) else j.get('type')}",
                    "_content": ""})
    debug_dump(company, {"count": len(out), "sample": (items or [None])[0] if isinstance(items, list) else items})
    return out


def _sf_location(loc):
    """SuccessFactors lists locations as "City, ST, CC[, postcode]" with a 2-letter country code, and codes such as
    IN (India), CA (Canada) or PR (Brazil's Parana) read as US states.  Returns (location with the country spelled
    out, True if the code is plainly not the US)."""
    parts = [x.strip() for x in loc.split(",") if x.strip()]
    while len(parts) > 1 and re.search(r"\d", parts[-1]):          # trailing postcode
        parts.pop()
    if len(parts) >= 3 and re.fullmatch(r"[A-Z]{2}", parts[-1]):
        cc = parts[-1]
        return ", ".join(parts[:-1] + [COUNTRY_NAMES.get(cc, cc)]), cc != "US"
    return ", ".join(parts), False


def _sf_unified_rows(base, page, company):
    """Newer SuccessFactors career sites (e.g. jobs.cmacgm-group.com) draw the result list in the browser, so the
    search page's HTML holds no job rows.  The list comes from POST /services/recruiting/v1/jobs instead, a page at
    a time.  Returns (rows, total).  Locations there end in a 3-letter country code ("Norfolk, VA, USA")."""
    m = re.search(r'<html[^>]*\blang="([A-Za-z]{2})-([A-Za-z]{2})"', page)
    locale = f"{m.group(1).lower()}_{m.group(2).upper()}" if m else "en_US"
    rows, seen, total, n = [], set(), None, 0
    kw = " ".join(TITLE_KEYWORDS)
    referer = f"{base}/search/?{urllib.parse.urlencode({'q': kw, 'locale': locale})}"
    hdr = {"User-Agent": _BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"}
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:                                                           # the service answers a visitor of the search page: same cookies, same Referer
        opener.open(urllib.request.Request(referer, headers={**hdr, "Accept": "text/html"}), timeout=45).read()
    except Exception as e:          # noqa: BLE001
        log(f"[{company['name']}] search page warm-up failed: {e}")
    def ask(n):
        body = {"locale": locale, "pageNumber": n, "sortBy": "", "keywords": kw, "location": "", "facetFilters": {},
                "brand": "", "skills": [], "categoryId": 0, "alertId": "", "rcmCandidateId": ""}
        req = urllib.request.Request(f"{base}/services/recruiting/v1/jobs", data=json.dumps(body).encode(), method="POST",
                                     headers={**hdr, "Accept": "application/json", "Content-Type": "application/json", "Referer": referer})
        with opener.open(req, timeout=45) as r:
            return json.loads(r.read().decode("utf-8"))
    while n < 200:
        data = _retry(lambda: ask(n), tries=3)
        if total is None:
            total = int(data.get("totalJobs") or 0)
        found = 0
        for item in data.get("jobSearchResult") or []:
            r = item.get("response") or {}
            jid = str(r.get("id") or "")
            if not jid or jid in seen:
                continue
            seen.add(jid); found += 1
            places = []
            for raw in r.get("jobLocationShort") or []:
                parts = [re.sub(r"\s+", " ", x).strip() for x in str(raw).split(",") if x.strip()]
                us = bool(parts) and parts[-1] in ("USA", "US")
                if us:
                    parts[-1] = "United States"
                places.append((us, ", ".join(parts)))
            places.sort(key=lambda x: not x[0])                    # a US location first when a role lists several
            start = str(r.get("unifiedStandardStart") or "")       # "09/03/2026": day/month order differs by site, so only
            d = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", start)     # trust it when one of the two numbers can't be a month
            posted = ""
            if d and int(d.group(1)) > 12 >= int(d.group(2)):
                posted = f"{d.group(3)}-{d.group(2)}-{d.group(1)}"
            elif d and int(d.group(2)) > 12 >= int(d.group(1)):
                posted = f"{d.group(3)}-{d.group(1)}-{d.group(2)}"
            slug = html.unescape(str(r.get("unifiedUrlTitle") or r.get("urlTitle") or "job"))
            rows.append({"id": jid, "url": f"{base}/job/{slug}/{jid}-{locale}",
                         "title": html.unescape(str(r.get("unifiedStandardTitle") or "")).strip(),
                         "location": places[0][1] if places else "", "foreign": bool(places) and not places[0][0], "posted": posted,
                         "department": " - ".join(str(x[0]) for x in (r.get("filter5"), r.get("filter1")) if x)})
        n += 1
        if not found or len(rows) >= total:
            break
    return rows, total


def fetch_successfactors(company):
    """SAP SuccessFactors career sites (classic "Recruiting Marketing" pages: https://<host>/search/?q=...,
    job pages at /job/<slug>/<id>/, category pages at /go/<name>/<id>/), e.g. jobs.exxonmobil.com.
    board = "<host>".  The keyword search is read as HTML, a page at a time; each matching US role's page is
    opened for the description, pay and posting date."""
    host = company["board"].strip("/")
    base = f"https://{host}"
    hdr = {"User-Agent": _BROWSER_UA, "Accept": "text/html,application/xhtml+xml"}
    clean = lambda x: re.sub(r"\s+", " ", strip_html(x or "")).strip()
    rows, seen, start, total, first, empty_ok = [], set(), 0, None, None, False
    while start <= 2000:
        q = urllib.parse.urlencode({"q": " ".join(TITLE_KEYWORDS), "sortColumn": "referencedate", "sortDirection": "desc", "startrow": start})
        page, _ = _retry(lambda: fetch_text(f"{base}/search/?{q}", timeout=45, headers=hdr), tries=3)
        if first is None:
            page0 = page
            i = page.find("/job/")
            first = {"length": len(page), "around_first_job_link": page[max(0, i - 1500): i + 2500] if i >= 0 else page[:3000]}
            m = re.search(r"\bof\s+([\d,.]+)", clean(next(iter(re.findall(r'class="[^"]*paginationLabel[^"]*"[^>]*>(.*?)</span>', page, re.S)), "")))
            total = int(re.sub(r"\D", "", m.group(1))) if m else None
            empty_ok = bool(re.search(r"\bno\b[^<]{0,40}(?:jobs|results|positions|openings|match)", page, re.I))
        found = 0
        for tr in re.split(r"<tr\b", page)[1:]:
            a = re.search(r'<a\b[^>]*href="([^"]*?/job/[^"]*?/(\d+)/?)(?:\?[^"]*)?"[^>]*>(.*?)</a>', tr, re.S)
            if not a or a.group(2) in seen:
                continue
            seen.add(a.group(2)); found += 1
            cell = lambda name: clean(next(iter(re.findall(r'class="[^"]*\b' + name + r'\b[^"]*"[^>]*>(.*?)</span>', tr, re.S)), ""))
            href = html.unescape(a.group(1))
            rows.append({"id": a.group(2), "url": href if href.startswith("http") else base + (href if href.startswith("/") else "/" + href),
                         "title": clean(a.group(3)), "location": cell("jobLocation"), "posted": cell("jobDate"),
                         "department": cell("jobDepartment") or cell("jobFacility")})
        start += found                                            # page size differs by site (25 at ExxonMobil, 15 at Phillips 66)
        if not found or (total is not None and start >= total):
            break
    if not rows:                                                   # no rows in the HTML: the list may be drawn in the browser, so ask the service the page uses
        try:
            rows, total = _sf_unified_rows(base, page0, company)
            log(f"[{company['name']}] listing service: {len(rows)} of {total} postings (page marks it: {'searchResultsUnify' in page0})")
            empty_ok = total == 0 and "searchResultsUnify" not in page0 and empty_ok      # a site that uses the service and returns nothing for "product" is not believed
        except Exception as e:          # noqa: BLE001 - classic sites have no such service
            log(f"[{company['name']}] listing service not available: {e}")
    if total and len(rows) < 0.9 * min(total, 2000):               # a cut-off list would wrongly close everything missing from it
        raise ValueError(f"SuccessFactors search returned only {len(rows)} of {total} postings")
    if not rows and not total and not empty_ok:                    # neither job rows nor a "no results" message: not a page this reader knows
        debug_dump(company, {"first_page": first, "note": "no job rows and no empty-results message recognised"})
        raise ValueError("SuccessFactors search page had no job rows in a layout this reader knows")
    company["_board_total"] = len(rows)
    def date_of(text):
        text = (text or "").strip()
        if re.match(r"\d{4}-\d{2}-\d{2}", text):
            return text[:10]
        text = re.sub(r"\b[A-Z]{3,4}\b(?= \d{4}$)", "", text).replace("  ", " ")      # "Mon Dec 07 00:00:00 UTC 2026"
        for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%m/%d/%Y", "%a %b %d %H:%M:%S %Y"):
            try: return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
            except ValueError: pass
        return None
    out = []
    for r in rows:
        loc, foreign = _sf_location(r["location"])
        if r.get("foreign", foreign) or not title_matches(r["title"]):
            continue
        content, meta, posted, req = "", "", date_of(r["posted"]), None
        prev = previous_row(company, f"/{r['id']}")
        try:
            page, _ = _retry(lambda: fetch_text(r["url"], timeout=45, headers=hdr), tries=2)
            body = re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.S | re.I)
            i = max(body.find('class="jobdescription"'), body.find('itemprop="description"'))
            text = strip_html(body[body.rfind("<", 0, i):] if i >= 0 else body)
            content = re.split(r"Nearest Major Market:|Job Segment:|Find similar jobs", text)[0].strip()
            m = re.search(r'itemprop="datePosted"[^>]*content="([^"]+)"', page) or re.search(r'content="([^"]+)"[^>]*itemprop="datePosted"', page)
            posted = (date_of(m.group(1)) if m else None) or posted
            m = re.search(r"(?:Job|Req(?:uisition)?)\s*(?:ID|Number|#)\s*[:#]?\s*([A-Z]{0,4}-?\d{3,})", text)
            req = m.group(1) if m else None
            m = re.search(r'itemprop="jobLocation"[^>]*>(.*?)</span>', page, re.S)
            page_loc = _sf_location(clean(m.group(1)))[0] if m else ""
            meta = " ".join(x for x in (r["department"], page_loc) if x)
        except Exception as e:          # noqa: BLE001 - still listed, so keep the row
            log(f"[{company['name']}] detail fetch failed for {r['id']}: {e}")
            if prev:
                out.append(reuse_row(prev, r["title"]))
                continue
        out.append({
            "job_id": r["id"], "req_id": req, "title": r["title"], "location": loc, "location_detail": "",
            "department": r["department"], "published_at": posted or (prev or {}).get("published_at"), "updated_at": None,
            "url": r["url"], "salary": salary_from_text(content) if content else None,
            "_meta_text": meta, "_content": content,
        })
    debug_dump(company, {"first_page": first, "total_reported": total, "scanned": len(rows), "first_rows": rows[:5],
                         "kept_rows": [{k: v for k, v in o.items() if k != "_content"} | {"_content_head": o["_content"][:400]} for o in out][:10]})
    return out


def fetch_sitemap(company):
    """Career sites that list every job in /sitemap.xml as /jobs/<id>/<title-slug>/ and put schema.org JobPosting data
    on each job page (ServiceNow since Dec 2026; its search pages ignore ?page= because of caching).  board = "<host>" """
    import time
    host = company["board"].strip("/")
    xml = wd_get(f"https://{host}/sitemap.xml", as_json=False)
    urls = list(dict.fromkeys(html.unescape(u) for u in re.findall(r"<loc>\s*(https?://[^<\s]+/jobs/[^/<\s]*\d[^/<\s]*/[^/<\s]+/?)\s*</loc>", xml)))
    company["_board_total"] = len(urls)
    out, tried, failed = [], 0, 0
    for url in urls:
        jid, slug = url.rstrip("/").split("/")[-2:]
        if not title_matches(slug.replace("-", " ")):
            continue
        tried += 1
        try:
            page = wd_get(url, as_json=False, tries=2)
            ld = json.loads(re.search(r'<script[^>]*application/ld(?:\+|&#x2B;)json[^>]*>(.*?)</script>', page, re.S | re.I).group(1))
            time.sleep(0.3)
        except Exception as e:          # noqa: BLE001
            failed += 1
            log(f"[{company['name']}] detail fetch failed for {url}: {e}")
            prev = previous_row(company, f"/{jid}/{slug}")
            if prev:
                out.append(reuse_row(prev, prev["title"]))
            continue
        places = ld.get("jobLocation") or []
        addrs = [(p.get("address") or {}) for p in (places if isinstance(places, list) else [places])]
        locs = [", ".join(dict.fromkeys(x for x in (a.get("addressLocality"), a.get("addressRegion"), a.get("addressCountry")) if x)) for a in addrs]
        # "&lt;&lt;$149,800 - $262,200&gt;&gt;" would otherwise be stripped as if it were an HTML tag
        content = strip_html(re.sub(r"&[lg]t;", " ", ld.get("description") or ""))
        m = re.search(r'#remote"></use></svg>\s*([^<]+?)\s*</li>', page)          # ServiceNow work persona: Flexible / Remote / In-Office
        persona = m.group(1) if m else ""
        ident = ld.get("identifier")
        out.append({"job_id": jid, "req_id": (ident if isinstance(ident, str) else None) or jid.upper(),
                    "title": re.sub(r"\s+", " ", html.unescape(ld.get("title") or "")).strip(),
                    "location": "; ".join(x for x in locs if x), "location_detail": "", "department": html.unescape(ld.get("industry") or ""),
                    "published_at": ld.get("datePosted"), "updated_at": None, "url": url, "salary": salary_from_text(content),
                    "_meta_text": "workplacetype: " + ("hybrid" if persona.lower() == "flexible" else persona), "_content": content})
    if failed > tried / 2:
        raise ValueError(f"could not read {failed} of {tried} job pages")
    debug_dump(company, {"total": len(urls), "opened": tried, "failed": failed, "kept_rows": [{k: v for k, v in r.items() if k != "_content"} for r in out]})
    return out


def _employer_key(name):
    """'Cognition Technologies' and 'Cognition, Inc.' -> 'cognition'."""
    words = re.sub(r"\([^)]*\)|[^a-z0-9& ]", " ", (name or "").lower()).split()
    while len(words) > 1 and words[-1] in ("inc", "llc", "corp", "co", "ltd", "technologies", "technology", "industries"):
        words.pop()
    return " ".join(words)


REQUIRED_WORD_FILE = os.path.join(ROOT, "data", "speedrun_word_check.json")


def _word_re(word):
    return re.compile(r"\b" + re.escape(word.lower()) + r"(?:ly)?\b")          # "remote" and "remotely"


def _speedrun_word_check(company, rows, out):
    """companies.yml "require: remote" -> keep only roles whose posting says that word anywhere: title, location,
    workplace label or full description. The list API has no description, so each posting is read once and the
    answer saved in data/speedrun_word_check.json, which Pull now (index.html) also uses."""
    from concurrent.futures import ThreadPoolExecutor
    word = company["require"].strip().lower()
    rx = _word_re(word)
    try:
        with open(REQUIRED_WORD_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        saved = saved.get("checked", {}) if saved.get("word") == word else {}
    except (OSError, ValueError):
        saved = {}
    known_open = {j.get("job_id") for j in PREV_BY_COMPANY.get(company["name"], []) if j.get("status") == "open"}

    def check(o):
        jid, j = o["job_id"], rows[o["job_id"]]
        if rx.search(" ".join([o["title"], o["location"], o["_meta_text"]]).lower()) or (word == "remote" and j.get("remote")):
            return jid, True
        if jid in saved:
            return jid, saved[jid]
        try:
            d = _retry(lambda: fetch_json(f"https://{company['board']}/api/v1/jobs/{jid}?source=job-watch"), tries=3)["job"]
            if not d.get("description_text"):
                return jid, None
            return jid, bool(rx.search(d["description_text"].lower()))
        except Exception as e:          # noqa: BLE001 - one unreadable posting is retried next sweep
            log(f"  could not read posting {jid}: {e}")
            return jid, None

    todo = [o for o in out if matches(dict(o), company)[0]]              # no need to read foreign or excluded roles
    with ThreadPoolExecutor(4) as ex:
        verdict = dict(ex.map(check, todo))
    unread = [k for k, v in verdict.items() if v is None]
    if len(unread) > 10 and len(unread) > len(todo) / 4:
        raise ValueError(f"could not read {len(unread)} of {len(todo)} postings to check for \"{word}\"")
    checked = {k: v for k, v in sorted(verdict.items()) if v is not None}
    with open(REQUIRED_WORD_FILE, "w", encoding="utf-8") as f:
        json.dump({"note": f"Does the posting say \"{word}\"? Written by scripts/fetch_jobs.py.", "word": word, "checked": checked}, f, indent=0)
        f.write("\n")
    company["_dropped"] = {k for k, v in verdict.items() if v is False}
    log(f"[{company['name']}] {sum(checked.values())} of {len(todo)} postings say \"{word}\"; {len(unread)} unread")
    # an unread posting stays if it is already on the dashboard, otherwise it waits for the next sweep
    return [o for o in todo if verdict[o["job_id"]] or (verdict[o["job_id"]] is None and o["job_id"] in known_open)]


def fetch_speedrun(company):
    """a16z speedrun Talent Network: one board for hundreds of startups, read through its public API
    (https://speedrun-talent-network.com/developers). "levels" limits it to those seniority levels.
    The employer leads each title ("Mixpanel: Director of Product Management") because the dashboard's company is
    "Speedrun". Employers with their own (non-manual) entry in companies.yml are skipped: they are read directly.
    index.html (liveSpeedrun) does the same for Pull now; keep the two in step."""
    levels = ",".join(x.strip() for x in company.get("levels", "").split(",") if x.strip())
    params = {"q": "product", "sort": "new", "source": "job-watch"}
    if levels:
        params["lvl"] = levels
    tracked = {_employer_key(c["name"]) for c in read_companies() if c["ats"] != "manual"}
    rows, cursor = {}, None
    for _ in range(40):
        url = f"https://{company['board']}/api/v1/jobs?" + urllib.parse.urlencode({**params, **({"cursor": cursor} if cursor else {})})
        data = _retry(lambda: fetch_json(url))
        if levels and "lvl" not in (data.get("facets") or {}):       # the API ignores lvl when its level data is off
            raise ValueError("the board's level filter is unavailable; not loading every level")
        rows.update({j["id"]: j for j in data["jobs"]})
        cursor = data.get("next_cursor")
        if not cursor:
            break
    company["_board_total"] = len(rows)
    out = []
    for j in rows.values():
        if not title_matches(j["title"]) or _employer_key(j["company"]) in tracked:
            continue
        lo, hi = j.get("comp_min"), j.get("comp_max")
        annual = lo and hi and (j.get("comp_period") or "year") == "year"
        wp = j.get("workplace_type") or ("Remote" if j.get("remote") else "")
        out.append({
            "job_id": j["id"], "req_id": None, "title": f"{j['company']}: {j['title']}",
            "location": j.get("location") or ("Remote" if j.get("remote") else ""), "location_detail": "",
            "department": "", "published_at": j.get("published_at"), "updated_at": None, "url": j["url"],
            "salary": {"min": int(lo), "max": int(hi), "currency": j.get("comp_currency") or "USD",
                       "source": "posting" if j.get("comp_source") == "posted" else "text"} if annual else None,
            "_meta_text": {"onsite": "on-site"}.get(wp.lower(), wp), "_content": "",
        })
    debug_dump(company, {"count": len(rows), "kept": len(out), "sample": list(rows.values())[:3]})
    return _speedrun_word_check(company, rows, out) if company.get("require") else out


ADAPTERS = {"speedrun": fetch_speedrun, "sitemap": fetch_sitemap, "greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby,
            "smartrecruiters": fetch_smartrecruiters, "workday": fetch_workday, "phenom": fetch_phenom,
            "jobvite": fetch_jobvite, "rippling": fetch_rippling, "bamboohr": fetch_bamboohr, "jibe": fetch_jibe, "oracle": fetch_oracle, "talentbrew": fetch_talentbrew, "paradox": fetch_paradox, "globallogic": fetch_globallogic, "workable": fetch_workable, "breezy": fetch_breezy, "bendingspoons": fetch_bendingspoons, "eightfold": fetch_eightfold, "avature": fetch_avature, "successfactors": fetch_successfactors, "unknown": fetch_unknown, "manual": lambda company: []}


# --------------------------------------------------------------- filtering --

def title_matches(title, extra_exclude=()):
    t = title.lower()
    if not any(re.search(r"\b" + re.escape(k) + r"s?\b", t) for k in TITLE_KEYWORDS):   # whole word: "Products" yes, "Production" no
        return False
    return not any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in list(TITLE_EXCLUDE_WORDS) + list(extra_exclude))


def company_excludes(company):
    return [x.strip().lower() for x in (company or {}).get("exclude", "").split(",") if x.strip()]


def matches(job, company=None):
    """Apply the watch criteria. Returns (keep, annotated_job)."""
    if not title_matches(job["title"], company_excludes(company)):
        return False, None
    # The posting's own location field is authoritative. Office metadata is only a
    # fallback: boards often attach a generic "United States" office to every role.
    us = classify_us(job["location"])
    if us is None and job["location_detail"]:
        us = classify_us(job["location_detail"])
    if us is None and company and (company.get("country") or "").upper() in ("US", "USA", "UNITED STATES"):
        us = True                                   # company declares it only posts US roles
    if us is False:
        return False, None
    remote, conf = classify_remote(job["location"], job["title"],
                                   " ".join(x for x in (job["_meta_text"], job["location_detail"]) if x),
                                   job["_content"])
    if job.get("_remote"):
        remote, conf = job["_remote"]               # row reused from the last snapshot
    j = {k: v for k, v in job.items() if not k.startswith("_")}
    j["us"] = us                      # True / None (None => "verify" flag on dashboard)
    j["remote"] = remote
    j["remote_confidence"] = conf
    return True, j


# ------------------------------------------------------------------ merge ---

def load_previous():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"generated_at": None, "companies": [], "jobs": []}


def append_changes(lines):
    if not lines:
        return
    os.makedirs(os.path.dirname(CHANGES_FILE), exist_ok=True)
    with open(CHANGES_FILE, "a", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")


def main(only=None):
    companies = read_companies()
    if only:
        wanted = {o.lower() for o in only}
        companies_to_fetch = [c for c in companies if c["name"].lower() in wanted]
        if not companies_to_fetch:
            raise SystemExit(f"No company named {only} in companies.yml")
    else:
        companies_to_fetch = companies

    prev = load_previous()
    prev_jobs = {j["key"]: j for j in prev.get("jobs", [])}
    prev_companies = {c["name"]: c for c in prev.get("companies", [])}
    ts = now_iso()
    changes = []
    PREV_BY_COMPANY.clear()
    for j in prev_jobs.values():
        PREV_BY_COMPANY.setdefault(j.get("company"), []).append(j)

    company_status = []
    fetched_keys_by_company = {}

    for c in companies:
        if c not in companies_to_fetch:
            # keep the last fetch result, but always take settings (industry, url, exclude...) from companies.yml
            prev_c = prev_companies.get(c["name"])
            company_status.append({**prev_c, **c} if prev_c else {**c, "status": "never fetched"})
            continue
        adapter = ADAPTERS.get(c["ats"])
        status = {**c, "fetched_at": ts}
        was = prev_companies.get(c["name"]) or {}
        last_total = was.get("last_total") or was.get("total_jobs") or 0      # jobs on the board when it last had any
        if last_total:
            status["last_total"] = last_total
        if not adapter:
            status.update(status="error", error=f"unknown ats '{c['ats']}' (use greenhouse, lever or ashby)")
            company_status.append(status)
            continue
        try:
            raw = adapter(c)
            if c.get("also_ats"):                          # an extra board shown under the same company (e.g. Hitachi + GlobalLogic)
                extra = {k[5:]: v for k, v in c.items() if k.startswith("also_")}
                sub = {**{k: v for k, v in c.items() if not k.startswith("also_") and k not in ("scan", "facets", "filter")}, **extra}
                have = {r["job_id"] for r in raw}
                try:
                    raw += [r for r in ADAPTERS[sub["ats"]](sub) if r["job_id"] not in have]
                except Exception as e:          # noqa: BLE001 - the extra board failing must not hide the main one
                    log(f"[{c['name']}] extra board {sub['board']} failed: {e}")
        except Exception as e:          # noqa: BLE001 - one bad board must never sink the whole sweep
            status.update(status="error", error=str(e)[:500])
            company_status.append(status)
            log(f"[{c['name']}] ERROR {e}")
            continue
        board_total = c.pop("_board_total", len(raw))
        dropped = c.pop("_dropped", ())      # still on the board but ruled out: remove outright, not "recently closed"
        for k in [k for k, j in prev_jobs.items() if j.get("company") == c["name"] and j.get("job_id") in dropped and not j.get("pinned")]:
            del prev_jobs[k]
        # A board that suddenly reads as empty usually moved or broke. Keep its roles open and show a warning instead
        # of closing them all. Small boards can really empty out, so those are believed after 3 days.
        if not board_total and any(j.get("status") == "open" and not j.get("pinned") for j in PREV_BY_COMPANY.get(c["name"], [])):
            since = was.get("empty_since") or ts
            if last_total >= 10 or datetime.fromisoformat(ts) - datetime.fromisoformat(since) < timedelta(days=3):
                status.update(status="error", empty_since=since,
                              error=f"Board shows 0 jobs since {since[:10]} (had {last_total}); roles kept open. The company may have moved its job board.")
                company_status.append(status)
                log(f"[{c['name']}] WARNING {status['error']}")
                continue
        if board_total:
            status["last_total"] = board_total
        kept = []
        for job in raw:
            ok, j = matches(job, c)
            if ok:
                j["company"] = c["name"]
                j["key"] = f"{c['ats']}:{c['board']}:{j['job_id']}"
                kept.append(j)
        fetched_keys_by_company[c["name"]] = {j["key"] for j in kept}
        status.update(status="ok", error=None, total_jobs=board_total, matched=len(kept))
        company_status.append(status)
        log(f"[{c['name']}] {len(raw)} jobs on board, {len(kept)} match")

        for j in kept:
            old = prev_jobs.get(j["key"])
            if old:
                j["first_seen"] = old.get("first_seen", ts)
                if old.get("status") == "closed":
                    changes.append(f"{ts} REOPENED {c['name']} | {j['title']} | {j['url']}")
            else:
                j["first_seen"] = ts
                changes.append(f"{ts} NEW {c['name']} | {j['title']} | {j['location']} | {j['url']}")
            j["last_seen"] = ts
            j["status"] = "open"
            j["closed_at"] = None
            prev_jobs[j["key"]] = j

    # Pinned roles (data/pinned.json): kept open with a "pinned" badge even though they left the board.
    try:
        with open(PINNED_FILE) as fh:
            pinned = (json.load(fh) or {}).get("pinned") or {}
    except (OSError, ValueError):
        pinned = {}
    for key, pin in pinned.items():
        j = prev_jobs.get(key)
        if j is None and pin.get("job"):
            j = prev_jobs[key] = dict(pin["job"], key=key)
        if j is not None:
            j.update({"status": "open", "closed_at": None, "pinned": True, "pin_note": pin.get("note") or ""})
            if pin.get("url"):
                j["url"] = pin["url"]
            if not j.get("salary") and (pin.get("job") or {}).get("salary"):
                j["salary"] = pin["job"]["salary"]

    excludes = {c["name"]: company_excludes(c) for c in companies}
    # Mark jobs that vanished from a successfully fetched board as closed.
    for key, j in list(prev_jobs.items()):
        cname = j.get("company")
        if key in pinned:
            continue
        if cname in fetched_keys_by_company and key not in fetched_keys_by_company[cname]:
            if j.get("status") != "closed":
                j["status"] = "closed"
                j["closed_at"] = ts
                changes.append(f"{ts} CLOSED {cname} | {j['title']} | {j['url']}")
        # Prune long-closed roles and roles from companies removed from companies.yml.
        if j.get("status") == "closed" and j.get("closed_at"):
            closed = datetime.fromisoformat(j["closed_at"])
            if datetime.now(timezone.utc) - closed > timedelta(days=KEEP_CLOSED_DAYS):
                del prev_jobs[key]
        if cname not in {c["name"] for c in companies}:
            prev_jobs.pop(key, None)
        elif not title_matches(j.get("title", ""), excludes.get(cname, ())):      # criteria changed since this was recorded
            prev_jobs.pop(key, None)

    def _ts(s):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0

    jobs = sorted(prev_jobs.values(),
                  key=lambda j: (j["status"] != "open", -_ts(j.get("published_at") or j["first_seen"])))

    out = {
        "generated_at": ts,
        "criteria": {"title_keywords": TITLE_KEYWORDS, "title_exclude_words": TITLE_EXCLUDE_WORDS, "country": "United States"},
        "companies": company_status,
        "jobs": jobs,
    }
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
    append_changes(changes)
    record_posting_days(jobs)
    log(f"wrote {DATA_FILE}: {sum(1 for j in jobs if j['status']=='open')} open, "
        f"{sum(1 for j in jobs if j['status']=='closed')} recently closed, {len(changes)} changes")


HISTORY_FILE = os.path.join(ROOT, "data", "posting_history.json")


def record_posting_days(jobs):
    """Permanent log of every in-scope posting ever seen (jobs.json drops closed roles after
    KEEP_CLOSED_DAYS), so the dashboard's day-of-week chart keeps growing. One entry per job
    key: company and the date the company posted it, as a Pacific-time calendar date."""
    from zoneinfo import ZoneInfo
    pacific = ZoneInfo("America/Los_Angeles")
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            hist = json.load(f)
    except (FileNotFoundError, ValueError):
        hist = {"note": "Every product role the sweep has seen, with the date the company posted it. Never pruned.", "postings": {}}
    added = 0
    for j in jobs:
        key, pub = j.get("key"), j.get("published_at")
        if not key or not pub or key in hist["postings"] or not title_matches(j.get("title", "")):
            continue
        if re.search(r"T\d\d:\d\d", pub) and "T00:00:00" not in pub:
            try:
                day = datetime.fromisoformat(pub.replace("Z", "+00:00")).astimezone(pacific).date().isoformat()
            except ValueError:
                day = pub[:10]
        else:
            day = pub[:10]                  # date-only boards: take the calendar date as given
        hist["postings"][key] = {"company": j.get("company"), "posted": day, "first_seen": (j.get("first_seen") or "")[:10]}
        added += 1
    hist["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(hist, f, indent=0, ensure_ascii=False, sort_keys=True)
        f.write("\n")
    log(f"posting history: {len(hist['postings'])} postings ({added} added)")



if __name__ == "__main__":
    main(sys.argv[1:] or None)
