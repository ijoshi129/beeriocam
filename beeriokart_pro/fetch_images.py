#!/usr/bin/env python3
"""
fetch_images.py, Download Mario Kart track thumbnails from Mario Wiki.
Runs at container startup. Skips already-downloaded images.

Strategy per track (tries in order until one succeeds):
  1. Exact wiki_file from tracks.json
  2. Common MK8D spacing/casing variants
  3. MediaWiki file-namespace search
  4. Give up, JS will show SVG placeholder
"""

import json
import os
import re
import time
import sys

try:
    import requests
except ImportError:
    print("requests not installed, skipping image fetch.")
    sys.exit(0)

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
TRACKS_JSON = os.path.join(BASE_DIR, 'static', 'tracks.json')
IMAGES_DIR  = os.path.join(BASE_DIR, 'static', 'img', 'tracks')
WIKI_API    = 'https://www.mariowiki.com/api.php'
HEADERS     = {'User-Agent': 'BeerioKartTracker/1.0 (self-hosted drinking game tracker)'}


# ── Wiki helpers ──────────────────────────────────────────────

def try_get_url(filename: str) -> str | None:
    """Return direct image URL for a wiki filename, or None if not found."""
    try:
        resp = requests.get(WIKI_API, params={
            'action': 'query',
            'titles': f'File:{filename}',
            'prop':   'imageinfo',
            'iiprop': 'url',
            'format': 'json',
        }, headers=HEADERS, timeout=10)
        resp.raise_for_status()
        pages = resp.json().get('query', {}).get('pages', {})
        for page in pages.values():
            # Negative pageid means the file doesn't exist
            if int(page.get('pageid', -1)) > 0:
                info = page.get('imageinfo', [])
                if info:
                    return info[0].get('url')
    except Exception:
        pass
    return None


def search_wiki_files(query: str, limit: int = 5) -> list[str]:
    """Search the File namespace on Mario Wiki and return matching filenames."""
    try:
        resp = requests.get(WIKI_API, params={
            'action':    'query',
            'list':      'search',
            'srsearch':  query,
            'srnamespace': '6',   # File namespace
            'srlimit':   str(limit),
            'format':    'json',
        }, headers=HEADERS, timeout=10)
        resp.raise_for_status()
        results = resp.json().get('query', {}).get('search', [])
        return [r['title'].replace('File:', '') for r in results]
    except Exception:
        return []


def find_track_image(track_name: str, wiki_file: str | None, game_id: str) -> str | None:
    """
    Try multiple strategies to find an image URL for a track.
    Returns the image URL if found, else None.
    """
    # Strip parenthetical qualifiers: "Coconut Mall (Wii)" → "Coconut Mall"
    clean = re.sub(r'\s*\([^)]+\)', '', track_name).strip()

    # ── Strategy 1: exact wiki_file from tracks.json ──
    if wiki_file:
        url = try_get_url(wiki_file)
        if url:
            return url
        time.sleep(0.2)

    # ── Strategy 2: common MK8D naming variants ──
    if game_id in ('mk8dx', 'bcp'):
        candidates = [
            f"MK8D {clean} icon.png",
            f"MK8 {clean} icon.png",
            f"MK8D {clean} Icon.png",
            f"MK8DX {clean} icon.png",
            f"MK8D {clean}.png",
            f"MK8DBCP {clean} icon.png",
            f"MK8D BCP {clean} icon.png",
        ]
        for c in candidates:
            url = try_get_url(c)
            if url:
                return url
            time.sleep(0.15)

    # ── Strategy 3: MediaWiki search ──
    for search_query in [
        f"{clean} mario kart 8 icon",
        f"{clean} mario kart icon",
        f"{clean} MK8",
    ]:
        hits = search_wiki_files(search_query, limit=4)
        for fname in hits:
            # Only accept files that look like course icons
            low = fname.lower()
            if any(kw in low for kw in ('icon', 'mk8', 'course')):
                url = try_get_url(fname)
                if url:
                    return url
        time.sleep(0.3)
        if hits:
            break   # If we got search results but none had an image, stop

    return None


def download_image(url: str, dest: str) -> bool:
    """Download a URL to dest. Returns True on success."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        with open(dest, 'wb') as f:
            f.write(resp.content)
        return True
    except Exception as e:
        print(f"    Download error: {e}")
        return False


# ── Main ──────────────────────────────────────────────────────

def main():
    os.makedirs(IMAGES_DIR, exist_ok=True)

    with open(TRACKS_JSON, 'r', encoding='utf-8') as f:
        games = json.load(f)

    total = downloaded = skipped = failed = 0

    for game in games:
        game_name = game.get('game', '?')
        game_id   = game.get('game_id', '')
        tracks    = game.get('tracks', [])

        # Only attempt downloads for games that have wiki_file set OR are mk8dx/bcp
        attempt_games = {'mk8dx', 'bcp'}
        has_any = any(t.get('wiki_file') for t in tracks) or game_id in attempt_games
        if not has_any:
            skipped += len(tracks)
            total   += len(tracks)
            continue

        print(f"\n── {game_name} ──")

        for track in tracks:
            total += 1
            slug      = track.get('slug', '')
            wiki_file = track.get('wiki_file')
            name      = track.get('name', slug)

            dest = os.path.join(IMAGES_DIR, f'{slug}.png')
            if os.path.exists(dest):
                print(f"  ✓ {name} (cached)")
                skipped += 1
                continue

            print(f"  ↓ {name} … ", end='', flush=True)

            url = find_track_image(name, wiki_file, game_id)
            if url:
                if download_image(url, dest):
                    print("OK")
                    downloaded += 1
                else:
                    print("DOWNLOAD FAILED")
                    failed += 1
            else:
                print("not found on wiki (will use placeholder)")
                failed += 1

            time.sleep(0.3)

    print(f"\n✅ Image fetch complete.")
    print(f"   Downloaded : {downloaded}")
    print(f"   Cached     : {skipped}")
    print(f"   Not found  : {failed}")
    print(f"   Total      : {total}")
    if failed > 0:
        print(f"   {failed} tracks will show a coloured placeholder card in the app.")


if __name__ == '__main__':
    main()
