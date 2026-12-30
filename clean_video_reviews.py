#!/usr/bin/env python3
"""
Ma Bédéthèque — Nettoyage & mise en cohérence de `video_reviews_seed.json`

Règles appliquées :
1. Supprime les faux livres : goodies (Totebag BD 16, vinyles, ex-libris seuls,
   figurines, cartes cadeaux) et titres de chapitres YouTube pris pour des albums.
2. Supprime les mentions non pertinentes : simples comparaisons / évocations en passant,
   concours / tombolas / tirages au sort seuls, et annonces de dédicaces / ex-libris seuls.
3. Nettoie les faux ISBN internes (ex. 100000..., 366..., 370...) pour ne garder
   que de vrais ISBN-13 (978/979) ou ISBN-10, et propage les ISBN uniques connus
   aux mentions sans ISBN de la même œuvre (sans jamais écraser un autre tome).
4. Unifie les variantes de `seriesKey` (ligatures œ->oe / æ->ae, même ISBN avec
   orthographes différentes).
5. Déduplique à 1 seul lien pertinent par vidéo et par album/série : conserve le
   meilleur passage (timecode exact + contexte principal) et résume brièvement les
   autres passages dans `context`.

Usage :
  python clean_video_reviews.py               # nettoie video_reviews_seed.json sur place
  python clean_video_reviews.py --dry-run     # affiche le rapport sans modifier le fichier
"""

from __future__ import annotations

import argparse
import collections
import json
import pathlib
import re
import unicodedata

GOODIE_OR_MERCH_PAT = re.compile(
    r"\b(?:totebag|tote\s*bag|ex[\s-]?libris|vinyle|vinyl|figurine|carte\s+cadeau|"
    r"bon\s+d['’]?achat|goodies|mug|t[\s-]?shirt|marque[\s-]?page|poster|snack|"
    r"box\s+myst[eè]re|calendrier\s+de\s+l['’]?avent)\b",
    re.I,
)

SECTION_HEADER_TITLE_PAT = re.compile(
    r"^(?:coups?\s+de\s+c[oœ]ur|s[eé]lections?|top\s+\d+|nouveaut[eé]s|concours|tombola|"
    r"intro(?:duction)?|conclusion|meilleures?\s+ventes|d[eé]dicaces?|prochain\s+album|"
    r"interview|divers|hors[\s-]?s[eé]rie)\b",
    re.I,
)

GENERIC_SERIES_KEYS = {
    "divers",
    "goodies",
    "concours",
    "tombola",
    "selection",
    "nouveautes",
    "ex libris",
    "totebag",
    "totebag bd 16",
    "le nouveau totebag bd 16",
}

SUBSTANTIVE_REVIEW_CTX_PAT = re.compile(
    r"(?:coup\s+de\s+c[oœ]ur|coups\s+de\s+c[oœ]ur|chronique|conseil|avis|claque|"
    r"top\s*[1-5]\b|meilleur\s+album|meilleure\s+bd|meilleur\s+sc[eé]nario|meilleur\s+dessin|"
    r"gagnant|s[eé]lection|focus|coup\s+de\s+projecteur|"
    r"lecture\s+de|d[eé]couverte|p[eé]pite|incontournable|indispensable|"
    r"recommandation|pr[eé]f[eé]r[eé]|d[eé]ception|bilan|palmar[eè]s|"
    r"prix\s+|nomm[eé]|attente\s+rentr[eé]e|interview|pr[eé]sentation\s+de\s+l['’]?auteur)",
    re.I,
)

SALES_LIST_CTX_PAT = re.compile(
    r"(?:top\s*(?:10\s*)?(?:des\s*)?ventes|meilleures?\s+ventes|ventes\s+du\s+samedi|"
    r"classement\s+des\s+ventes|chiffres?\s+de\s+ventes)",
    re.I,
)

FLEETING_MENTION_CTX_PAT = re.compile(
    r"(?:mentionn[eé]|comparaison|compar[eé]|cit[eé]e?\b|en\s+exemple|en\s+passant|"
    r"allusion|clin\s+d['’]?[oœ]il|[eé]voqu[eé]|[eé]vocation|pr[eé]c[eé]dent\s+album|"
    r"m[eê]me\s+auteur|s[eé]rie\s+de\s+r[eé]f[eé]rence|r[eé]f[eé]rence\s+[aà]|"
    r"album\s+cit[eé]|d[eé]j[aà]\s+paru|ancien\s+album|suite\s+pr[eé]vue|"
    r"annonce\s+de\s+la\s+sortie|teasing|prochain\s+projet)",
    re.I,
)

CONTEST_CTX_PAT = re.compile(
    r"(?:concours|tombola|tirage\s+au\s+sort|[aà]\s+gagner|calendrier\s+de\s+l['’]?avent)",
    re.I,
)

SIGNING_OR_EXLIBRIS_CTX_PAT = re.compile(
    r"(?:d[eé]dicace|d[eé]dicac[eé]|ex[\s-]?libris|petite\s+surprise|produit\s+mis\s+en\s+avant|"
    r"rencontre\s+auteur|s[eé]ance\s+de\s+d[eé]dicace|offre\s+ex[\s-]?libris|offre\s+d[eé]dicace|"
    r"bel\s+objet)",
    re.I,
)

VOLUME_NUM_PATTERNS = (
    re.compile(r"(?i)\btome\s*0*(\d{1,3})\b"),
    re.compile(r"(?i)\bvol(?:ume)?\.?\s*0*(\d{1,3})\b"),
    re.compile(r"(?i)\bt\.?\s*0*(\d{1,3})\b"),
    re.compile(r"#0*(\d{1,3})\b"),
)

CLEAN_TITLE_SUFFIX_PAT = re.compile(
    r"(?i)\s*(?:\([^)]*(?:d[eé]dic(?:t)?ac[eé]|ex[\s-]?libris)[^)]*\)|\s*[-–]\s*exemplaire\s+d[eé]dicac[eé]|\s+d[eé]dicac[eé])$"
)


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


def extract_series_name(title: str) -> str:
    cleaned = CLEAN_TITLE_SUFFIX_PAT.sub("", (title or "").strip()).strip()
    cleaned = re.sub(r"(?i)\s*[-–]\s*occasion\b.*$", "", cleaned)
    for pat in (
        r"(?i)\s*[-–:]\s*(?:tome|vol(?:ume)?\.?|t\.?)\s*\d+.*$",
        r"(?i)\s+(?:tome|vol(?:ume)?\.?|t\.?)\s*\d+.*$",
        r"\s*#\d+.*$",
        r"(?i)\s*[-–]\s*(?:integrale|intégrale|edition|édition|noir\s+et\s+blanc)\b.*$",
        r"(?i)\s+(?:integrale|intégrale)\s*\d*$",
        r"(?i)\s+noir\s+et\s+blanc$",
    ):
        cleaned = re.sub(pat, "", cleaned)
    left = cleaned.split(" - ")[0].split(" – ")[0].strip()
    if len(left) >= 2:
        cleaned = left
    return cleaned.strip() or (title or "").strip()


def extract_volume_number(title: str) -> int | None:
    for pat in VOLUME_NUM_PATTERNS:
        m = pat.search(title or "")
        if m:
            v = int(m.group(1))
            if 1 <= v <= 300:
                return v
    return None


def sanitize_isbn(raw: str) -> str:
    """Keeps only real book ISBN-13 (978/979...) or ISBN-10, stripping internal store SKUs."""
    cleaned = re.sub(r"[^0-9Xx]", "", (raw or "")).upper()
    if len(cleaned) == 13 and cleaned.startswith(("978", "979")) and cleaned.isdigit():
        return cleaned
    if len(cleaned) == 10 and cleaned[:9].isdigit() and (cleaned[9].isdigit() or cleaned[9] == "X"):
        return cleaned
    return ""


def format_mmss(seconds: int) -> str:
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    return f"{m:02d}:{s:02d}"


def classify_rejection_reason(item: dict) -> str | None:
    """Returns a rejection reason string if the entry should be filtered out, else None."""
    title = (item.get("bookTitle") or "").strip()
    sk = normalize_series_key(item.get("seriesKey") or "")
    ctx = (item.get("context") or "").strip()

    if len(title) < 2:
        return "empty_title"

    if GOODIE_OR_MERCH_PAT.search(title) or GOODIE_OR_MERCH_PAT.search(sk):
        return "goodie_or_merch"

    if SECTION_HEADER_TITLE_PAT.search(title) or sk in GENERIC_SERIES_KEYS:
        return "section_header"

    has_real_review = bool(SUBSTANTIVE_REVIEW_CTX_PAT.search(ctx))

    # Pure fleeting mention / comparison (even if word "coup de cœur" is qualified as "mentionné"!)
    if FLEETING_MENTION_CTX_PAT.search(ctx):
        # Allow if it's genuinely a ranked Top / Coup de cœur / Chronique (except "Coup de cœur mentionné")
        is_just_mentioned_cdc = bool(re.search(r"coup\s+de\s+c[oœ]ur\s+mentionn", ctx, re.I))
        if is_just_mentioned_cdc or not has_real_review:
            return "fleeting_mention"

    if SALES_LIST_CTX_PAT.search(ctx) and not has_real_review:
        return "sales_list_only"

    if CONTEST_CTX_PAT.search(ctx) and not has_real_review:
        return "contest_only"

    if SIGNING_OR_EXLIBRIS_CTX_PAT.search(ctx) and not has_real_review:
        return "signing_or_exlibris_only"

    return None


def _context_priority_score(item: dict) -> tuple[int, int, int, int]:
    """Higher tuple = better representative passage when deduplicating within the same video."""
    ts = int(item.get("timestampSeconds") or 0)
    ctx = (item.get("context") or "").lower()
    has_ts = 1 if ts > 0 else 0
    has_isbn = 1 if item.get("isbn") else 0

    if any(k in ctx for k in ("coup de cœur", "coup de coeur", "chronique", "focus", "conseil", "claque")):
        tier = 4
    elif re.search(r"\b(?:top\s*[1-5]|gagnant|meilleur\s+album|s[eé]lection)\b", ctx):
        tier = 3
    elif any(k in ctx for k in ("top", "nommé", "palmarès", "nouveauté")):
        tier = 2
    else:
        tier = 1

    # Prefer earlier timestamp among equal tiers (negative ts -> earlier wins)
    return (has_ts, tier, has_isbn, -ts if ts > 0 else -999999)


def _merge_contexts(items: list[dict], primary: dict) -> str:
    """Builds a clean, concise combined context label when multiple passages in the same video merge."""
    primary_ctx = (primary.get("context") or "Chronique Librairie BD 16").strip()
    if len(items) <= 1:
        return primary_ctx

    others: list[str] = []
    seen_norm = {normalize_series_key(primary_ctx)}
    for it in sorted(items, key=lambda x: int(x.get("timestampSeconds") or 0)):
        c = (it.get("context") or "").strip()
        if not c:
            continue
        cn = normalize_series_key(c)
        if cn in seen_norm:
            continue
        seen_norm.add(cn)
        others.append(c)

    if not others:
        return f"{primary_ctx} (cité {len(items)}×)"

    if len(others) == 1:
        combined = f"{primary_ctx} • {others[0]}"
        return combined if len(combined) <= 115 else f"{primary_ctx} (+1 autre passage)"

    return f"{primary_ctx} (+{len(others)} autres passages)"


def clean_reviews(reviews: list[dict]) -> tuple[list[dict], dict]:
    """
    Cleans, normalizes, enriches ISBNs, and deduplicates video reviews to 1 entry per (video, work).
    Returns `(cleaned_list, stats_dict)`.
    """
    stats: dict = {
        "input_count": len(reviews),
        "removed_by_reason": collections.Counter(),
        "removed_samples": collections.defaultdict(list),
        "invalid_isbns_cleared": 0,
        "series_keys_unified": 0,
        "isbns_propagated": 0,
        "same_video_merged": 0,
        "clustered_timestamps_cleared": 0,
        "clustered_videos_count": 0,
        "merged_samples": [],
    }

    # Pass 1: Filter out fake books & non-pertinent mentions, sanitize fields
    kept: list[dict] = []
    for raw in reviews:
        vid = (raw.get("videoId") or "").strip()
        if not vid:
            stats["removed_by_reason"]["missing_video_id"] += 1
            continue

        reason = classify_rejection_reason(raw)
        if reason is not None:
            stats["removed_by_reason"][reason] += 1
            if len(stats["removed_samples"][reason]) < 6:
                stats["removed_samples"][reason].append(
                    f"[{vid}] {raw.get('bookTitle', '')} ({raw.get('context', '')})"
                )
            continue

        raw_isbn = (raw.get("isbn") or "").strip()
        isbn = sanitize_isbn(raw_isbn)
        if raw_isbn and not isbn:
            stats["invalid_isbns_cleared"] += 1

        book_title = CLEAN_TITLE_SUFFIX_PAT.sub("", (raw.get("bookTitle") or "").strip()).strip()
        # Recompute seriesKey with proper œ/æ normalization
        raw_sk = (raw.get("seriesKey") or "").strip()
        # If raw_sk had broken ligature (e.g. "les basses uvres") or missing, rebuild from title
        if raw_sk and ("œ" in book_title.lower() or "æ" in book_title.lower()):
            sk = normalize_series_key(extract_series_name(book_title))
        else:
            sk = normalize_series_key(raw_sk or extract_series_name(book_title))
            # Strip trailing "integrale N" / "noir et blanc" if it wasn't the title's start
            sk = re.sub(r"\s+(?:noir et blanc|edition collector|coffret collector)$", "", sk).strip()
            if not sk:
                sk = normalize_series_key(extract_series_name(book_title))

        ts = max(0, int(raw.get("timestampSeconds") or 0))
        kept.append(
            {
                "channelName": (raw.get("channelName") or "Librairie BD 16").strip(),
                "videoId": vid,
                "videoTitle": (raw.get("videoTitle") or "").strip(),
                "videoDate": (raw.get("videoDate") or "").strip(),
                "timestampSeconds": ts,
                "timestampLabel": format_mmss(ts) if ts > 0 else "",
                "isbn": isbn,
                "seriesKey": sk,
                "bookTitle": book_title,
                "context": (raw.get("context") or "Chronique Librairie BD 16").strip(),
            }
        )

    # Pass 2: Canonicalize seriesKey per real ISBN (fixes typos & inconsistent short/long keys)
    isbn_sk_counts: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for item in kept:
        if item["isbn"] and item["seriesKey"]:
            isbn_sk_counts[item["isbn"]][item["seriesKey"]] += 1

    canonical_sk_by_isbn: dict[str, str] = {}
    for isbn, counter in isbn_sk_counts.items():
        if len(counter) <= 1:
            canonical_sk_by_isbn[isbn] = next(iter(counter))
        else:
            # Prefer most frequent; tie-break by longer (more specific, e.g. "les affames du crepuscule" over "les affames")
            best_sk = sorted(counter.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))[0][0]
            canonical_sk_by_isbn[isbn] = best_sk

    # Also build alias map from minority seriesKey -> canonical seriesKey when unambiguous
    alias_candidates: dict[str, set[str]] = collections.defaultdict(set)
    for isbn, counter in isbn_sk_counts.items():
        best = canonical_sk_by_isbn[isbn]
        for sk in counter:
            if sk != best and len(sk) >= 5:
                # Don't collapse super-broad franchise keys like "batman" / "superman" into one subtitle
                if sk not in ("batman", "superman", "spider man", "x men", "tintin", "asterix", "eden", "saga"):
                    alias_candidates[sk].add(best)

    unambiguous_aliases = {k: next(iter(v)) for k, v in alias_candidates.items() if len(v) == 1}

    for item in kept:
        old_sk = item["seriesKey"]
        if item["isbn"] and item["isbn"] in canonical_sk_by_isbn:
            new_sk = canonical_sk_by_isbn[item["isbn"]]
        elif old_sk in unambiguous_aliases:
            new_sk = unambiguous_aliases[old_sk]
        else:
            new_sk = old_sk
        if new_sk != old_sk:
            item["seriesKey"] = new_sk
            stats["series_keys_unified"] += 1

    # Pass 3: Propagate unique known real ISBN to entries with same seriesKey & no conflicting volume number
    sk_to_isbns: dict[str, set[str]] = collections.defaultdict(set)
    isbn_to_vols: dict[str, set[int]] = collections.defaultdict(set)
    for item in kept:
        if item["isbn"] and item["seriesKey"]:
            sk_to_isbns[item["seriesKey"]].add(item["isbn"])
            vol = extract_volume_number(item["bookTitle"])
            if vol is not None:
                isbn_to_vols[item["isbn"]].add(vol)

    for item in kept:
        if not item["isbn"] and item["seriesKey"]:
            isbns = sk_to_isbns.get(item["seriesKey"])
            if isbns and len(isbns) == 1:
                candidate_isbn = next(iter(isbns))
                item_vol = extract_volume_number(item["bookTitle"])
                known_vols = isbn_to_vols.get(candidate_isbn, set())
                # Safe to inherit if volume matches or neither specifies a conflicting volume
                if item_vol is None or not known_vols or item_vol in known_vols:
                    item["isbn"] = candidate_isbn
                    stats["isbns_propagated"] += 1

    # Pass 4: Deduplicate to 1 entry per (videoId, work)
    # Within a video, group by:
    # - same ISBN if present
    # - otherwise same (seriesKey, volumeNumber) — and if a non-ISBN entry shares seriesKey
    #   with a single ISBN entry of the same video (and non-conflicting volume), attach to it!
    by_video: dict[str, list[dict]] = collections.defaultdict(list)
    for item in kept:
        by_video[item["videoId"]].append(item)

    deduped: list[dict] = []
    for vid, v_items in by_video.items():
        # Map seriesKey -> distinct ISBNs present in this video
        sk_isbns_in_vid: dict[str, set[str]] = collections.defaultdict(set)
        for it in v_items:
            if it["isbn"] and it["seriesKey"]:
                sk_isbns_in_vid[it["seriesKey"]].add(it["isbn"])

        groups: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)
        for it in v_items:
            sk = it["seriesKey"]
            isbn = it["isbn"]
            vol = extract_volume_number(it["bookTitle"])
            if isbn:
                # Distinct real ISBNs in the same video (e.g. Batman Year One vs Batman Silence) stay separate
                gkey = ("isbn", isbn)
            else:
                # If this series has exactly 1 ISBN in this video, merge with it; otherwise group by seriesKey + vol
                vid_isbns = sk_isbns_in_vid.get(sk, set())
                if len(vid_isbns) == 1 and vol is None:
                    gkey = ("isbn", next(iter(vid_isbns)))
                else:
                    gkey = ("sk", f"{sk}#{vol}" if vol is not None else sk)
            groups[gkey].append(it)

        for g_items in groups.values():
            if len(g_items) == 1:
                deduped.append(g_items[0])
                continue

            stats["same_video_merged"] += len(g_items) - 1
            best = max(g_items, key=_context_priority_score)
            merged_item = dict(best)
            # Ensure best non-empty ISBN and videoDate/videoTitle are preserved
            if not merged_item["isbn"]:
                merged_item["isbn"] = next((x["isbn"] for x in g_items if x["isbn"]), "")
            if not merged_item["videoDate"]:
                merged_item["videoDate"] = next((x["videoDate"] for x in g_items if x["videoDate"]), "")
            merged_item["context"] = _merge_contexts(g_items, best)
            deduped.append(merged_item)

            if len(stats["merged_samples"]) < 10:
                stats["merged_samples"].append(
                    f"[{vid}] {merged_item['bookTitle']} : {len(g_items)} passages -> {format_mmss(merged_item['timestampSeconds'])} ({merged_item['context']})"
                )

    # Pass 5: Clear misleading chapter-level clustered timestamps (>=3 distinct books stuck on exact same second)
    by_vid_ts: dict[tuple[str, int], list[dict]] = collections.defaultdict(list)
    for item in deduped:
        ts = int(item.get("timestampSeconds") or 0)
        if ts > 0:
            by_vid_ts[(item["videoId"], ts)].append(item)

    clustered_vids: set[str] = set()
    for (vid, _ts), cluster_items in by_vid_ts.items():
        if len(cluster_items) >= 3:
            clustered_vids.add(vid)
            for ci in cluster_items:
                ci["timestampSeconds"] = 0
                ci["timestampLabel"] = ""
                stats["clustered_timestamps_cleared"] += 1
    stats["clustered_videos_count"] = len(clustered_vids)

    deduped.sort(
        key=lambda x: (x.get("videoDate", ""), x.get("videoId", ""), -int(x.get("timestampSeconds", 0))),
        reverse=True,
    )
    stats["output_count"] = len(deduped)
    return deduped, stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Nettoie et déduplique video_reviews_seed.json.")
    parser.add_argument(
        "--file",
        default=str(pathlib.Path(__file__).resolve().parent / "video_reviews_seed.json"),
        help="Chemin vers video_reviews_seed.json",
    )
    parser.add_argument("--dry-run", action="store_true", help="Affiche le rapport sans modifier le fichier")
    args = parser.parse_args()

    path = pathlib.Path(args.file)
    data = json.loads(path.read_text(encoding="utf-8"))
    reviews = data.get("videoReviews", [])
    cleaned, stats = clean_reviews(reviews)

    print("=== RAPPORT DE NETTOYAGE VIDEO REVIEWS ===")
    print(f"Entrées avant : {stats['input_count']}")
    print(f"Entrées après : {stats['output_count']} (nettoyées : {stats['input_count'] - stats['output_count']})")
    print("Supprimées par catégorie :")
    for reason, cnt in sorted(stats["removed_by_reason"].items()):
        print(f"  - {reason}: {cnt}")
        for sample in stats["removed_samples"][reason]:
            print(f"      ex: {sample}")
    print(f"Faux ISBN internes nettoyés (100000... / goodies) : {stats['invalid_isbns_cleared']}")
    print(f"seriesKey unifiés (cohérence / ligatures œ-æ)     : {stats['series_keys_unified']}")
    print(f"ISBN-13 propagés vers entrées sans ISBN           : {stats['isbns_propagated']}")
    print(f"Doublons fusionnés dans une même vidéo            : {stats['same_video_merged']}")
    print(
        f"Faux timecodes de chapitre remis à 0 (>=3 livres) : {stats['clustered_timestamps_cleared']} "
        f"(sur {stats['clustered_videos_count']} vidéos)"
    )
    for sample in stats["merged_samples"]:
        print(f"  ex: {sample}")

    if args.dry_run:
        print("\n[DRY-RUN] Aucun fichier modifié.")
        return

    payload = dict(data)
    if "description" in payload or len(payload) <= 2:
        payload.setdefault(
            "description",
            "Chroniques YouTube Librairie BD 16 vérifiées avec timecodes exacts (nettoyées et cohérentes).",
        )
    payload["videoReviews"] = cleaned
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[OK] Fichier nettoyé sauvegardé : {path}")


if __name__ == "__main__":
    main()
