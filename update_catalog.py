#!/usr/bin/env python3
"""
Ma Bédéthèque — Synchronisation nocturne du catalogue communautaire (0 € / GitHub Actions)

Ce script tourne 1 fois par nuit sur GitHub Actions :
1. Récupère poliment (avec délai entre requêtes) les prochaines sorties françaises « À paraître »
   sur https://www.librairiebd16.fr/ (BD franco-belges, Mangas, Comics) pour les 90 prochains jours.
2. Écarte automatiquement les rééditions, éditions collector/spéciales, coffrets, intégrales et occasions.
3. Combine les totaux de tomes parus en France depuis `series_watchlist.json` + les sorties détectées.
4. Écrit `docs/releases.json` qui est servi gratuitement par GitHub Pages à tous les téléphones !
"""

from __future__ import annotations

import datetime as dt
import html
import http.cookiejar
import json
import pathlib
import re
import ssl
import time
import unicodedata
import urllib.parse
import urllib.request

BASE_URL = "https://www.librairiebd16.fr"
USER_AGENT = "MaBedethequeCommunitySync/1.0 (+https://github.com/mabedetheque)"

# Menus sur Librairie BD 16 : 8 = BD franco-belges, 9 = Mangas, 13 = Comics
BD16_MENUS = [
    ("8", "BD"),
    ("9", "MANGA"),
    ("13", "COMICS"),
]

REEDITION_PATTERNS = [
    re.compile(r"\breedition\b"),
    re.compile(r"\breed\.?\b"),
    re.compile(r"\bnouvelle\s+edition\b"),
    re.compile(r"\bedition\s+(?:collector|speciale|limitee|luxe|prestige|anniversaire|deluxe|augmentee|definitive|ultime)\b"),
    re.compile(r"\b(?:collector|perfect\s+edition|kanzenban|bunko|full\s+color|deluxe|omnibus)\b"),
    re.compile(r"\b(?:tirage\s+de\s+tete|tirage\s+limite|tirage\s+special)\b"),
    re.compile(r"\bfac[\s-]?simile\b"),
    re.compile(r"\b(?:integrale|coffret|pack|box|compilation|anthologie)\b"),
    re.compile(r"\boccasion\b"),
    re.compile(r"\b(?:hors[\s-]?serie|h\.?s\.?)\b"),
    re.compile(r"\b(?:noir\s+et\s+blanc|n\s*&\s*b|n&b|netb)\b"),
    re.compile(r"\b(?:artbook|databook|guide\s+officiel|calendrier|agenda|poster|ex[\s-]?libris|figurine|coloriage|quizz?)\b"),
]


def strip_accents_lower(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_series_key(text: str) -> str:
    cleaned = strip_accents_lower(text)
    return re.sub(r"[^a-z0-9]+", " ", cleaned).strip()


def is_reedition(title: str, publisher: str = "") -> bool:
    norm = strip_accents_lower(f"{title} {publisher}")
    return any(p.search(norm) for p in REEDITION_PATTERNS)


def extract_volume_number(title: str) -> int | None:
    for pat in (
        r"(?i)\btome\s*0*(\d{1,3})\b",
        r"(?i)\bvol(?:ume)?\.?\s*0*(\d{1,3})\b",
        r"(?i)\bt\.?\s*0*(\d{1,3})\b",
        r"#0*(\d{1,3})\b",
    ):
        m = re.search(pat, title)
        if m:
            return int(m.group(1))
    return None


def extract_series_name(title: str) -> str:
    cleaned = title.strip()
    cleaned = re.sub(r"(?i)\s*[-–]\s*occasion\b.*$", "", cleaned)
    for pat in (
        r"(?i)\s*[-–:]\s*(?:tome|vol(?:ume)?\.?|t\.?)\s*\d+.*$",
        r"(?i)\s+(?:tome|vol(?:ume)?\.?|t\.?)\s*\d+.*$",
        r"\s*#\d+.*$",
        r"(?i)\s*[-–]\s*(?:edition|édition)\b.*$",
    ):
        cleaned = re.sub(pat, "", cleaned)
    left = cleaned.split(" - ")[0].split(" – ")[0].strip()
    if len(left) >= 2:
        cleaned = left
    return cleaned.strip() or title.strip()


def format_title_nicely(raw: str) -> str:
    trimmed = re.sub(r"\s+", " ", html.unescape(raw)).strip()
    letters = [c for c in trimmed if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) > len(letters) * 0.75:
        lower = trimmed.lower()
        lower = lower[0].upper() + lower[1:] if lower else lower
        lower = re.sub(r"(\s[-–]\s)([a-zàâäéèêëîïôöùûüç])", lambda m: m.group(1) + m.group(2).upper(), lower)
        lower = re.sub(r"\btome\b", "Tome", lower)
        lower = re.sub(r"\bt(\d{1,3})\b", lambda m: f"T{m.group(1)}", lower)
        return lower
    return trimmed


def format_name_nicely(raw: str) -> str:
    trimmed = re.sub(r"\s+", " ", html.unescape(raw)).strip()
    letters = [c for c in trimmed if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) > len(letters) * 0.75:
        return " ".join(w[:1].upper() + w[1:].lower() for w in trimmed.split(" ") if w)
    return trimmed


def fetch_upcoming_for_menu(opener: urllib.request.OpenerDirector, menu_id: str, media_type: str, start_fr: str, end_fr: str) -> list[dict]:
    req_form = urllib.request.Request(f"{BASE_URL}/search_advanced", headers={"User-Agent": USER_AGENT})
    with opener.open(req_form, timeout=20) as resp:
        form_html = resp.read().decode("utf-8", errors="replace")

    tok_match = re.search(r'id="search_advanced__token"[^>]*value="([^"]+)"', form_html)
    if not tok_match:
        return []
    token = tok_match.group(1)

    data = urllib.parse.urlencode(
        {
            "search_advanced[menu]": menu_id,
            "search_advanced[start_date]": start_fr,
            "search_advanced[end_date]": end_fr,
            "search_advanced[_token]": token,
        }
    ).encode("utf-8")

    req_post = urllib.request.Request(
        f"{BASE_URL}/transformadvancedsearch",
        data=data,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with opener.open(req_post, timeout=25) as resp:
        result_html = resp.read().decode("utf-8", errors="replace")

    chunks = result_html.split('<div class="single-products">')[1:]
    items: list[dict] = []

    for chunk in chunks[:24]:
        link_m = re.search(r'href="(/product/show/(\d+)/[^"]+)"', chunk)
        if not link_m:
            continue
        rel_path, url_code = link_m.group(1), link_m.group(2)
        title_m = re.search(r'<p[^>]*class="title-caption"[^>]*>\s*<b>(.*?)</b>', chunk, re.I | re.S)
        if not title_m:
            continue
        raw_title = re.sub(r"<[^>]+>", "", title_m.group(1)).strip()
        title = format_title_nicely(raw_title)

        img_m = re.search(r'<img[^>]+src="([^"]+/media/cache/[^"]+)"', chunk, re.I)
        cover_url = img_m.group(1) if img_m else ""
        if cover_url.startswith("/"):
            cover_url = BASE_URL + cover_url

        isbn = url_code if url_code.startswith(("978", "979")) else ""
        if not isbn and cover_url:
            isbn_m = re.search(r"(97[89]\d{10})", cover_url)
            if isbn_m:
                isbn = isbn_m.group(1)

        author = ""
        publisher = ""
        detail_m = re.search(r'<div[^>]*class=["\']?product-detail-container["\']?[^>]*>(.*?)</div>', chunk, re.I | re.S)
        if detail_m:
            ps = [
                re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
                for m in re.finditer(r"<p(?:\s[^>]*)?>(.*?)</p>", detail_m.group(1), re.I | re.S)
            ]
            ps = [p for p in ps if p]
            if len(ps) >= 2:
                author = format_name_nicely(ps[1])
            if len(ps) >= 3:
                publisher = format_name_nicely(ps[2])

        if is_reedition(title, publisher):
            continue

        vol_num = extract_volume_number(title)
        series_name = extract_series_name(title)
        items.append(
            {
                "seriesKey": normalize_series_key(series_name),
                "seriesName": series_name,
                "volumeNumber": vol_num,
                "title": title,
                "authors": author,
                "publisher": publisher,
                "mediaType": media_type,
                "releaseDate": "",
                "isbn": isbn,
                "coverUrl": cover_url,
                "bd16Url": BASE_URL + rel_path,
            }
        )

    return items


def fetch_exact_release_date(opener: urllib.request.OpenerDirector, product_url: str) -> str:
    try:
        req = urllib.request.Request(product_url, headers={"User-Agent": USER_AGENT})
        with opener.open(req, timeout=15) as resp:
            page_html = resp.read().decode("utf-8", errors="replace")
        m = re.search(
            r'<div[^>]*class="name"[^>]*>\s*Date de parution\s*</div>\s*<div[^>]*class="value"[^>]*>\s*(\d{2})/(\d{2})/(\d{4})\s*</div>',
            page_html,
            re.I | re.S,
        )
        if m:
            day, month, year = m.group(1), m.group(2), m.group(3)
            return f"{year}-{month}-{day}"
    except Exception:
        pass
    return ""


def main() -> None:
    root = pathlib.Path(__file__).resolve().parent
    watchlist_path = root / "series_watchlist.json"
    out_path = root / "docs" / "releases.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    watchlist_data = json.loads(watchlist_path.read_text(encoding="utf-8"))
    series_map: dict[str, dict] = {}
    for entry in watchlist_data.get("series", []):
        name = entry["seriesName"].strip()
        key = normalize_series_key(name)
        series_map[key] = {
            "seriesKey": key,
            "seriesName": name,
            "mediaType": entry.get("mediaType", "BD"),
            "publishedVolumes": int(entry.get("publishedVolumes", 0)),
            "isCompleted": bool(entry.get("isCompleted", False)),
        }

    cj = http.cookiejar.CookieJar()
    try:
        import certifi
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ssl_ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        urllib.request.HTTPSHandler(context=ssl_ctx),
    )

    today = dt.date.today()
    end_date = today + dt.timedelta(days=90)
    start_fr = today.strftime("%d/%m/%Y")
    end_fr = end_date.strftime("%d/%m/%Y")

    upcoming_all: list[dict] = []
    seen_isbns: set[str] = set()

    for menu_id, media_type in BD16_MENUS:
        try:
            fetched = fetch_upcoming_for_menu(opener, menu_id, media_type, start_fr, end_fr)
            print(f"[BD16] Menu {media_type}: {len(fetched)} sorties candidates")
            for item in fetched:
                dedup = item["isbn"] or item["title"].lower()
                if dedup in seen_isbns:
                    continue
                seen_isbns.add(dedup)
                upcoming_all.append(item)
            time.sleep(0.8)
        except Exception as exc:
            print(f"[WARN] Menu {media_type} erreur: {exc}")

    # Enrich release date politely on up to 36 upcoming entries
    today_iso = today.isoformat()
    enriched_upcoming: list[dict] = []
    for item in upcoming_all[:36]:
        rel_date = fetch_exact_release_date(opener, item["bd16Url"])
        item["releaseDate"] = rel_date or (today + dt.timedelta(days=14)).isoformat()
        # Keep items with releaseDate >= today
        if item["releaseDate"] >= today_iso:
            enriched_upcoming.append(item)
            # If this upcoming volume is N for a known series, publishedVolumes is at least N - 1
            vol = item.get("volumeNumber")
            skey = item["seriesKey"]
            if vol and vol > 1 and skey in series_map:
                if series_map[skey]["publishedVolumes"] < vol - 1:
                    series_map[skey]["publishedVolumes"] = vol - 1
        time.sleep(0.35)

    enriched_upcoming.sort(key=lambda x: (x["releaseDate"], x["seriesName"].lower()))

    payload = {
        "schemaVersion": 1,
        "generatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sourceLabel": "Catalogue communautaire Ma Bédéthèque (Librairie BD 16)",
        "series": sorted(series_map.values(), key=lambda x: x["seriesName"].lower()),
        "upcoming": enriched_upcoming,
    }

    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] {out_path} généré : {len(payload['series'])} séries, {len(payload['upcoming'])} à paraître.")


if __name__ == "__main__":
    main()
