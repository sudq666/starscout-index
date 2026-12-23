#!/usr/bin/env python3
"""Build the StarScout platform candidate index.

Two kinds of candidates go in:

  * Catalog facts — a repository whose distributor already proves a platform:
      Homebrew Cask -> macOS, F-Droid -> Android, Flathub -> Linux
  * Popular projects — GitHub search for the most starred maintained
    repositories, plus the iOS / macOS / Android / Windows / Linux topics. These
    carry stars, a description and topics, and are the only realistic source of
    iOS and Windows installers.

Only factual fields are extracted: repository path, stars, description, topics
and which platform a catalog proves. No binary, icon or README is copied, so the
output stays a set of facts rather than a derived copy of an upstream catalog.

A second pass (enrich_releases.py) reads each candidate's releases and proves the
platform set from installer file names.

Usage:
    python tools/build_index.py --token $GITHUB_TOKEN
    python tools/build_index.py --skip-github --skip-flathub
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

CASK_URL = "https://formulae.brew.sh/api/cask.json"
FDROID_URL = "https://f-droid.org/repo/index-v1.json"
FLATHUB_URL = "https://dl.flathub.org/repo/appstream/x86_64/appstream.xml.gz"
SEARCH_URL = "https://api.github.com/search/repositories"

UA = "StarScout-Index/1.0 (+https://github.com/sudq666/StarScout)"

# Search queries: the first one is the broad "popular and alive" sweep, the rest
# make sure each platform's topic is represented even when its projects are small.
GITHUB_QUERIES = (
    ("stars:>400 pushed:>2025-06-01", 10),
    ("topic:ios stars:>60", 2),
    ("topic:macos stars:>200", 3),
    ("topic:android stars:>400", 3),
    ("topic:windows stars:>200", 2),
    ("topic:linux stars:>400", 2),
)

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


def search_page(query: str, page: int, token: str):
    url = f"{SEARCH_URL}?q={urllib.parse.quote(query)}&sort=stars&order=desc&per_page=100&page={page}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/vnd.github+json",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def collect_github(token: str) -> dict:
    """Popular maintained repositories, with the metadata a card needs."""
    out = {}
    for query, pages in GITHUB_QUERIES:
        for page in range(1, pages + 1):
            try:
                payload = search_page(query, page, token)
            except urllib.error.HTTPError as err:
                print(f"github search {err.code} on {query!r} page {page}", flush=True)
                break
            except Exception as err:  # noqa: BLE001
                print(f"github search error on {query!r}: {err}", flush=True)
                break
            items = payload.get("items") or []
            if not items:
                break
            for item in items:
                full = item.get("full_name") or ""
                if not full or item.get("archived") or item.get("fork"):
                    continue
                out[full] = {
                    "s": int(item.get("stargazers_count") or 0),
                    "f": int(item.get("forks_count") or 0),
                    "l": item.get("language") or "",
                    "u": (item.get("pushed_at") or "")[:10],
                    "c": (item.get("created_at") or "")[:10],
                    "d": re.sub(r"\s+", " ", str(item.get("description") or "")).strip()[:140],
                    "k": (item.get("topics") or [])[:8],
                }
            print(f"  github {query!r} page {page}: {len(out)} total", flush=True)
            time.sleep(1.2 if token else 6.0)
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
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    parser.add_argument("--skip-cask", action="store_true")
    parser.add_argument("--skip-fdroid", action="store_true")
    parser.add_argument("--skip-flathub", action="store_true")
    parser.add_argument("--skip-github", action="store_true")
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

    popular = {}
    if not args.skip_github:
        popular = collect_github(args.token)
        print(f"github   : {len(popular)} repositories", flush=True)

    merged = merge(*sources.values())
    # Popular repositories the catalogs never mentioned still belong in the index:
    # enrich_releases.py is what decides whether they really ship an installer.
    for repo in popular:
        merged.setdefault(repo, set())

    repositories = {}
    for repo, platforms in sorted(merged.items()):
        entry = {
            "p": sorted(platforms),
            "src": sorted(name for name, entries in sources.items() if repo in entries) or ["github"],
        }
        extra = popular.get(repo)
        if extra:
            entry.update(extra)
        repositories[repo] = entry

    payload = {
        "builtAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "generator": "tools/build_index.py",
        "sources": {
            **{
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
            **({"github": {"repositories": len(popular), "catalog": SEARCH_URL}} if popular else {}),
        },
        "repositories": repositories,
    }

    out_path = args.out
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"), sort_keys=False)

    by_platform = {}
    undeclared = 0
    for entry in repositories.values():
        if not entry["p"]:
            undeclared += 1
        for platform in entry["p"]:
            by_platform[platform] = by_platform.get(platform, 0) + 1
    print(f"merged   : {len(repositories)} repositories -> {out_path} (no declared platform: {undeclared})")
    print("declared : " + ", ".join(f"{k}={v}" for k, v in sorted(by_platform.items())))
    print(f"elapsed  : {time.time() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
