#!/usr/bin/env python3
"""
Ma Bédéthèque — Synchronisation nocturne 100 % autonome (0 € / GitHub Actions)

Ce script tourne 1 fois par nuit sur GitHub Actions sans aucune intervention manuelle :
1. Charge l'historique existant de `docs/releases.json` afin de ne jamais perdre une série
   déjà découverte par le passé.
2. Charge `series_watchlist.json` comme socle complémentaire (utile pour les BD classiques).
3. Importe automatiquement les totaux officiels de ~300 séries Manga populaires via AniList
   (gratuit, sans clé API).
4. Interroge poliment Librairie BD 16 sur les sorties récentes (60 derniers jours) et
   « À paraître » (90 prochains jours) pour BD franco-belges, BD jeunesse, Mangas et Comics :
   - Écarte automatiquement rééditions, éditions collector/spéciales, coffrets, intégrales et occasions.
   - Découvre et enregistre AUTOMATIQUEMENT toute nouvelle série rencontrée !
   - Met à jour le nombre de tomes déjà parus (`publishedVolumes`) et le calendrier `upcoming`.
5. Écrit `docs/releases.json` servi gratuitement par GitHub Pages à tous les téléphones !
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
import xml.etree.ElementTree as ET

BASE_URL = "https://www.librairiebd16.fr"
ANILIST_URL = "https://graphql.anilist.co"
BD16_YOUTUBE_CHANNEL_ID = "UCXm1d9rPA6pSyOcTJ4TjiNQ"
YOUTUBE_RSS_URL = f"https://www.youtube.com/feeds/videos.xml?channel_id={BD16_YOUTUBE_CHANNEL_ID}"
USER_AGENT = "MaBedethequeCommunitySync/2.0 (+https://github.com/Ratm781/mabedetheque-catalog)"

# Menus sur Librairie BD 16 :
# 8 = BD franco-belges, 42 = BD jeunesse, 9 = Mangas, 13 = Comics
BD16_MENUS = [
    ("8", "BD"),
    ("42", "BD"),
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
    re.compile(r"\b(?:artbook|databook|guide\s+officiel|calendrier|agenda|poster|ex[\s-]?libris|figurine|coloriage|quizz?|magazine)\b"),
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
        r"(?<!\d)-\s*0*(\d{1,3})\s*-(?!\d)",
    ):
        m = re.search(pat, title)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 300:
                return val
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


def merge_series_entry(
    series_map: dict[str, dict],
    series_name: str,
    media_type: str,
    published_volumes: int,
    is_completed: bool = False,
    prefer_name: bool = False,
) -> None:
    clean_name = series_name.strip()
    key = normalize_series_key(clean_name)
    if len(key) < 2 or published_volumes <= 0:
        return

    existing = series_map.get(key)
    if existing is None:
        series_map[key] = {
            "seriesKey": key,
            "seriesName": clean_name,
            "mediaType": media_type,
            "publishedVolumes": published_volumes,
            "isCompleted": is_completed,
        }
    else:
        if prefer_name:
            existing["seriesName"] = clean_name
            existing["mediaType"] = media_type
        if published_volumes > existing["publishedVolumes"]:
            existing["publishedVolumes"] = published_volumes
        if is_completed:
            existing["isCompleted"] = True


def fetch_anilist_popular_mangas(ssl_ctx: ssl.SSLContext, pages: int = 6) -> list[dict]:
    """
    Fetches top popular manga series from AniList (free GraphQL API, no key)
    that have an official volume count (`volumes > 0`).
    6 pages * 50 items = up to 300 manga series automatically populated!
    """
    query = """
    query ($page: Int) {
      Page(page: $page, perPage: 50) {
        media(type: MANGA, sort: POPULARITY_DESC, format: MANGA) {
          title { romaji english }
          volumes
          status
        }
      }
    }
    """
    discovered: list[dict] = []
    for page in range(1, pages + 1):
        try:
            payload = json.dumps({"query": query, "variables": {"page": page}}).encode("utf-8")
            req = urllib.request.Request(
                ANILIST_URL,
                data=payload,
                headers={
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20, context=ssl_ctx) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            media_list = data.get("data", {}).get("Page", {}).get("media", [])
            for m in media_list:
                volumes = m.get("volumes")
                if not volumes or not isinstance(volumes, int) or volumes <= 0:
                    continue
                titles = m.get("title") or {}
                english = (titles.get("english") or "").strip()
                romaji = (titles.get("romaji") or "").strip()
                is_finished = m.get("status") == "FINISHED"

                # Register both English and Romaji keys if different so searches match either title
                primary = english or romaji
                if primary:
                    discovered.append({"name": primary, "volumes": volumes, "completed": is_finished})
                if romaji and english and normalize_series_key(romaji) != normalize_series_key(english):
                    discovered.append({"name": romaji, "volumes": volumes, "completed": is_finished})
            time.sleep(0.5)
        except Exception as exc:
            print(f"[WARN] AniList page {page}: {exc}")
            break
    print(f"[AniList] {len(discovered)} entrées manga avec nombre de tomes récupérées.")
    return discovered


def fetch_bd16_range_for_menu(
    opener: urllib.request.OpenerDirector,
    menu_id: str,
    media_type: str,
    start_fr: str,
    end_fr: str,
) -> list[dict]:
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


def fetch_youtube_description_reviews(ssl_ctx: ssl.SSLContext) -> list[dict]:
    """
    Reads the official YouTube RSS feed for Librairie BD 16 (free, no API key)
    and extracts every direct `librairiebd16.fr/product/show/{ISBN}` review link
    mentioned in recent video descriptions.
    """
    reviews: list[dict] = []
    try:
        req = urllib.request.Request(YOUTUBE_RSS_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20, context=ssl_ctx) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        ns = {
            "atom": "http://www.w3.org/2005/Atom",
            "yt": "http://www.youtube.com/xml/schemas/2015",
            "media": "http://search.yahoo.com/mrss/",
        }
        link_pat = re.compile(
            r"(?im)^([^\n:]{2,100}?)\s*:\s*https?://(?:www\.)?librairiebd16\.fr/product/show/(\d{10,13})/([^\s]+)"
        )
        fallback_link_pat = re.compile(
            r"https?://(?:www\.)?librairiebd16\.fr/product/show/(\d{10,13})/([a-z0-9\-]+)",
            re.I,
        )

        for entry in root.findall("atom:entry", ns)[:15]:
            vid_el = entry.find("yt:videoId", ns)
            title_el = entry.find("atom:title", ns)
            pub_el = entry.find("atom:published", ns)
            desc_el = entry.find("media:group/media:description", ns)
            if vid_el is None or desc_el is None or not desc_el.text:
                continue

            video_id = (vid_el.text or "").strip()
            video_title = (title_el.text or "").strip() if title_el is not None else ""
            video_date = (pub_el.text or "")[:10] if pub_el is not None else ""
            desc = desc_el.text or ""

            matched_isbns: set[str] = set()
            for m in link_pat.finditer(desc):
                raw_label, isbn, _slug = m.group(1).strip(" -•*"), m.group(2), m.group(3)
                if raw_label.lower().startswith(("http", "notre site", "tous nos")):
                    continue
                matched_isbns.add(isbn)
                series_name = extract_series_name(raw_label)
                reviews.append(
                    {
                        "videoId": video_id,
                        "videoTitle": video_title,
                        "videoDate": video_date,
                        "timestampSeconds": 0,
                        "timestampLabel": "",
                        "isbn": isbn,
                        "seriesKey": normalize_series_key(series_name),
                        "bookTitle": raw_label,
                        "context": "Chronique Librairie BD 16",
                    }
                )

            for m in fallback_link_pat.finditer(desc):
                isbn, slug = m.group(1), m.group(2)
                if isbn in matched_isbns:
                    continue
                guessed_title = slug.replace("-", " ").strip().capitalize()
                series_name = extract_series_name(guessed_title)
                reviews.append(
                    {
                        "videoId": video_id,
                        "videoTitle": video_title,
                        "videoDate": video_date,
                        "timestampSeconds": 0,
                        "timestampLabel": "",
                        "isbn": isbn,
                        "seriesKey": normalize_series_key(series_name),
                        "bookTitle": guessed_title,
                        "context": "Chronique Librairie BD 16",
                    }
                )
        print(f"[YouTube RSS] {len(reviews)} liens chroniques BD 16 extraits des descriptions.")
    except Exception as exc:
        print(f"[WARN] YouTube RSS: {exc}")
    return reviews


def merge_video_reviews(existing_list: list[dict], incoming_list: list[dict]) -> list[dict]:
    by_key: dict[tuple[str, str], dict] = {}
    for item in existing_list + incoming_list:
        vid = (item.get("videoId") or "").strip()
        ident = (item.get("isbn") or "").strip() or (item.get("seriesKey") or "").strip()
        if not vid or not ident:
            continue
        k = (vid, ident)
        prev = by_key.get(k)
        # Prefer entries that have an exact timestampSeconds > 0
        if prev is None or (int(item.get("timestampSeconds", 0)) > int(prev.get("timestampSeconds", 0))):
            by_key[k] = {
                "videoId": vid,
                "videoTitle": (item.get("videoTitle") or "").strip(),
                "videoDate": (item.get("videoDate") or "").strip(),
                "timestampSeconds": int(item.get("timestampSeconds", 0)),
                "timestampLabel": (item.get("timestampLabel") or "").strip(),
                "isbn": (item.get("isbn") or "").strip(),
                "seriesKey": (item.get("seriesKey") or normalize_series_key(item.get("bookTitle", ""))).strip(),
                "bookTitle": (item.get("bookTitle") or "").strip(),
                "context": (item.get("context") or "Chronique Librairie BD 16").strip(),
            }
    return sorted(by_key.values(), key=lambda x: (x["videoDate"], -x["timestampSeconds"]), reverse=True)


def main() -> None:
    root = pathlib.Path(__file__).resolve().parent
    watchlist_path = root / "series_watchlist.json"
    reviews_seed_path = root / "video_reviews_seed.json"
    out_path = root / "docs" / "releases.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    series_map: dict[str, dict] = {}
    existing_reviews: list[dict] = []

    # 1. Preserve all previously auto-discovered series & video reviews from existing docs/releases.json
    if out_path.exists():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            existing_reviews = prev.get("videoReviews", [])
            for entry in prev.get("series", []):
                merge_series_entry(
                    series_map,
                    series_name=entry.get("seriesName", ""),
                    media_type=entry.get("mediaType", "BD"),
                    published_volumes=int(entry.get("publishedVolumes", 0)),
                    is_completed=bool(entry.get("isCompleted", False)),
                )
            print(f"[Cache] {len(series_map)} séries et {len(existing_reviews)} chroniques conservées.")
        except Exception as exc:
            print(f"[WARN] Impossible de lire l'historique existant: {exc}")

    if reviews_seed_path.exists():
        try:
            seed_reviews = json.loads(reviews_seed_path.read_text(encoding="utf-8")).get("videoReviews", [])
            existing_reviews = merge_video_reviews(existing_reviews, seed_reviews)
        except Exception as exc:
            print(f"[WARN] Impossible de lire video_reviews_seed.json: {exc}")

    # 2. Load optional watchlist overrides (curated French BD/Manga totals)
    if watchlist_path.exists():
        watchlist_data = json.loads(watchlist_path.read_text(encoding="utf-8"))
        for entry in watchlist_data.get("series", []):
            merge_series_entry(
                series_map,
                series_name=entry["seriesName"],
                media_type=entry.get("mediaType", "BD"),
                published_volumes=int(entry.get("publishedVolumes", 0)),
                is_completed=bool(entry.get("isCompleted", False)),
                prefer_name=True,
            )

    try:
        import certifi
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ssl_ctx = ssl.create_default_context()

    # 3. Auto-import ~300 popular manga series volume counts from AniList
    for manga in fetch_anilist_popular_mangas(ssl_ctx, pages=6):
        merge_series_entry(
            series_map,
            series_name=manga["name"],
            media_type="MANGA",
            published_volumes=manga["volumes"],
            is_completed=manga["completed"],
            prefer_name=False,
        )

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        urllib.request.HTTPSHandler(context=ssl_ctx),
    )

    today = dt.date.today()
    today_iso = today.isoformat()

    # 4A. Auto-discover recently published French BD/Manga/Comics (last 60 days)
    recent_start_fr = (today - dt.timedelta(days=60)).strftime("%d/%m/%Y")
    today_fr = today.strftime("%d/%m/%Y")
    for menu_id, media_type in BD16_MENUS:
        try:
            recent = fetch_bd16_range_for_menu(opener, menu_id, media_type, recent_start_fr, today_fr)
            for item in recent:
                vol = item.get("volumeNumber")
                if vol and vol >= 1:
                    merge_series_entry(
                        series_map,
                        series_name=item["seriesName"],
                        media_type=media_type,
                        published_volumes=vol,
                    )
            time.sleep(0.7)
        except Exception as exc:
            print(f"[WARN] Sorties récentes {media_type}: {exc}")

    # 4B. Auto-discover upcoming French releases ("À paraître" - next 90 days)
    end_fr = (today + dt.timedelta(days=90)).strftime("%d/%m/%Y")
    upcoming_candidates: list[dict] = []
    seen_isbns: set[str] = set()

    for menu_id, media_type in BD16_MENUS:
        try:
            fetched = fetch_bd16_range_for_menu(opener, menu_id, media_type, today_fr, end_fr)
            print(f"[BD16] À paraître {media_type} (menu {menu_id}): {len(fetched)} candidats")
            for item in fetched:
                dedup = item["isbn"] or item["title"].lower()
                if dedup in seen_isbns:
                    continue
                seen_isbns.add(dedup)
                upcoming_candidates.append(item)
            time.sleep(0.8)
        except Exception as exc:
            print(f"[WARN] À paraître {media_type}: {exc}")

    # Enrich exact release date politely (up to 48 upcoming entries)
    enriched_upcoming: list[dict] = []
    for item in upcoming_candidates[:48]:
        rel_date = fetch_exact_release_date(opener, item["bd16Url"])
        item["releaseDate"] = rel_date or (today + dt.timedelta(days=14)).isoformat()
        vol = item.get("volumeNumber")

        if item["releaseDate"] >= today_iso:
            enriched_upcoming.append(item)
            # Auto-discover series from upcoming volume N -> at least N-1 volumes already published!
            if vol and vol > 1:
                merge_series_entry(
                    series_map,
                    series_name=item["seriesName"],
                    media_type=item["mediaType"],
                    published_volumes=vol - 1,
                )
        elif vol and vol >= 1:
            # Already released! Update publishedVolumes to vol
            merge_series_entry(
                series_map,
                series_name=item["seriesName"],
                media_type=item["mediaType"],
                published_volumes=vol,
            )
        time.sleep(0.3)

    enriched_upcoming.sort(key=lambda x: (x["releaseDate"], x["seriesName"].lower()))

    # 5. Extract new video reviews from Librairie BD 16 YouTube RSS feed
    rss_reviews = fetch_youtube_description_reviews(ssl_ctx)
    all_reviews = merge_video_reviews(existing_reviews, rss_reviews)

    payload = {
        "schemaVersion": 1,
        "generatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sourceLabel": "Catalogue auto Ma Bédéthèque (BD 16 + AniList + YouTube)",
        "series": sorted(series_map.values(), key=lambda x: x["seriesName"].lower()),
        "upcoming": enriched_upcoming,
        "videoReviews": all_reviews,
    }

    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] {out_path} généré : {len(payload['series'])} séries, {len(payload['upcoming'])} à paraître, {len(payload['videoReviews'])} chroniques YouTube.")


if __name__ == "__main__":
    main()
