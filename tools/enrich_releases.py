#!/usr/bin/env python3
"""Turn the candidate list into the StarScout platform index.

Two passes, cheapest first.

1. Declared pass (no network at all). The three catalogs already *are* a platform
   proof: anything Homebrew ships as a cask has a macOS installer, anything on
   F-Droid is an Android app, anything on Flathub is a Linux package. Those
   repositories enter the index immediately from the catalog field, so a client
   asking "\u6709 macOS \u5b89\u88c5\u5305\u5417" gets an answer without any API call.

2. Release pass (one request per repository). Repositories that only came in from
   the GitHub search have no declared platform, so their newest stable release is
   read to see which installer file names it actually ships. `/releases/latest`
   is a normal REST call: one request per repository, 5000/hour with a token, so
   a few thousand repositories fit comfortably. The HTML page is kept as a
   fallback for when no token is configured.

Usage:
    python tools/enrich_releases.py                     # full run (needs GITHUB_TOKEN)
    python tools/enrich_releases.py --no-requests       # declared platforms only, offline
    python tools/enrich_releases.py --limit 1500 --max-seconds 900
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

UA = "Mozilla/5.0 (compatible; StarScout-Index/1.2; +https://github.com/sudq666/StarScout)"
TOKEN = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""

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


def rest_latest(full: str):
    """Newest stable release through the REST API: one request, no GraphQL cost."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{full}/releases/latest",
        headers={
            "User-Agent": UA,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            **({"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}),
        },
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    assets = [str(a.get("name") or "") for a in (data.get("assets") or [])]
    published = str(data.get("published_at") or "")[:10]
    return str(data.get("tag_name") or ""), published, assets


def html_latest(full: str):
    """Fallback: the public release page, which costs no API quota."""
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
    names = [hit.rsplit("/", 1)[-1] for hit in ASSET_RE.findall(fragment)]
    return tag, date, names


def read_latest_release(full: str):
    if TOKEN:
        try:
            return rest_latest(full)
        except urllib.error.HTTPError as err:
            if err.code != 404:
                raise
            return "", "", []
    return html_latest(full)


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


def meta_fields(meta):
    out = {}
    for key in ("s", "f", "l", "u", "c", "d", "k"):
        if isinstance(meta, dict) and key in meta:
            out[key] = meta[key]
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="how many release reads this run")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-seconds", type=int, default=0, help="soft wall-clock stop, in seconds")
    parser.add_argument("--refresh-days", type=int, default=2)
    parser.add_argument("--no-requests", action="store_true", help="declared platforms only, no network")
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

    # \u2500\u2500 Pass 1: declared platforms, no network \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    declared_added = 0
    for full, meta in candidates.items():
        declared = (meta or {}).get("p") or []
        if not declared:
            continue
        known = entries.get(full) or {}
        # A release-proven entry is stronger evidence; never downgrade it.
        if str(known.get("src", "")).startswith("releases"):
            continue
        entry = meta_fields(meta)
        entry["p"] = list(dict.fromkeys(declared))
        entry["src"] = "catalog"
        entry["at"] = today
        entries[full] = entry
        declared_added += 1
    print(
        f"declared: candidates={len(candidates)} added={declared_added} entries={len(entries)}",
        flush=True,
    )

    if args.no_requests:
        save(index, entries)
        print(f"entries={len(entries)} (declared only) elapsed={time.time() - started:.0f}s")
        return 0

    # \u2500\u2500 Pass 2: read newest release for repositories with no declared platform \u2500
    todo = []
    for full, meta in candidates.items():
        if (meta or {}).get("p"):
            continue
        known = entries.get(full)
        if known and str(known.get("at", "")) >= fresh_cutoff:
            continue
        todo.append((full, meta))
    todo.sort(key=lambda item: item[0])
    if args.limit:
        todo = todo[: args.limit]
    print(f"release pass: need={len(todo)} token={'yes' if TOKEN else 'no'}", flush=True)

    added = 0
    skipped = 0
    failed = 0
    done = 0

    def work(item):
        full, meta = item
        try:
            tag, date, names = read_latest_release(full)
        except urllib.error.HTTPError as err:
            return full, meta, None, f"HTTP {err.code}"
        except Exception as err:  # noqa: BLE001
            return full, meta, None, str(err)[:60]
        return full, meta, (tag, date, names), None

    def commit_result(result):
        nonlocal added, skipped, failed, done
        full, meta, payload, error = result
        done += 1
        if error:
            failed += 1
            if args.verbose and failed <= 5:
                print(f"  fail {full}: {error}", flush=True)
            return
        tag, date, names = payload
        platforms = platforms_from_assets(names)
        if not platforms:
            skipped += 1
            return
        entry = meta_fields(meta)
        entry["p"] = platforms
        source = (meta or {}).get("src") or []
        source = "+".join(source) if isinstance(source, list) else str(source)
        entry["src"] = "releases" + (f"+{source}" if source else "")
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
            if args.verbose and done % 200 == 0:
                print(f"  ... {done}/{len(todo)} added={added} failed={failed}", flush=True)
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
