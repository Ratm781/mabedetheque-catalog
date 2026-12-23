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

# Liste des chaînes YouTube analysées automatiquement chaque nuit.
# Tu peux ajouter d'autres chaînes BD / Manga / Comics ici : ("Nom affiché", "Channel ID UC...")
YOUTUBE_CHANNELS = [
    ("Librairie BD 16", "UCXm1d9rPA6pSyOcTJ4TjiNQ"),
]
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
    re.compile(r"\bedition\s+(?:collector|speciale|limitee|luxe|anniversaire|augmentee|definitive|ultime|\d+\s+ans)\b"),
    re.compile(r"\b(?:collector|prix\s+decouverte|omnibus)\b"),
    re.compile(r"\b(?:tirage\s+de\s+tete|tirage\s+limite|tirage\s+special)\b"),
    re.compile(r"\bfac[\s-]?simile\b"),
    re.compile(r"\b(?:integrale|coffret|pack|box|compilation|anthologie)\b"),
    re.compile(r"\boccasion\b"),
    re.compile(r"\b(?:hors[\s-]?serie|h\.?s\.?)\b"),
    re.compile(r"\b(?:noir\s+et\s+blanc|n\s*&\s*b|n&b|netb)\b"),
    re.compile(r"\b(?:artbook|databook|fanbook|guide\s+officiel|calendrier|agenda|poster|ex[\s-]?libris|figurine|coloriage|quizz?|magazine)\b"),
]


def strip_accents_lower(text: str) -> str:
    expanded = (
        (text or "")
        .replace("œ", "oe")
        .replace("Œ", "oe")
        .replace("æ", "ae")
        .replace("Æ", "ae")
        .replace("ß", "ss")
    )
    nfkd = unicodedata.normalize("NFKD", expanded.lower())
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_series_key(text: str) -> str:
    cleaned = strip_accents_lower(text)
    return re.sub(r"[^a-z0-9]+", " ", cleaned).strip()


def is_reedition(title: str, publisher: str = "") -> bool:
    norm = strip_accents_lower(f"{title} {publisher}")
    # Ignore bookstore gift bonus note like "(EX-LIBRIS BD16 OFFERT !)" on regular volumes
    norm = re.sub(r"\([^)]*ex[\s-]?libris[^)]*offert[^)]*\)", " ", norm)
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


DISTINCT_EDITION_TAGS = [
    (re.compile(r"(?i)\b(?:perfect\s+(?:[eé]dition|[eé]d\.?)|[eé]dition\s+perfect)\b"), "Perfect Edition"),
    (re.compile(r"(?i)\b(?:[eé]dition\s+)?deluxe\b"), "Deluxe"),
    (re.compile(r"(?i)\bkanzenban\b"), "Kanzenban"),
    (re.compile(r"(?i)\bbunko\b"), "Bunko"),
    (re.compile(r"(?i)\bstar\s+[eé]dition\b"), "Star Edition"),
    (re.compile(r"(?i)\bfull\s+color\b"), "Full Color"),
    (re.compile(r"(?i)\b[eé]dition\s+prestige\b"), "Édition Prestige"),
    (re.compile(r"(?i)\b(?:[eé]dition\s+double|double\s+tome|2\s+en\s+1|3\s+en\s+1)\b"), "Édition Double"),
    (re.compile(r"(?i)\b(?:nouvelle\s+[eé]dition|nouv\.?\s*[eé]d\.?)\b"), "Nouvelle Édition"),
    (re.compile(r"(?i)\bancienne\s+[eé]dition\b"), "Ancienne Édition"),
]


def extract_edition_tag(title: str) -> str | None:
    for rx, label in DISTINCT_EDITION_TAGS:
        if rx.search(title):
            return label
    return None


def extract_series_name(title: str) -> str:
    edition_tag = extract_edition_tag(title)
    cleaned = title.strip()
    cleaned = re.sub(r"(?i)\s*[-–]\s*occasion\b.*$", "", cleaned)
    cleaned = re.sub(r"(?i)\s*\([^)]*(?:prix\s+d[eé]couverte|ex[\s-]?libris|offert|collector|limit[eé]e?|sp[eé]ciale?)[^)]*\)", "", cleaned)
    cleaned = re.sub(r"(?i)\s*[-–]\s*[eé]dition\s+\d+\s+ans\b.*$", "", cleaned)
    if edition_tag:
        for rx, _ in DISTINCT_EDITION_TAGS:
            cleaned = re.sub(r"(?i)\s*[-–:]?\s*" + rx.pattern.replace("(?i)", ""), " ", cleaned)
    for pat in (
        r"(?i)\s*[-–:]\s*(?:tome|vol(?:ume)?\.?|t\.?)\s*\d+.*$",
        r"(?i)\s+(?:tome|vol(?:ume)?\.?|t\.?)\s*\d+.*$",
        r"\s*#\d+.*$",
        r"\s*-\s*0*\d{1,3}\s*-.*$",
        r"(?i)\s*[-–]\s*(?:[eé]dition|int[eé]grale|coffret)\b.*$",
    ):
        cleaned = re.sub(pat, "", cleaned)
    base = re.sub(r"\s+", " ", cleaned).strip(" -–") or title.strip()
    return f"{base} - {edition_tag}" if edition_tag else base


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
    Fetches classic COMPLETED manga series from AniList (ended >= 3 years ago in Japan so French
    editions have caught up!) to avoid polluting French catalogs with ahead-of-France Japanese counts
    like Sakamoto Days (31 JP vs 23 FR) or Ao Ashi (40 JP vs 37 FR).
    """
    cutoff_year = dt.date.today().year - 3
    query = """
    query ($page: Int) {
      Page(page: $page, perPage: 50) {
        media(type: MANGA, sort: POPULARITY_DESC, format: MANGA, status: FINISHED) {
          title { romaji english }
          volumes
          status
          endDate { year }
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
                end_year = (m.get("endDate") or {}).get("year")
                if not volumes or not isinstance(volumes, int) or volumes <= 0:
                    continue
                if not end_year or int(end_year) > cutoff_year:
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
    print(f"[AniList] {len(discovered)} entrées manga classiques terminées (<= {cutoff_year}) récupérées.")
    return discovered


def parse_bd16_listing_page(result_html: str, media_type: str) -> list[dict]:
    chunks = result_html.split('<div class="single-products">')[1:]
    items: list[dict] = []

    for chunk in chunks:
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

        # Exact release date directly from the search card ("Disponible le DD/MM/YYYY")!
        rel_date = ""
        date_m = re.search(r"Disponible\s+le\s+(\d{2})/(\d{2})/(\d{4})", chunk, re.I)
        if date_m:
            rel_date = f"{date_m.group(3)}-{date_m.group(2)}-{date_m.group(1)}"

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
                "releaseDate": rel_date,
                "isbn": isbn,
                "coverUrl": cover_url,
                "bd16Url": BASE_URL + rel_path,
            }
        )

    return items


def detect_total_pages(result_html: str) -> int:
    # Check dropdown <select id="page_number_page"> options first (exact max page!)
    select_m = re.search(r'<select[^>]*id="page_number_page"[^>]*>(.*?)</select>', result_html, re.I | re.S)
    if select_m:
        nums = [int(v) for v in re.findall(r'value="(\d+)"', select_m.group(1))]
        if nums:
            return max(nums)
    # Fallback: scan pagination links /product/search/{hash}/{page}
    nums = [int(v) for v in re.findall(r'/product/search/[a-f0-9]+/(\d+)"', result_html, re.I)]
    return max(nums) if nums else 1


def fetch_bd16_range_for_menu(
    opener: urllib.request.OpenerDirector,
    menu_id: str,
    media_type: str,
    start_fr: str,
    end_fr: str,
    max_pages: int = 25,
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
        search_base_url = resp.geturl().rstrip("/")
        page1_html = resp.read().decode("utf-8", errors="replace")

    all_items = parse_bd16_listing_page(page1_html, media_type)
    total_pages = min(detect_total_pages(page1_html), max_pages)

    if total_pages > 1 and "/product/search/" in search_base_url:
        for page_num in range(2, total_pages + 1):
            page_html = ""
            for attempt in range(2):
                try:
                    time.sleep(0.35 if attempt == 0 else 1.5)
                    page_url = f"{search_base_url}/{page_num}"
                    req_page = urllib.request.Request(page_url, headers={"User-Agent": USER_AGENT})
                    with opener.open(req_page, timeout=25) as resp:
                        page_html = resp.read().decode("utf-8", errors="replace")
                    break
                except Exception as exc:
                    if attempt == 1:
                        print(f"[WARN] Page {page_num}/{total_pages} menu {menu_id}: {exc}")
            if not page_html:
                continue
            if '<div class="single-products">' not in page_html:
                break
            page_items = parse_bd16_listing_page(page_html, media_type)
            all_items.extend(page_items)

    print(f"[BD16] Menu {menu_id} ({media_type}) {start_fr}->{end_fr}: {total_pages} page(s), {len(all_items)} titres")
    return all_items


def fetch_bd16_series_live_status(
    opener: urllib.request.OpenerDirector,
    series_name: str,
    media_type: str,
    today_iso: str,
    max_pages: int = 4,
) -> tuple[int | None, list[dict]]:
    """
    Searches Librairie BD 16 directly for [series_name] to get:
      1. The exact highest volume ALREADY PUBLISHED in France (excluding re-editions & future pre-orders)
      2. Any upcoming French volume cards (releaseDate >= today_iso) for this series
    """
    req_home = urllib.request.Request(f"{BASE_URL}/", headers={"User-Agent": USER_AGENT})
    with opener.open(req_home, timeout=15) as resp:
        home_html = resp.read().decode("utf-8", errors="replace")
    tok_m = re.search(r'name="search_simple\[_token\]"[^>]*value="([^"]+)"', home_html) or re.search(
        r'id="search_simple__token"[^>]*value="([^"]+)"', home_html
    )
    if not tok_m:
        return None, []
    token = tok_m.group(1)

    data = urllib.parse.urlencode(
        {"search_simple[term]": series_name, "search_simple[_token]": token}
    ).encode("utf-8")
    req_post = urllib.request.Request(
        f"{BASE_URL}/transformsearch",
        data=data,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with opener.open(req_post, timeout=20) as resp:
        search_base_url = resp.geturl().rstrip("/")
        page1_html = resp.read().decode("utf-8", errors="replace")

    all_items = parse_bd16_listing_page(page1_html, media_type)
    total_pages = min(detect_total_pages(page1_html), max_pages)
    if total_pages > 1 and "/product/search/" in search_base_url:
        for page_num in range(2, total_pages + 1):
            try:
                time.sleep(0.25)
                req_page = urllib.request.Request(f"{search_base_url}/{page_num}", headers={"User-Agent": USER_AGENT})
                with opener.open(req_page, timeout=15) as resp:
                    page_html = resp.read().decode("utf-8", errors="replace")
                if '<div class="single-products">' not in page_html:
                    break
                all_items.extend(parse_bd16_listing_page(page_html, media_type))
            except Exception:
                continue

    target_key = normalize_series_key(series_name)
    max_published: int | None = None
    upcoming_found: list[dict] = []

    for item in all_items:
        if item["seriesKey"] != target_key:
            continue
        vol = item.get("volumeNumber")
        if not vol or vol <= 0:
            continue
        rel_date = item.get("releaseDate") or ""
        if rel_date and rel_date >= today_iso:
            upcoming_found.append(item)
        else:
            if max_published is None or vol > max_published:
                max_published = vol

    return max_published, upcoming_found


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
    Reads the official YouTube RSS feeds for all configured channels in YOUTUBE_CHANNELS
    (free, no API key) and extracts every direct `librairiebd16.fr/product/show/{ISBN}`
    review link mentioned in recent video descriptions.
    Supports multiple videos & multiple channels per album!
    """
    reviews: list[dict] = []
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

    for channel_name, channel_id in YOUTUBE_CHANNELS:
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        try:
            req = urllib.request.Request(rss_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=20, context=ssl_ctx) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)

            channel_count = 0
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
                            "channelName": channel_name,
                            "videoId": video_id,
                            "videoTitle": video_title,
                            "videoDate": video_date,
                            "timestampSeconds": 0,
                            "timestampLabel": "",
                            "isbn": isbn,
                            "seriesKey": normalize_series_key(series_name),
                            "bookTitle": raw_label,
                            "context": f"Chronique {channel_name}",
                        }
                    )
                    channel_count += 1

                for m in fallback_link_pat.finditer(desc):
                    isbn, slug = m.group(1), m.group(2)
                    if isbn in matched_isbns:
                        continue
                    guessed_title = slug.replace("-", " ").strip().capitalize()
                    series_name = extract_series_name(guessed_title)
                    reviews.append(
                        {
                            "channelName": channel_name,
                            "videoId": video_id,
                            "videoTitle": video_title,
                            "videoDate": video_date,
                            "timestampSeconds": 0,
                            "timestampLabel": "",
                            "isbn": isbn,
                            "seriesKey": normalize_series_key(series_name),
                            "bookTitle": guessed_title,
                            "context": f"Chronique {channel_name}",
                        }
                    )
                    channel_count += 1
            print(f"[YouTube RSS] {channel_name}: {channel_count} liens chroniques extraits.")
        except Exception as exc:
            print(f"[WARN] YouTube RSS ({channel_name}): {exc}")
    return reviews


def merge_video_reviews(existing_list: list[dict], incoming_list: list[dict]) -> list[dict]:
    """
    Cleans, normalizes, enriches ISBNs, and deduplicates video reviews to 1 entry per (video, work)
    using `clean_video_reviews.clean_reviews` so nightly syncs stay coherent and noise-free.
    """
    try:
        from clean_video_reviews import clean_reviews

        cleaned, _stats = clean_reviews(existing_list + incoming_list)
        return cleaned
    except Exception:
        pass

    precise_pairs: set[tuple[str, str]] = set()
    for item in existing_list + incoming_list:
        vid = (item.get("videoId") or "").strip()
        ident = (item.get("isbn") or "").strip() or (item.get("seriesKey") or "").strip()
        if vid and ident and int(item.get("timestampSeconds", 0)) > 0:
            precise_pairs.add((vid, ident))

    by_key: dict[tuple[str, str, int], dict] = {}
    for item in existing_list + incoming_list:
        vid = (item.get("videoId") or "").strip()
        ident = (item.get("isbn") or "").strip() or (item.get("seriesKey") or "").strip()
        ts = int(item.get("timestampSeconds", 0))
        if not vid or not ident:
            continue
        if ts == 0 and (vid, ident) in precise_pairs:
            continue

        k = (vid, ident)
        prev = by_key.get(k)
        if prev is None or (prev["timestampSeconds"] == 0 and ts > 0):
            by_key[k] = {
                "channelName": (item.get("channelName") or "Librairie BD 16").strip(),
                "videoId": vid,
                "videoTitle": (item.get("videoTitle") or "").strip(),
                "videoDate": (item.get("videoDate") or "").strip(),
                "timestampSeconds": ts,
                "timestampLabel": (item.get("timestampLabel") or "").strip(),
                "isbn": (item.get("isbn") or "").strip(),
                "seriesKey": (item.get("seriesKey") or normalize_series_key(item.get("bookTitle", ""))).strip(),
                "bookTitle": (item.get("bookTitle") or "").strip(),
                "context": (item.get("context") or "Chronique Librairie BD 16").strip(),
            }
    return sorted(by_key.values(), key=lambda x: (x["videoDate"], x["videoId"], -x["timestampSeconds"]), reverse=True)


def main() -> None:
    root = pathlib.Path(__file__).resolve().parent
    watchlist_path = root / "series_watchlist.json"
    reviews_seed_path = root / "video_reviews_seed.json"
    out_path = root / "docs" / "releases.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    series_map: dict[str, dict] = {}
    existing_reviews: list[dict] = []

    # 1. Preserve video reviews and French-verified series (schemaVersion >= 2) from existing docs/releases.json.
    #    When upgrading from schemaVersion 1, rebuild series cleanly so old ahead-of-France Japanese AniList counts
    #    (e.g. Sakamoto Days 31) and truncated sub-series names (e.g. "Dragon quest") are wiped out!
    if out_path.exists():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            existing_reviews = prev.get("videoReviews", [])
            prev_schema = int(prev.get("schemaVersion", 1))
            if prev_schema >= 2:
                for entry in prev.get("series", []):
                    merge_series_entry(
                        series_map,
                        series_name=entry.get("seriesName", ""),
                        media_type=entry.get("mediaType", "BD"),
                        published_volumes=int(entry.get("publishedVolumes", 0)),
                        is_completed=bool(entry.get("isCompleted", False)),
                    )
                print(f"[Cache v{prev_schema}] {len(series_map)} séries françaises et {len(existing_reviews)} chroniques conservées.")
            else:
                print(f"[Migration v1 -> v2] Nettoyage des anciens compteurs japonais ; {len(existing_reviews)} chroniques YouTube conservées.")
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

    # 4A. Auto-discover recently published French BD/Manga/Comics (last 45 days, up to 5 pages/menu)
    recent_start_fr = (today - dt.timedelta(days=45)).strftime("%d/%m/%Y")
    today_fr = today.strftime("%d/%m/%Y")
    for menu_id, media_type in BD16_MENUS:
        try:
            recent = fetch_bd16_range_for_menu(opener, menu_id, media_type, recent_start_fr, today_fr, max_pages=5)
            for item in recent:
                vol = item.get("volumeNumber")
                if vol and vol >= 1:
                    merge_series_entry(
                        series_map,
                        series_name=item["seriesName"],
                        media_type=media_type,
                        published_volumes=vol,
                    )
            time.sleep(0.5)
        except Exception as exc:
            print(f"[WARN] Sorties récentes {media_type}: {exc}")

    # 4B. Auto-discover ALL upcoming French releases ("À paraître" - next 90 days in 3x30-day slices!)
    #     Splitting into 30-day windows prevents a single BD 16 HTTP 500 card from knocking out a whole page.
    upcoming_candidates: list[dict] = []
    seen_isbns: set[str] = set()

    date_windows = [
        (today.strftime("%d/%m/%Y"), (today + dt.timedelta(days=30)).strftime("%d/%m/%Y")),
        ((today + dt.timedelta(days=31)).strftime("%d/%m/%Y"), (today + dt.timedelta(days=60)).strftime("%d/%m/%Y")),
        ((today + dt.timedelta(days=61)).strftime("%d/%m/%Y"), (today + dt.timedelta(days=90)).strftime("%d/%m/%Y")),
    ]

    for menu_id, media_type in BD16_MENUS:
        for win_start, win_end in date_windows:
            try:
                fetched = fetch_bd16_range_for_menu(opener, menu_id, media_type, win_start, win_end, max_pages=12)
                for item in fetched:
                    dedup = item["isbn"] or item["title"].lower()
                    if dedup in seen_isbns:
                        continue
                    seen_isbns.add(dedup)
                    upcoming_candidates.append(item)
                time.sleep(0.4)
            except Exception as exc:
                print(f"[WARN] À paraître {media_type} ({win_start}->{win_end}): {exc}")

    # 4C. Live-check ongoing series from series_watchlist.json directly on Librairie BD 16
    #     so French published counts (e.g. Sakamoto Days 23, Ao Ashi 37) and their upcoming volumes (T24)
    #     are ALWAYS 100% accurate even if an advanced-search page hiccups!
    if watchlist_path.exists():
        watchlist_entries = json.loads(watchlist_path.read_text(encoding="utf-8")).get("series", [])
        for entry in watchlist_entries:
            if entry.get("isCompleted"):
                continue
            s_name = entry["seriesName"]
            s_type = entry.get("mediaType", "BD")
            try:
                live_max, live_upcoming = fetch_bd16_series_live_status(
                    opener, s_name, s_type, today_iso, max_pages=4
                )
                if live_max and live_max > 0:
                    merge_series_entry(
                        series_map,
                        series_name=s_name,
                        media_type=s_type,
                        published_volumes=live_max,
                        prefer_name=True,
                    )
                for item in live_upcoming:
                    dedup = item["isbn"] or item["title"].lower()
                    if dedup not in seen_isbns:
                        seen_isbns.add(dedup)
                        upcoming_candidates.append(item)
                time.sleep(0.3)
            except Exception as exc:
                print(f"[WARN] Vérif directe BD16 {s_name}: {exc}")

    # Process ALL upcoming candidates (releaseDate is already extracted directly from each card!)
    enriched_upcoming: list[dict] = []
    fallback_date_checks = 0
    for item in upcoming_candidates:
        rel_date = item.get("releaseDate") or ""
        if not rel_date and fallback_date_checks < 25:
            rel_date = fetch_exact_release_date(opener, item["bd16Url"])
            fallback_date_checks += 1
            time.sleep(0.25)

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

    enriched_upcoming.sort(key=lambda x: (x["releaseDate"], x["seriesName"].lower()))

    # Enforce French publication truth: if volume N (N > 1) is upcoming in France on BD 16,
    # cap publishedVolumes to N - 1 and mark ongoing (fixes any cached Japanese ahead-of-France count!)
    min_upcoming_by_key: dict[str, int] = {}
    for item in enriched_upcoming:
        key = item.get("seriesKey") or ""
        vol = item.get("volumeNumber")
        if key and isinstance(vol, int) and vol > 1:
            if key not in min_upcoming_by_key or vol < min_upcoming_by_key[key]:
                min_upcoming_by_key[key] = vol
    for key, min_vol in min_upcoming_by_key.items():
        if key in series_map and series_map[key]["publishedVolumes"] >= min_vol:
            series_map[key]["publishedVolumes"] = min_vol - 1
            series_map[key]["isCompleted"] = False

    # 5. Extract new video reviews from Librairie BD 16 YouTube RSS feed
    rss_reviews = fetch_youtube_description_reviews(ssl_ctx)
    all_reviews = merge_video_reviews(existing_reviews, rss_reviews)

    payload = {
        "schemaVersion": 2,
        "generatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sourceLabel": "Catalogue auto Ma Bédéthèque FR (BD 16 + YouTube)",
        "series": sorted(series_map.values(), key=lambda x: x["seriesName"].lower()),
        "upcoming": enriched_upcoming,
        "videoReviews": all_reviews,
    }

    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] {out_path} généré : {len(payload['series'])} séries, {len(payload['upcoming'])} à paraître, {len(payload['videoReviews'])} chroniques YouTube.")


if __name__ == "__main__":
    main()
