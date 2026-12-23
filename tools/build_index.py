#!/usr/bin/env python3
"""Build the StarScout platform candidate index from public package catalogs.

Nothing here calls the GitHub API. Every candidate comes from a catalog that
already knows an application ships a real installer for a platform:

  * Homebrew Cask  (formulae.brew.sh/api/cask.json)  -> macOS
  * F-Droid        (f-droid.org/repo/index-v1.json)  -> Android
  * Flathub        (appstream.xml.gz)                -> Linux

Only factual fields are extracted: the repository path and which platform that
catalog proves. No description, icon, README or binary is copied, so the output
is a set of facts rather than a derived copy of any upstream catalog.

A second pass (enrich_releases.py) then reads each candidate's releases to learn
the *full* platform set, including iOS and Windows.

Usage:
    python tools/build_index.py                 # -> data/candidates.json
    python tools/build_index.py --skip-flathub
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

CASK_URL = "https://formulae.brew.sh/api/cask.json"
FDROID_URL = "https://f-droid.org/repo/index-v1.json"
FLATHUB_URL = "https://dl.flathub.org/repo/appstream/x86_64/appstream.xml.gz"

UA = "StarScout-Index/1.0 (+https://github.com/sudq666/StarScout)"

GH_RE = re.compile(
    r"github\.com[/:]([A-Za-z0-9][A-Za-z0-9_.-]*)/([A-Za-z0-9][A-Za-z0-9_.-]*)",
    re.IGNORECASE,
)

# Path segments that appear inside github.com URLs but are never repositories.
RESERVED = {
    "about", "apps", "blog", "collections", "contact", "customer-stories",
    "enterprise", "events", "explore", "features", "join", "login", "marketplace",
    "new", "notifications", "orgs", "pricing", "readme", "search", "security",
    "settings", "site", "sponsors", "team", "topics", "trending", "users", "watching",
}

# A trailing token that looks like a file is a path tail, not the repo name.
FILE_EXT = (
    ".apk", ".ipa", ".dmg", ".pkg", ".exe", ".msi", ".msix", ".appimage", ".deb",
    ".rpm", ".flatpak", ".flatpakref", ".snap", ".zip", ".tar", ".gz", ".xz", ".bz2",
    ".7z", ".rar", ".png", ".svg", ".jpg", ".jpeg", ".gif", ".webp", ".md", ".txt",
    ".json", ".yml", ".yaml", ".sh", ".py", ".rb", ".pl", ".html", ".htm", ".xml",
)


CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".cache")


def fetch(url: str, cache_name: str, timeout: int = 300) -> bytes:
    """Return the decompressed catalog body, reusing a local cache when present.

    A cached file lets the job run offline (and lets a pre-downloaded copy be
    dropped in by hand when a runner cannot reach the catalog directly).
    """
    local = os.path.normpath(os.path.join(CACHE_DIR, cache_name))
    if os.path.exists(local) and os.path.getsize(local) > 1024:
        with open(local, "rb") as handle:
            return handle.read()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
    if url.lower().endswith(".gz"):
        raw = gzip.decompress(raw)
    os.makedirs(os.path.dirname(local), exist_ok=True)
    with open(local, "wb") as handle:
        handle.write(raw)
    return raw


def repos_in(value) -> set:
    """Pull every owner/repo path out of an arbitrary string/list/dict value."""
    if not value:
        return set()
    if isinstance(value, (list, tuple, set)):
        out = set()
        for item in value:
            out |= repos_in(item)
        return out
    if isinstance(value, dict):
        return repos_in(value.get("url") or value.get("homepage") or "")
    found = set()
    for match in GH_RE.finditer(str(value)):
        owner, name = match.group(1), match.group(2)
        if name.lower().endswith(".git"):
            name = name[:-4]
        if owner.lower() in RESERVED or name.lower() in RESERVED:
            continue
        if name.lower().endswith(FILE_EXT) or name.startswith("."):
            continue
        if len(owner) < 2 or len(name) < 2:
            continue
        found.add(f"{owner}/{name}")
    return found


def collect_cask() -> dict:
    data = json.loads(fetch(CASK_URL, "cask.json"))
    out = {}
    for cask in data:
        if not isinstance(cask, dict):
            continue
        for repo in repos_in(cask.get("url")):
            out.setdefault(repo, set()).add("macos")
        # A cask without a GitHub download URL may still point at the repo.
        if not repos_in(cask.get("url")):
            for repo in repos_in(cask.get("homepage")):
                out.setdefault(repo, set()).add("macos")
    return out


def collect_fdroid() -> dict:
    data = json.loads(fetch(FDROID_URL, "fdroid-index-v1.json"))
    apps = data.get("apps") or []
    out = {}
    for app in apps:
        if not isinstance(app, dict):
            continue
        for repo in repos_in(app.get("sourceCode")):
            out.setdefault(repo, set()).add("android")
    return out


def collect_flathub() -> dict:
    raw = fetch(FLATHUB_URL, "flathub-appstream.xml")
    root = ET.fromstring(raw)
    out = {}
    for component in root.iter("component"):
        for url_node in component.iter("url"):
            for repo in repos_in(url_node.text):
                out.setdefault(repo, set()).add("linux")
    return out


def merge(*maps) -> dict:
    merged = {}
    for source in maps:
        for repo, platforms in source.items():
            merged.setdefault(repo, set()).update(platforms)
    return merged


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=os.path.join("data", "candidates.json"))
    parser.add_argument("--skip-cask", action="store_true")
    parser.add_argument("--skip-fdroid", action="store_true")
    parser.add_argument("--skip-flathub", action="store_true")
    args = parser.parse_args()

    started = time.time()
    sources = {}

    if not args.skip_cask:
        sources["cask"] = collect_cask()
        print(f"cask     : {len(sources['cask'])} repositories", flush=True)
    if not args.skip_fdroid:
        sources["fdroid"] = collect_fdroid()
        print(f"fdroid   : {len(sources['fdroid'])} repositories", flush=True)
    if not args.skip_flathub:
        sources["flathub"] = collect_flathub()
        print(f"flathub  : {len(sources['flathub'])} repositories", flush=True)

    merged = merge(*sources.values())
    payload = {
        "builtAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "generator": "tools/build_index.py",
        "sources": {
            name: {
                "repositories": len(entries),
                "catalog": {
                    "cask": CASK_URL,
                    "fdroid": FDROID_URL,
                    "flathub": FLATHUB_URL,
                }[name],
            }
            for name, entries in sources.items()
        },
        "repositories": {
            repo: {"p": sorted(platforms), "src": sorted(
                name for name, entries in sources.items() if repo in entries
            )}
            for repo, platforms in sorted(merged.items())
        },
    }

    out_path = args.out
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"), sort_keys=False)

    by_platform = {}
    for entry in payload["repositories"].values():
        for platform in entry["p"]:
            by_platform[platform] = by_platform.get(platform, 0) + 1
    print(f"merged   : {len(merged)} repositories -> {out_path}")
    print("declared : " + ", ".join(f"{k}={v}" for k, v in sorted(by_platform.items())))
    print(f"elapsed  : {time.time() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
