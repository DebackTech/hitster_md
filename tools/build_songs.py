#!/usr/bin/env python3
"""Match every Hitster card to a YouTube video that plays the same song.

The official Hitster card list maps (edition code, card number) to a Spotify
track. This script reads each track's title, artists and length from Spotify's
public embed page, searches YouTube Music for the official audio, checks the
video can be embedded, and writes one JSON file per edition into cards/.

Commands (run from the repo root):
  plan  [--skus a,b] [--force]   print the edition codes still to match, for the workflow
  match --sku CODE --out DIR     match one edition, reusing cards/CODE.json where it exists
  merge DIR                      copy matched editions from DIR into cards/ and rebuild the index
"""
import argparse
import difflib
import html
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "gameset_database.json"
OVERRIDES_PATH = ROOT / "data" / "overrides.json"
CARDS_DIR = ROOT / "cards"
DB_URL = "https://hitster.jumboplay.com/hitster-assets/gameset_database.json"

# Regions matched when no edition codes are given.
DEFAULT_REGIONS = {"United States of America", "United Kingdom"}

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
http = requests.Session()
http.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- card list

def load_db(download=True):
    if download:
        try:
            r = http.get(DB_URL, timeout=30)
            r.raise_for_status()
            data = r.json()
            if data.get("gamesets"):
                # The online list sometimes drops editions; keep any we already know.
                have = {g["sku"] for g in data["gamesets"]}
                if DB_PATH.exists():
                    saved = json.loads(DB_PATH.read_text())
                    data["gamesets"] += [g for g in saved.get("gamesets", []) if g["sku"] not in have]
                DB_PATH.parent.mkdir(parents=True, exist_ok=True)
                DB_PATH.write_text(json.dumps(data, ensure_ascii=False))
                return data
        except Exception as e:  # fall back to the committed copy
            log(f"Could not download the card list ({e}); using the saved copy")
    return json.loads(DB_PATH.read_text())


def decks(db):
    out = {}
    for g in db["gamesets"]:
        d = g["gameset_data"]
        out[g["sku"]] = {
            "sku": g["sku"],
            "name": d["gameset_name"].strip(),
            "region": d["gameset_language"].strip(),
            "cards": {int(c["CardNumber"]): c["Spotify"] for c in d["cards"]},
        }
    return out


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


# ---------------------------------------------------------------- Spotify

def _find_track(node, track_id):
    """Find the track object inside Spotify's embed page data."""
    stack = [node]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            arts = x.get("artists")
            if (isinstance(arts, list) and arts and isinstance(arts[0], dict)
                    and (x.get("name") or x.get("title"))
                    and (track_id in str(x.get("uri", "")) or x.get("type") == "track"
                         or x.get("id") == track_id)):
                return x
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)
    return None


def _meta(page, prop):
    m = re.search(r'<meta[^>]+(?:property|name)="%s"[^>]+content="([^"]*)"' % re.escape(prop), page)
    return html.unescape(m.group(1)) if m else None


def spotify_meta(track_id):
    """Return {title, artists, seconds} for a Spotify track, or None."""
    for attempt in range(3):
        try:
            r = http.get(f"https://open.spotify.com/embed/track/{track_id}", timeout=20)
            if r.status_code == 404:
                break
            r.raise_for_status()
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
            if m:
                t = _find_track(json.loads(m.group(1)), track_id)
                if t:
                    ms = t.get("duration") or t.get("duration_ms") or t.get("maxDuration") or 0
                    if isinstance(ms, dict):
                        ms = ms.get("totalMilliseconds", 0)
                    return {
                        "title": (t.get("name") or t.get("title")).strip(),
                        "artists": [a["name"].strip() for a in t["artists"] if a.get("name")],
                        "seconds": round(ms / 1000) if ms else None,
                    }
            break
        except Exception as e:
            log(f"  Spotify embed {track_id}: {e}")
            time.sleep(2 + attempt * 3)
    # Fallback: the normal track page's meta tags.
    try:
        r = http.get(f"https://open.spotify.com/track/{track_id}", timeout=20)
        if r.ok:
            title = _meta(r.text, "og:title")
            artist = _meta(r.text, "music:musician_description")
            desc = _meta(r.text, "og:description") or ""
            if not artist and " · " in desc:
                artist = desc.split(" · ")[0].replace("Listen to", "").strip()
            secs = _meta(r.text, "music:duration")
            if title and artist:
                return {"title": title, "artists": [a.strip() for a in artist.split(",")],
                        "seconds": int(secs) if secs and secs.isdigit() else None}
    except Exception as e:
        log(f"  Spotify page {track_id}: {e}")
    return None


# ---------------------------------------------------------------- YouTube

_yt = None


def ytmusic():
    global _yt
    if _yt is None:
        from ytmusicapi import YTMusic
        _yt = YTMusic(language="en", location="US")
    return _yt


def yt_candidates(meta):
    artist = meta["artists"][0]
    query = f"{artist} {meta['title']}"
    out = []
    for kind in ("songs", "videos"):
        try:
            res = ytmusic().search(query, filter=kind, limit=8)
        except Exception as e:
            log(f"  YouTube Music search failed ({kind}): {e}")
            time.sleep(3)
            continue
        for r in res:
            vid = r.get("videoId")
            if not vid:
                continue
            out.append({
                "id": vid,
                "title": r.get("title") or "",
                "artists": [a.get("name", "") for a in (r.get("artists") or [])],
                "seconds": r.get("duration_seconds"),
                "official_audio": kind == "songs",
            })
    if not out:  # last resort: plain YouTube search through yt-dlp
        try:
            p = subprocess.run(["yt-dlp", "--flat-playlist", "-J", "--no-warnings",
                                f"ytsearch8:{artist} - {meta['title']} audio"],
                               capture_output=True, text=True, timeout=90)
            for e in json.loads(p.stdout or "{}").get("entries", []):
                out.append({"id": e["id"], "title": e.get("title") or "",
                            "artists": [e.get("channel") or ""],
                            "seconds": e.get("duration"), "official_audio": False})
        except Exception as e:
            log(f"  yt-dlp search failed: {e}")
    return out


VERSION_WORDS = re.compile(
    r"\b(remaster(ed)?|\d{4} remaster|mono|stereo|version|edit|radio edit|single|"
    r"deluxe|anniversary|mix|from .*|feat\.?.*|ft\.?.*|with .*)\b", re.I)
BAD_WORDS = ["live", "cover", "karaoke", "instrumental", "remix", "sped up", "slowed",
             "reverb", "acoustic", "8d", "nightcore", "tribute", "piano", "reaction",
             "lesson", "tutorial", "extended", "loop", "1 hour", "chipmunk", "bass boosted"]


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\s+-\s+.*$", "", s)                     # "Song - 2011 Remaster"
    s = re.sub(r"[\(\[][^\)\]]*[\)\]]", lambda m: "" if VERSION_WORDS.search(m.group(0)) else m.group(0), s)
    s = s.replace("&", "and")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def score(c, meta):
    raw = c["title"]
    # Videos are often titled "Artist - Song (Official Video)": keep the song part.
    if " - " in raw:
        left, right = raw.split(" - ", 1)
        if any(difflib.SequenceMatcher(None, norm(left), norm(a)).ratio() > 0.8 for a in meta["artists"]):
            raw = right
    want_t, got_t = norm(meta["title"]), norm(raw)
    s = 0.5 * difflib.SequenceMatcher(None, want_t, got_t).ratio()
    if want_t and (want_t == got_t or got_t.startswith(want_t)):
        s += 0.05
    want_a = norm(meta["artists"][0])
    got_a = " ".join(norm(a) for a in c["artists"])
    if want_a and (want_a in got_a or got_a in want_a and got_a):
        s += 0.3
    elif any(norm(a) and norm(a) in got_a for a in meta["artists"][1:]):
        s += 0.2
    else:
        s += 0.3 * difflib.SequenceMatcher(None, want_a, got_a).ratio() * 0.6
    if meta.get("seconds") and c.get("seconds"):
        d = abs(meta["seconds"] - c["seconds"])
        s += 0.2 if d <= 3 else 0.12 if d <= 8 else 0.05 if d <= 20 else -0.05 if d <= 45 else -0.25
    raw_t, orig_t = c["title"].lower(), meta["title"].lower()
    for w in BAD_WORDS:
        if re.search(r"\b%s\b" % re.escape(w), raw_t) and w not in orig_t:
            s -= 0.25
    if "official video" in raw_t or "music video" in raw_t:
        s -= 0.03  # music videos often have a spoken or silent intro
    if c["official_audio"]:
        s += 0.08
    return round(s, 3)


def embeddable(video_id):
    try:
        r = http.get("https://www.youtube.com/oembed",
                     params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
                     timeout=15)
        return r.status_code == 200
    except Exception:
        return True  # do not throw away a match because of a network hiccup


def best_video(meta):
    cands = yt_candidates(meta)
    seen, ranked = set(), []
    for c in cands:
        if c["id"] in seen:
            continue
        seen.add(c["id"])
        ranked.append((score(c, meta), c))
    ranked.sort(key=lambda x: -x[0])
    for s, c in ranked[:5]:
        if embeddable(c["id"]):
            return c, s
    return (ranked[0][1], ranked[0][0]) if ranked else (None, 0)


# ---------------------------------------------------------------- commands

def cmd_plan(args):
    db = load_db()
    all_decks = decks(db)
    if args.skus.strip():
        wanted = [s.strip() for s in args.skus.split(",") if s.strip() in all_decks]
    else:
        wanted = [k for k, d in all_decks.items() if d["region"] in DEFAULT_REGIONS
                  and "TESTING" not in d["name"].upper()]
    todo = []
    for sku in sorted(wanted):
        have = load_json(CARDS_DIR / f"{sku}.json", {}).get("cards", {})
        if args.force or len(have) < len(all_decks[sku]["cards"]):
            todo.append(sku)
    print("skus=" + json.dumps(todo))


def cmd_match(args):
    db = load_db(download=False)
    deck = decks(db)[args.sku]
    existing = {} if args.force else load_json(CARDS_DIR / f"{args.sku}.json", {}).get("cards", {})
    overrides = load_json(OVERRIDES_PATH, {}).get(args.sku, {})
    cards, problems = {}, []
    total = len(deck["cards"])
    for i, (num, spotify_id) in enumerate(sorted(deck["cards"].items()), 1):
        key = str(num)
        old = existing.get(key)
        if old and old.get("s") == spotify_id and old.get("v"):
            cards[key] = old
            continue
        meta = spotify_meta(spotify_id)
        if not meta:
            problems.append(f"| {num} | (Spotify gave no details for {spotify_id}) | | not matched |")
            log(f"[{i}/{total}] #{num}: no Spotify details")
            continue
        video, conf = best_video(meta)
        if not video:
            problems.append(f"| {num} | {meta['artists'][0]} – {meta['title']} | | not matched |")
            log(f"[{i}/{total}] #{num}: no YouTube match")
            continue
        cards[key] = {"v": video["id"], "t": meta["title"], "a": ", ".join(meta["artists"]),
                      "s": spotify_id, "c": conf}
        if conf < 0.6:
            problems.append(f"| {num} | {meta['artists'][0]} – {meta['title']} | "
                            f"[{video['title']}](https://youtu.be/{video['id']}) | {conf} |")
        log(f"[{i}/{total}] #{num}: {meta['artists'][0]} – {meta['title']} -> {video['id']} ({conf})")
        time.sleep(0.4)
    for key, vid in overrides.items():
        if key in cards:
            cards[key] = {**cards[key], "v": vid, "c": 1}
        else:
            cards[key] = {"v": vid, "t": "", "a": "", "s": deck["cards"].get(int(key), ""), "c": 1}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.sku}.json").write_text(json.dumps(
        {"sku": args.sku, "name": deck["name"], "region": deck["region"],
         "count": total, "cards": cards}, ensure_ascii=False, separators=(",", ":")))
    (out / f"{args.sku}.report.md").write_text(
        f"### {deck['name']} ({deck['region']}, {args.sku}): {len(cards)} of {total} cards matched\n\n"
        + ("| Card | Song | YouTube pick | Confidence |\n|---|---|---|---|\n" + "\n".join(problems) + "\n"
           if problems else "Every card matched with good confidence.\n"))


def cmd_merge(args):
    src = Path(args.dir)
    CARDS_DIR.mkdir(exist_ok=True)
    for f in src.rglob("*.json"):
        data = load_json(f, None)
        if data and data.get("cards"):
            (CARDS_DIR / f.name).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    reports = sorted(src.rglob("*.report.md"))
    if reports:
        (CARDS_DIR / "report.md").write_text(
            "# Song matching report\n\nCards listed here either could not be matched or were matched "
            "with low confidence. Fix one by adding it to `data/overrides.json`.\n\n"
            + "\n".join(r.read_text() for r in reports))
    db = load_json(DB_PATH, {"gamesets": []})
    index = []
    for sku, d in sorted(decks(db).items(), key=lambda kv: (kv[1]["region"], kv[1]["name"])):
        ready = load_json(CARDS_DIR / f"{sku}.json", {}).get("cards", {})
        index.append({"sku": sku, "name": d["name"], "region": d["region"],
                      "count": len(d["cards"]), "matched": len(ready)})
    (CARDS_DIR / "index.json").write_text(json.dumps(
        {"updated": int(time.time()), "decks": index}, ensure_ascii=False, indent=0))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan"); p.add_argument("--skus", default=""); p.add_argument("--force", action="store_true")
    p = sub.add_parser("match"); p.add_argument("--sku", required=True); p.add_argument("--out", required=True)
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("merge"); p.add_argument("dir")
    args = ap.parse_args()
    {"plan": cmd_plan, "match": cmd_match, "merge": cmd_merge}[args.cmd](args)


if __name__ == "__main__":
    main()
