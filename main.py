"""
Unofficial Dust2.us CS2 HTTP API for Vercel/FastAPI.
Python 3.9 compatible.

Purpose:
  - Fetch Dust2.us matches/results without Playwright.
  - Provide a verifier-friendly endpoint for CS2 match winner and map winner markets.

Local run:
  python3 -m pip install -r requirements.txt
  python3 main.py

Examples:
  curl "http://127.0.0.1:3004/v2/health"
  curl "http://127.0.0.1:3004/v2/matches?q=live+finished&max_results=10"  # live from /matches + finished from /results, no scheduled
  curl "http://127.0.0.1:3004/v2/match/details?q=finished&team1=GenOne&team2=DONSTU&max_results=10"
  curl "http://127.0.0.1:3004/v2/match/details?q=finished&team1=SINNERS&team2=FlyQuest&proposed=FlyQuest&question=SINNERS%20vs.%20FlyQuest%20-%20Map%201%20Winner"
  curl "http://127.0.0.1:3004/v2/debug/fetch?path=/results"
"""

import html
import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass, asdict
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, unquote_plus

import httpx
import uvicorn
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

BASE_URL = os.getenv("DUST2_BASE_URL", "https://www.dust2.us").rstrip("/")
API_PORT = int(os.getenv("DUST2_API_PORT", "3004"))
DEFAULT_TIMEOUT = float(os.getenv("DUST2_API_TIMEOUT", "18"))
CACHE_TTL_SECONDS = int(os.getenv("DUST2_API_CACHE_TTL", "20"))
MAX_RESULTS_DEFAULT = int(os.getenv("DUST2_MAX_RESULTS", "50"))
DETAILS_LIMIT_DEFAULT = int(os.getenv("DUST2_DETAILS_LIMIT", "5"))
DEBUG_FETCH_CHARS = int(os.getenv("DUST2_DEBUG_FETCH_CHARS", "5000"))

HEADERS = {
    "User-Agent": os.getenv(
        "DUST2_USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36",
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Referer": BASE_URL + "/matches",
}

MATCH_HREF_RE = re.compile(r"^/matches/(\d+)/([^/?#]+)")
TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\s*(?:AM|PM)\b", re.I)
DATE_SHORT_RE = re.compile(r"\b\d{1,2}\s+[A-Za-z]{3}\b")
SCORE_PAIR_RE = re.compile(r"\b(\d{1,3})\s*-\s*(\d{1,3})\b")
MAP_NUMBER_RE = re.compile(r"\bmap\s*(\d+)\b", re.I)

MAP_NAMES = [
    "Ancient",
    "Anubis",
    "Cache",
    "Cobblestone",
    "Dust2",
    "Inferno",
    "Mirage",
    "Nuke",
    "Overpass",
    "Train",
    "Vertigo",
]
MAP_NAME_LOOKUP = {m.lower(): m for m in MAP_NAMES}

NOISE_TEXTS = {
    "",
    "matches",
    "results",
    "overview",
    "statistic",
    "statistics",
    "watch match",
    "login",
    "sign up",
    "image",
    "lineup",
    "streams",
    "match info",
    "latest results",
    "all maps",
    "winrate",
    "win streak",
    "k - d +/- adr kast rating 3.0",
}


@dataclass
class MatchRecord:
    match_id: str
    slug: str
    url: str
    source_path: str
    status: str = "unknown"
    event: str = ""
    time_text: str = ""
    date_text: str = ""
    team1: str = ""
    team2: str = ""
    score1: Optional[int] = None
    score2: Optional[int] = None
    winner: Optional[str] = None
    raw_texts: Optional[List[str]] = None
    fuzzy_score: Optional[float] = None


_FETCH_CACHE: Dict[str, Tuple[float, int, str, str]] = {}

app = FastAPI(
    title="Dust2.us CS2 API",
    version="1.0.1",
    description="Unofficial Dust2.us scraper API for CS2 matches/results. Python 3.9/Vercel compatible.",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.lower()
    value = value.replace("&", " and ")
    value = re.sub(r"\b(?:team|esports|esport|gaming|gg|cs2|csgo|counter strike|counter-strike)\b", " ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def slug_to_team_name(part: str) -> str:
    text = clean_text((part or "").replace("-", " "))
    aliases = {
        "natus vincere": "Natus Vincere",
        "mouz": "MOUZ",
        "mibr": "MIBR",
        "nrg": "NRG",
        "big": "BIG",
        "b8": "B8",
        "m80": "M80",
        "tyloo": "TYLOO",
        "furia": "FURIA",
    }
    key = normalize(text)
    if key in aliases:
        return aliases[key]
    words = []
    for word in text.split():
        if len(word) <= 3 and word.isalnum():
            words.append(word.upper())
        else:
            words.append(word[:1].upper() + word[1:])
    return " ".join(words).strip()


def teams_from_slug(slug: str) -> Tuple[str, str]:
    if "-vs-" not in slug:
        return "", ""
    left, right = slug.split("-vs-", 1)
    return slug_to_team_name(left), slug_to_team_name(right)


def text_is_noise(text: str) -> bool:
    t = normalize(text)
    if t in NOISE_TEXTS:
        return True
    if t.startswith("image "):
        return True
    return False


def ratio(a: str, b: str) -> float:
    a_norm = normalize(a)
    b_norm = normalize(b)
    if not a_norm or not b_norm:
        return 0.0
    direct = SequenceMatcher(None, a_norm, b_norm).ratio()
    a_tokens = set(a_norm.split())
    b_tokens = set(b_norm.split())
    overlap = 0.0
    if a_tokens and b_tokens:
        overlap = len(a_tokens & b_tokens) / float(max(len(a_tokens), len(b_tokens)))
    return max(direct, overlap)


def pair_score(a1: str, a2: str, b1: str, b2: str) -> Tuple[float, bool]:
    direct = (ratio(a1, b1) + ratio(a2, b2)) / 2.0
    swapped = (ratio(a1, b2) + ratio(a2, b1)) / 2.0
    if swapped > direct:
        return swapped, True
    return direct, False


def parse_int(text: str) -> Optional[int]:
    if re.fullmatch(r"\d{1,3}", clean_text(text)):
        try:
            return int(text)
        except Exception:
            return None
    return None


def winner_from_score(team1: str, team2: str, score1: Optional[int], score2: Optional[int]) -> Optional[str]:
    if score1 is None or score2 is None or score1 == score2:
        return None
    return team1 if score1 > score2 else team2


def now_ms() -> int:
    return int(time.time() * 1000)


def fetch_path(path: str, cache_ttl: Optional[int] = None, timeout: Optional[float] = None) -> Tuple[int, str, str]:
    if not path.startswith("/"):
        path = "/" + path
    url = urljoin(BASE_URL + "/", path.lstrip("/"))
    ttl = CACHE_TTL_SECONDS if cache_ttl is None else int(cache_ttl)
    key = url
    cached = _FETCH_CACHE.get(key)
    if cached and ttl > 0 and (time.time() - cached[0]) < ttl:
        _, status_code, final_url, text = cached
        return status_code, final_url, text

    with httpx.Client(headers=HEADERS, timeout=timeout or DEFAULT_TIMEOUT, follow_redirects=True) as client:
        resp = client.get(url)
        text = resp.text or ""
        _FETCH_CACHE[key] = (time.time(), resp.status_code, str(resp.url), text)
        return resp.status_code, str(resp.url), text


def response_ok(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"status": "success", "data": data}


def response_error(message: str, data: Optional[Dict[str, Any]] = None, status_code: int = 200) -> JSONResponse:
    payload = {"status": "error", "message": message, "data": data or {}}
    return JSONResponse(payload, status_code=status_code)


def unique_preserve(items: Iterable[str]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        item = clean_text(item)
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def collect_match_link_texts(html_text: str, source_path: str) -> List[MatchRecord]:
    soup = BeautifulSoup(html_text or "", "html.parser")
    grouped: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    for a in soup.find_all("a", href=True):
        href = a.get("href") or ""
        m = MATCH_HREF_RE.match(href)
        if not m:
            continue
        match_id, slug = m.group(1), m.group(2)
        key = match_id + "/" + slug
        if key not in grouped:
            grouped[key] = {"match_id": match_id, "slug": slug, "href": m.group(0), "texts": []}
            order.append(key)
        text = clean_text(a.get_text(" ", strip=True))
        if text:
            grouped[key]["texts"].append(text)

    records: List[MatchRecord] = []
    for key in order:
        g = grouped[key]
        texts = unique_preserve(g["texts"])
        rec = record_from_texts(g["match_id"], g["slug"], g["href"], source_path, texts)
        records.append(rec)
    return dedupe_records(records)


def record_from_texts(match_id: str, slug: str, href: str, source_path: str, texts: Sequence[str]) -> MatchRecord:
    team1, team2 = teams_from_slug(slug)
    joined = " ".join(texts)
    joined_lower = joined.lower()

    status = "unknown"
    if "finished" in joined_lower or source_path == "/results":
        status = "finished"
    elif re.search(r"\blive\b", joined_lower):
        status = "live"
    elif TIME_RE.search(joined):
        status = "scheduled"

    time_text = ""
    date_text = ""
    for text in texts:
        tm = TIME_RE.search(text)
        if tm and not time_text:
            time_text = tm.group(0).upper().replace("  ", " ")
        dm = DATE_SHORT_RE.search(text)
        if dm and not date_text:
            date_text = dm.group(0)

    score1: Optional[int] = None
    score2: Optional[int] = None
    # Results page list rows generally expose exactly two score anchors after the teams.
    if source_path == "/results" or status == "finished":
        nums = []
        for text in texts:
            n = parse_int(text)
            if n is not None:
                nums.append(n)
        if len(nums) >= 2:
            score1, score2 = nums[0], nums[1]

    event = guess_event(texts, team1, team2, time_text, date_text)
    winner = winner_from_score(team1, team2, score1, score2)
    return MatchRecord(
        match_id=match_id,
        slug=slug,
        url=urljoin(BASE_URL + "/", href.lstrip("/")),
        source_path=source_path,
        status=status,
        event=event,
        time_text=time_text,
        date_text=date_text,
        team1=team1,
        team2=team2,
        score1=score1,
        score2=score2,
        winner=winner,
        raw_texts=list(texts)[:30],
    )


def guess_event(texts: Sequence[str], team1: str, team2: str, time_text: str, date_text: str) -> str:
    candidates = []
    t1 = normalize(team1)
    t2 = normalize(team2)
    for text in texts:
        ct = clean_text(text)
        low = normalize(ct)
        if not ct or text_is_noise(ct):
            continue
        if TIME_RE.search(ct) or SCORE_PAIR_RE.search(ct) or parse_int(ct) is not None:
            continue
        if date_text and date_text.lower() in ct.lower():
            continue
        if low == t1 or low == t2:
            continue
        if t1 and t2 and t1 in low and t2 in low:
            continue
        if any(marker in low for marker in ["season", "major", "cup", "league", "series", "qualifier", "challenger", "masters", "iem", "esea", "cct", "frag", "pro"]):
            candidates.append(ct)
    if candidates:
        return sorted(candidates, key=len, reverse=True)[0]
    for text in reversed(list(texts)):
        ct = clean_text(text)
        if ct and not text_is_noise(ct) and not TIME_RE.search(ct) and parse_int(ct) is None:
            return ct[:200]
    return ""


def dedupe_records(records: Sequence[MatchRecord]) -> List[MatchRecord]:
    seen = set()
    out: List[MatchRecord] = []
    for rec in records:
        if rec.match_id in seen:
            # Dust2 pages often repeat the same match in sidebars/header widgets.
            continue
        seen.add(rec.match_id)
        out.append(rec)
    return out


def query_terms(q: str) -> List[str]:
    # FastAPI decodes %2B to '+'. Treat '+', comma, pipe, slash, and whitespace as separators.
    q_norm = unquote_plus(q or "all").lower().strip()
    q_norm = re.sub(r"[+,|/]+", " ", q_norm)
    return [term for term in re.split(r"\s+", q_norm) if term]


def query_to_paths(q: str) -> List[str]:
    terms = set(query_terms(q))
    paths = []
    if not terms or "all" in terms or terms & {"live", "upcoming", "scheduled", "matches"}:
        paths.append("/matches")
    if not terms or "all" in terms or terms & {"finished", "results", "result"}:
        paths.append("/results")
    if not paths:
        paths = ["/matches", "/results"]
    return paths


def query_allowed_statuses(q: str) -> Optional[set]:
    terms = set(query_terms(q))
    # 'all' and bare 'matches' are path selectors, not status filters.
    if not terms or "all" in terms:
        return None

    allowed = set()
    if "live" in terms:
        allowed.add("live")
    if terms & {"finished", "results", "result"}:
        allowed.add("finished")
    if terms & {"upcoming", "scheduled"}:
        allowed.add("scheduled")

    return allowed or None


def filter_records_by_query_status(records: Sequence[MatchRecord], q: str) -> List[MatchRecord]:
    allowed = query_allowed_statuses(q)
    if allowed is None:
        return list(records)
    return [rec for rec in records if (rec.status or "unknown").lower() in allowed]


def query_status_filter_label(q: str) -> List[str]:
    allowed = query_allowed_statuses(q)
    return sorted(allowed) if allowed is not None else ["all"]


def fetch_records(q: str, cache_ttl: Optional[int] = None) -> Tuple[List[MatchRecord], List[Dict[str, Any]]]:
    paths = query_to_paths(q)
    records: List[MatchRecord] = []
    attempts: List[Dict[str, Any]] = []
    for path in paths:
        try:
            status_code, final_url, text = fetch_path(path, cache_ttl=cache_ttl)
            attempts.append({"path": path, "url": final_url, "status": status_code, "chars": len(text)})
            if status_code == 200:
                records.extend(collect_match_link_texts(text, path))
        except Exception as exc:
            attempts.append({"path": path, "error": str(exc)[:300]})
    return filter_records_by_query_status(dedupe_records(records), q), attempts


def record_search_score(rec: MatchRecord, team1: str = "", team2: str = "", search: str = "", question: str = "") -> float:
    score = 0.0
    if team1 or team2:
        if team1 and team2:
            s, _swapped = pair_score(rec.team1, rec.team2, team1, team2)
            score = max(score, s)
        elif team1:
            score = max(score, ratio(rec.team1, team1), ratio(rec.team2, team1))
    hay = " ".join([rec.team1, rec.team2, rec.event, rec.slug, rec.status, rec.url])
    if search:
        score = max(score, ratio(hay, search))
        # Token containment boost for compact searches like "GenOne DONSTU".
        search_tokens = set(normalize(search).split())
        hay_tokens = set(normalize(hay).split())
        if search_tokens:
            score = max(score, len(search_tokens & hay_tokens) / float(len(search_tokens)))
    if question:
        q_tokens = set(normalize(question).split())
        h_tokens = set(normalize(hay).split())
        if q_tokens:
            score = max(score, len(q_tokens & h_tokens) / float(min(len(q_tokens), max(len(h_tokens), 1))))
    return round(float(score), 4)


def filter_and_rank(
    records: Sequence[MatchRecord],
    team1: str = "",
    team2: str = "",
    search: str = "",
    question: str = "",
    min_score: float = 0.0,
) -> List[MatchRecord]:
    needs_search = bool(team1 or team2 or search or question)
    out: List[MatchRecord] = []
    for rec in records:
        rec2 = MatchRecord(**asdict(rec))
        rec2.fuzzy_score = record_search_score(rec2, team1=team1, team2=team2, search=search, question=question)
        if not needs_search or rec2.fuzzy_score >= min_score:
            out.append(rec2)
    if needs_search:
        out.sort(key=lambda r: (r.fuzzy_score or 0.0, 1 if r.status in ("finished", "live") else 0), reverse=True)
    return out


def match_to_dict(rec: MatchRecord, include_raw: bool = False) -> Dict[str, Any]:
    d = asdict(rec)
    if not include_raw:
        d.pop("raw_texts", None)
    return d


def soup_lines(html_text: str) -> List[str]:
    soup = BeautifulSoup(html_text or "", "html.parser")
    lines = []
    for line in soup.get_text("\n").split("\n"):
        line = clean_text(line)
        if not line:
            continue
        if text_is_noise(line):
            continue
        lines.append(line)
    return lines


def find_detail_main_window(lines: List[str], team1: str, team2: str) -> List[str]:
    h1_re = re.compile(re.escape(team1), re.I) if team1 else None
    start = 0
    for i, line in enumerate(lines):
        low = line.lower()
        if " tips & odds" in low and team1.lower() in low and team2.lower() in low:
            start = i
            break
        if h1_re and h1_re.search(line) and " vs. " in line.lower():
            start = i
            break
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].lower() == "match info":
            end = j
            break
        if lines[j].lower() == "you must be logged in to add a comment":
            end = j
            break
    return lines[start:end]


def parse_detail_page(html_text: str, base_rec: MatchRecord) -> Dict[str, Any]:
    lines = soup_lines(html_text)
    main_lines = find_detail_main_window(lines, base_rec.team1, base_rec.team2)
    joined_main = "\n".join(main_lines)

    detail: Dict[str, Any] = {
        "match_id": base_rec.match_id,
        "slug": base_rec.slug,
        "url": base_rec.url,
        "team1": base_rec.team1,
        "team2": base_rec.team2,
        "event": base_rec.event,
        "status": base_rec.status,
        "time_text": base_rec.time_text,
        "date_text": base_rec.date_text,
        "score1": base_rec.score1,
        "score2": base_rec.score2,
        "winner": base_rec.winner,
        "maps": [],
        "raw_main_lines": main_lines[:160],
    }

    # Header score: finished pages often expose the final score directly under date/event.
    for m in SCORE_PAIR_RE.finditer(joined_main):
        s1, s2 = int(m.group(1)), int(m.group(2))
        if 0 <= s1 <= 100 and 0 <= s2 <= 100:
            detail["score1"] = s1
            detail["score2"] = s2
            detail["winner"] = winner_from_score(base_rec.team1, base_rec.team2, s1, s2)
            if detail["status"] == "unknown":
                detail["status"] = "finished"
            break

    if re.search(r"\blive\b", joined_main, re.I):
        detail["status"] = "live" if detail.get("winner") is None else detail["status"]
    if re.search(r"\bfinished\b", joined_main, re.I):
        detail["status"] = "finished"

    parsed_maps = parse_maps_from_main_lines(main_lines, base_rec.team1, base_rec.team2)
    detail["maps"] = parsed_maps
    scored_maps = [m for m in parsed_maps if m.get("score1") is not None and m.get("score2") is not None]

    # If list page had only series score but detail has no header score, infer series map score from scored maps.
    if scored_maps and (detail.get("score1") is None or detail.get("score2") is None):
        wins1 = sum(1 for m in scored_maps if int(m["score1"]) > int(m["score2"]))
        wins2 = sum(1 for m in scored_maps if int(m["score2"]) > int(m["score1"]))
        detail["score1"] = wins1
        detail["score2"] = wins2
        detail["winner"] = winner_from_score(base_rec.team1, base_rec.team2, wins1, wins2)
        if wins1 != wins2:
            detail["status"] = "finished"

    return detail


def parse_maps_from_main_lines(lines: List[str], team1: str, team2: str) -> List[Dict[str, Any]]:
    maps: List[Dict[str, Any]] = []
    # Restrict to the veto/map area before lineup/stat tables. Detail pages repeat map names later in stats.
    stop = len(lines)
    for i, line in enumerate(lines):
        if line.lower() in {"lineup", "latest results"}:
            stop = i
            break
    overview = lines[:stop]

    for i, line in enumerate(overview):
        canonical = MAP_NAME_LOOKUP.get(line.lower())
        if not canonical:
            continue
        window = overview[i + 1 : min(i + 14, len(overview))]
        window_norm = [clean_text(x) for x in window if clean_text(x)]
        marker = ""
        for w in window_norm:
            up = w.upper()
            if up in {"BANNED", "PICKED", "LEFTOVER", "LIVE", "UPCOMING", "FINISHED"}:
                marker = up.lower()
                break
        nums = []
        for w in window_norm:
            n = parse_int(w)
            if n is not None and 0 <= n <= 100:
                nums.append(n)
        score1 = score2 = None
        winner = None
        status = marker or "unknown"
        if len(nums) >= 2:
            score1, score2 = nums[0], nums[1]
            winner = winner_from_score(team1, team2, score1, score2)
            status = "finished" if score1 != score2 else status
        elif status == "live":
            winner = None
        maps.append(
            {
                "map_number": len(maps) + 1,
                "map_name": canonical,
                "status": status,
                "score1": score1,
                "score2": score2,
                "winner": winner,
                "raw_window": window_norm[:12],
            }
        )
    # Avoid duplicates if the same map line got captured twice.
    clean_maps = []
    seen = set()
    for mp in maps:
        key = (mp["map_name"], mp.get("score1"), mp.get("score2"), mp.get("status"))
        if key in seen:
            continue
        seen.add(key)
        clean_maps.append(mp)
    return clean_maps


def get_match_detail(rec: MatchRecord, cache_ttl: Optional[int] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    path = "/matches/%s/%s" % (rec.match_id, rec.slug)
    try:
        status_code, final_url, text = fetch_path(path, cache_ttl=cache_ttl)
        if status_code != 200:
            return None, "Dust2.us detail fetch HTTP %s for %s" % (status_code, path)
        detail = parse_detail_page(text, rec)
        detail["final_url"] = final_url
        return detail, None
    except Exception as exc:
        return None, str(exc)[:300]


def detect_market_type(question: str = "", map_number: Optional[int] = None, map_name: str = "") -> Tuple[str, Optional[int], str]:
    q = question or ""
    detected_map_number = map_number
    detected_map_name = ""
    if detected_map_number is None:
        m = MAP_NUMBER_RE.search(q)
        if m:
            try:
                detected_map_number = int(m.group(1))
            except Exception:
                detected_map_number = None
    for name in MAP_NAMES:
        if re.search(r"\b" + re.escape(name) + r"\b", q, re.I):
            detected_map_name = name
            break
    if map_name:
        detected_map_name = MAP_NAME_LOOKUP.get(map_name.lower(), map_name)
    if detected_map_number is not None or detected_map_name:
        return "map_winner", detected_map_number, detected_map_name
    return "match_winner", None, ""


def resolve_proposed(
    detail: Dict[str, Any],
    proposed: str = "",
    question: str = "",
    map_number: Optional[int] = None,
    map_name: str = "",
) -> Dict[str, Any]:
    market_type, detected_map_number, detected_map_name = detect_market_type(question, map_number, map_name)
    proposed_clean = clean_text(proposed)
    result: Dict[str, Any] = {
        "covered": True,
        "market_type": market_type,
        "proposed": proposed_clean,
        "valid": None,
        "observed_winner": None,
        "observed_score": None,
        "reason": "",
    }

    target: Optional[Dict[str, Any]] = None
    if market_type == "map_winner":
        maps = detail.get("maps") or []
        scored_maps = [m for m in maps if m.get("score1") is not None and m.get("score2") is not None]
        if detected_map_name:
            for m in maps:
                if normalize(m.get("map_name", "")) == normalize(detected_map_name):
                    target = m
                    break
        elif detected_map_number is not None and 1 <= detected_map_number <= len(scored_maps):
            target = scored_maps[detected_map_number - 1]
        elif detected_map_number is not None and 1 <= detected_map_number <= len(maps):
            target = maps[detected_map_number - 1]
        if not target:
            result["valid"] = None
            result["reason"] = "Dust2 detail page did not expose the requested map result yet."
            return result
        winner = target.get("winner")
        result["observed_winner"] = winner
        result["observed_score"] = "%s %s - %s %s" % (
            detail.get("team1"), target.get("score1"), target.get("score2"), detail.get("team2")
        )
        result["map"] = target
    else:
        winner = detail.get("winner")
        result["observed_winner"] = winner
        result["observed_score"] = "%s %s - %s %s" % (
            detail.get("team1"), detail.get("score1"), detail.get("score2"), detail.get("team2")
        )

    if not result.get("observed_winner"):
        result["valid"] = None
        result["reason"] = "Dust2 did not expose a completed winner for this market yet."
        return result

    if not proposed_clean:
        result["reason"] = "Observed winner parsed; no proposed side supplied."
        return result

    result["valid"] = ratio(proposed_clean, result["observed_winner"] or "") >= 0.72
    if result["valid"]:
        result["reason"] = "Dust2 parsed winner matches proposed side."
    else:
        result["reason"] = "Dust2 parsed winner does not match proposed side."
    return result


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return """
    <html><head><title>Dust2.us CS2 API</title></head>
    <body style="font-family: system-ui, sans-serif; max-width: 900px; margin: 40px auto; line-height: 1.5;">
      <h1>Dust2.us CS2 API</h1>
      <p>Unofficial FastAPI/Vercel wrapper for Dust2.us matches and results.</p>
      <ul>
        <li><a href="/v2/health">/v2/health</a></li>
        <li><a href="/v2/matches?q=live%2Bfinished&max_results=10">/v2/matches?q=live+finished&amp;max_results=10</a></li>
        <li><a href="/v2/match/details?q=finished&team1=SINNERS&team2=FlyQuest&max_results=10">/v2/match/details?q=finished&amp;team1=SINNERS&amp;team2=FlyQuest</a></li>
      </ul>
    </body></html>
    """


@app.get("/v2/health")
def health() -> Dict[str, Any]:
    return response_ok(
        {
            "ok": True,
            "source": "dust2.us",
            "base_url": BASE_URL,
            "cache_ttl_seconds": CACHE_TTL_SECONDS,
            "time_ms": now_ms(),
            "python_compatible": "3.9+",
        }
    )


@app.get("/v2/matches")
def matches(
    q: str = Query("all", description="all, live, upcoming, finished/results, or live+finished"),
    team1: str = "",
    team2: str = "",
    search: str = "",
    question: str = "",
    max_results: int = Query(MAX_RESULTS_DEFAULT, ge=1, le=300),
    min_score: float = Query(0.0, ge=0.0, le=1.0),
    include_raw: bool = False,
    cache_ttl: int = Query(CACHE_TTL_SECONDS, ge=0, le=3600),
) -> Dict[str, Any]:
    records, attempts = fetch_records(q, cache_ttl=cache_ttl)
    ranked = filter_and_rank(records, team1=team1, team2=team2, search=search, question=question, min_score=min_score)
    limited = ranked[:max_results]
    return response_ok(
        {
            "status": 200,
            "source": "dust2.us",
            "query": q,
            "filters": {
                "team1": team1,
                "team2": team2,
                "search": search,
                "question": question,
                "max_results": max_results,
                "min_score": min_score,
                "status_filter": query_status_filter_label(q),
            },
            "attempts": attempts,
            "count": len(limited),
            "matches": [match_to_dict(r, include_raw=include_raw) for r in limited],
        }
    )


@app.get("/v2/results")
def results(
    team1: str = "",
    team2: str = "",
    search: str = "",
    question: str = "",
    max_results: int = Query(MAX_RESULTS_DEFAULT, ge=1, le=300),
    min_score: float = Query(0.0, ge=0.0, le=1.0),
    include_raw: bool = False,
    cache_ttl: int = Query(CACHE_TTL_SECONDS, ge=0, le=3600),
) -> Dict[str, Any]:
    records, attempts = fetch_records("finished", cache_ttl=cache_ttl)
    ranked = filter_and_rank(records, team1=team1, team2=team2, search=search, question=question, min_score=min_score)
    limited = ranked[:max_results]
    return response_ok(
        {
            "status": 200,
            "source": "dust2.us",
            "query": "finished",
            "filters": {
                "team1": team1,
                "team2": team2,
                "search": search,
                "question": question,
                "max_results": max_results,
                "min_score": min_score,
                "status_filter": ["finished"],
            },
            "attempts": attempts,
            "count": len(limited),
            "matches": [match_to_dict(r, include_raw=include_raw) for r in limited],
        }
    )


@app.get("/v2/match/details")
def match_details(
    q: str = Query("live+finished", description="Search pool: finished/results, live, upcoming, all, live+finished"),
    team1: str = "",
    team2: str = "",
    search: str = "",
    question: str = "",
    proposed: str = "",
    map_number: Optional[int] = Query(None, ge=1, le=7),
    map_name: str = "",
    max_results: int = Query(10, ge=1, le=50),
    details_limit: int = Query(DETAILS_LIMIT_DEFAULT, ge=0, le=10),
    min_score: float = Query(0.0, ge=0.0, le=1.0),
    include_raw: bool = False,
    cache_ttl: int = Query(CACHE_TTL_SECONDS, ge=0, le=3600),
) -> Dict[str, Any]:
    # This intentionally does NOT require exact team filters. It fetches recent Dust2 lists first,
    # then fuzzy-ranks all candidates, similar to the BO3 wrapper style.
    records, attempts = fetch_records(q, cache_ttl=cache_ttl)
    ranked = filter_and_rank(records, team1=team1, team2=team2, search=search, question=question, min_score=min_score)
    ranked = ranked[:max_results]

    detailed: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    for rec in ranked[:details_limit]:
        detail, err = get_match_detail(rec, cache_ttl=cache_ttl)
        if err or not detail:
            errors.append({"match_id": rec.match_id, "url": rec.url, "error": err or "unknown detail parse error"})
            detailed.append(match_to_dict(rec, include_raw=include_raw))
            continue
        if not include_raw:
            detail.pop("raw_main_lines", None)
            for mp in detail.get("maps") or []:
                mp.pop("raw_window", None)
        detail["fuzzy_score"] = rec.fuzzy_score
        detail["resolution"] = resolve_proposed(
            detail,
            proposed=proposed,
            question=question,
            map_number=map_number,
            map_name=map_name,
        )
        detailed.append(detail)

    # Add remaining non-detailed candidates so the bot can see what else was considered.
    for rec in ranked[details_limit:]:
        detailed.append(match_to_dict(rec, include_raw=include_raw))

    best = detailed[0] if detailed else None
    return response_ok(
        {
            "status": 200,
            "source": "dust2.us",
            "query": q,
            "source_paths": query_to_paths(q),
            "filters": {
                "team1": team1,
                "team2": team2,
                "search": search,
                "question": question,
                "proposed": proposed,
                "map_number": map_number,
                "map_name": map_name,
                "max_results": max_results,
                "details_limit": details_limit,
                "min_score": min_score,
                "status_filter": query_status_filter_label(q),
            },
            "attempts": attempts,
            "count": len(detailed),
            "best": best,
            "matches": detailed,
            "errors": errors,
        }
    )


@app.get("/v2/debug/fetch")
def debug_fetch(
    path: str = Query("/results", description="Dust2 path, e.g. /matches, /results, /matches/2394779/sinners-vs-flyquest"),
    cache_ttl: int = Query(0, ge=0, le=3600),
) -> Dict[str, Any]:
    status_code, final_url, text = fetch_path(path, cache_ttl=cache_ttl)
    return response_ok(
        {
            "status": status_code,
            "url": final_url,
            "chars": len(text),
            "preview": text[:DEBUG_FETCH_CHARS],
        }
    )


@app.get("/v2/debug/parse")
def debug_parse(
    path: str = Query("/results"),
    cache_ttl: int = Query(CACHE_TTL_SECONDS, ge=0, le=3600),
    max_results: int = Query(20, ge=1, le=100),
) -> Dict[str, Any]:
    status_code, final_url, text = fetch_path(path, cache_ttl=cache_ttl)
    records = collect_match_link_texts(text, path if path in {"/matches", "/results"} else "detail")
    return response_ok(
        {
            "status": status_code,
            "url": final_url,
            "count": min(len(records), max_results),
            "matches": [match_to_dict(r, include_raw=True) for r in records[:max_results]],
        }
    )


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=API_PORT)
