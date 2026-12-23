#!/usr/bin/env python3
"""Turn the candidate list into the StarScout platform index.

The candidates (from build_index.py) are repositories that some catalog already
publishes, plus popular GitHub projects. This pass proves the platform set by
reading the *file names* of each repository's newest stable release.

Why HTML instead of the GraphQL API: releases(last: 2) { releaseAssets } costs
several rate-limit points per repository, so a GITHUB_TOKEN (about 1000 points an
hour) cannot cover a catalog of thousands. The public release page already lists
the asset file names, costs no API quota, and is the same data.

Two requests per repository:
  GET /{owner}/{repo}/releases/latest                -> redirect reveals the tag
  GET /{owner}/{repo}/releases/expanded_assets/{tag} -> the asset names

Usage:
    python tools/enrich_releases.py --limit 2000 --max-seconds 900
    python tools/enrich_releases.py --limit 5 --verbose
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANDIDATES = os.path.join(ROOT, "data", "candidates.json")
INDEX = os.path.join(ROOT, "data", "index.json")

UA = "Mozilla/5.0 (compatible; StarScout-Index/1.1; +https://github.com/sudq666/StarScout)"

# Strict installer suffixes. A file name only counts when it *ends* with one of
# these, so "app-linux.tar.gz" never proves Linux and "tool-darwin-arm64" never
# proves macOS.
INSTALLER_SUFFIXES = (
    ("ios", (".ipa", ".tipa")),
    ("android", (".apk", ".apks")),
    ("macos", (".dmg", ".pkg")),
    ("windows", (".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle")),
    ("linux", (".appimage", ".deb", ".rpm", ".snap", ".flatpak")),
)

# Suffixes that look like a platform name but are not installable.
NON_INSTALLER = (".aab", ".tar.gz", ".tgz", ".tar.xz", ".zip", ".flatpakref", ".zsync")

ASSET_RE = re.compile(r"releases/download/[^\"'<>]+", re.IGNORECASE)
TAG_RE = re.compile(r"/releases/tag/([^/?#]+)")
DATE_RE = re.compile(r'datetime="(\d{4}-\d{2}-\d{2})T')


def platform_of(filename: str):
    lower = str(filename or "").strip().lower()
    if not lower:
        return None
    for suffix in NON_INSTALLER:
        if lower.endswith(suffix):
            return None
    for platform, suffixes in INSTALLER_SUFFIXES:
        for suffix in suffixes:
            if lower.endswith(suffix):
                return platform
    return None


def platforms_from_assets(names) -> list:
    found = []
    for name in names or ():
        platform = platform_of(name)
        if platform and platform not in found:
            found.append(platform)
    return found


def http_get(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def read_latest_release(full: str):
    """Return (tag, date, [asset names]) for the newest stable release."""
    req = urllib.request.Request(
        f"https://github.com/{full}/releases/latest",
        headers={"User-Agent": UA, "Accept-Language": "en"},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        final = resp.geturl()
        page = resp.read().decode("utf-8", "ignore")
    match = TAG_RE.search(final)
    if not match:
        return "", "", []
    tag = urllib.parse.unquote(match.group(1))
    date_match = DATE_RE.search(page)
    date = date_match.group(1) if date_match else ""

    fragment = http_get(
        f"https://github.com/{full}/releases/expanded_assets/{urllib.parse.quote(tag, safe='')}"
    )
    names = [(hit.rsplit("/", 1)[-1]) for hit in ASSET_RE.findall(fragment)]
    return tag, date, names


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return default


def save(index, entries):
    index["v"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    index["n"] = len(entries)
    index["r"] = dict(sorted(entries.items()))
    os.makedirs(os.path.dirname(INDEX), exist_ok=True)
    with open(INDEX, "w", encoding="utf-8") as handle:
        json.dump(index, handle, ensure_ascii=False, separators=(",", ":"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="how many candidates to read this run")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--max-seconds", type=int, default=0, help="soft wall-clock stop, in seconds")
    parser.add_argument("--refresh-days", type=int, default=2)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    candidates = load_json(CANDIDATES, {}).get("repositories", {})
    if not candidates:
        print("no candidates; run tools/build_index.py first", file=sys.stderr)
        return 2

    index = load_json(INDEX, {"v": "", "r": {}})
    entries = index.get("r") or {}

    started = time.time()
    fresh_cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - args.refresh_days * 86400))
    today = time.strftime("%Y-%m-%d", time.gmtime())

    todo = []
    for full, meta in candidates.items():
        known = entries.get(full)
        if known and str(known.get("at", "")) >= fresh_cutoff:
            continue
        todo.append((full, meta))
    # Popular projects first: they are the ones whose cards need real metadata and
    # the only realistic source of iOS and Windows installers.
    todo.sort(key=lambda item: (0 if "github" in ((item[1] or {}).get("src") or []) else 1, item[0]))
    if args.limit:
        todo = todo[: args.limit]
    print(f"candidates={len(candidates)} need-refresh={len(todo)}", flush=True)

    def work(item):
        full, meta = item
        try:
            tag, date, names = read_latest_release(full)
        except urllib.error.HTTPError as err:
            return full, meta, None, f"HTTP {err.code}"
        except Exception as err:  # noqa: BLE001
            return full, meta, None, str(err)[:60]
        return full, meta, (tag, date, names), None

    added = 0
    skipped = 0
    failed = 0
    done = 0

    def commit_result(result):
        nonlocal added, skipped, failed, done
        full, meta, payload, error = result
        done += 1
        if error:
            failed += 1
            if args.verbose and failed <= 10:
                print(f"  fail {full}: {error}", flush=True)
            return
        tag, date, names = payload
        platforms = platforms_from_assets(names)
        entry = {}
        for key in ("s", "f", "l", "u", "c", "d", "k"):
            if isinstance(meta, dict) and key in meta:
                entry[key] = meta[key]
        declared = (meta or {}).get("p") or []
        src = (meta or {}).get("src") or []
        source = "+".join(src) if isinstance(src, list) else str(src)
        if platforms:
            entry["p"] = platforms
            entry["src"] = "releases" + (f"+{source}" if source else "")
        elif declared:
            # A published cask still proves a macOS installer even when the project
            # ships no GitHub release of its own.
            entry["p"] = declared
            entry["src"] = "catalog" + (f"+{source}" if source else "")
        else:
            entries.pop(full, None)
            skipped += 1
            return
        entry["at"] = today
        if tag:
            entry["t"] = tag
        if date:
            entry["a"] = date
        entries[full] = entry
        added += 1

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for result in pool.map(work, todo):
            commit_result(result)
            if args.verbose and done % 25 == 0:
                print(f"  ... {done}/{len(todo)} added={added} skipped={skipped}", flush=True)
            if args.max_seconds and time.time() - started > args.max_seconds:
                print("time budget reached, stopping", flush=True)
                break
            if done % 500 == 0:
                save(index, entries)

    save(index, entries)
    print(
        f"entries={len(entries)} added={added} no-installer={skipped} failed={failed} "
        f"elapsed={time.time() - started:.0f}s"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
