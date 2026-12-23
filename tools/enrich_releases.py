#!/usr/bin/env python3
"""Turn the candidate list into the StarScout platform index.

The candidates (from build_index.py) only prove one platform each: a cask exists
for macOS, an F-Droid package for Android, a Flathub build for Linux. This pass
reads each repository's own releases to learn the *full* platform set, including
iOS and Windows, and records the metadata the app needs to render a card without
any extra request.

Two transports:
  * GraphQL (recommended, needs a token): 25 repositories per request
  * REST    (fallback, works anonymously at 60 requests/hour)

Usage:
    python tools/enrich_releases.py --token $GITHUB_TOKEN --budget 900 --max-seconds 900
    python tools/enrich_releases.py --rest-only --limit 10
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API = "https://api.github.com"
GRAPHQL = "https://api.github.com/graphql"

# Strict installer suffixes. A file name only counts when it *ends* with one of
these, so a source archive like "app-linux.tar.gz" never proves Linux and a
CLI binary like "tool-darwin-arm64" never proves macOS.
INSTALLER_SUFFIXES = (
    ("ios", (".ipa", ".tipa")),
    ("android", (".apk", ".apks")),
    ("macos", (".dmg", ".pkg")),
    ("windows", (".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle")),
    ("linux", (".appimage", ".deb", ".rpm", ".snap", ".flatpak")),
)

# Suffixes that look like a platform name but are not installable.
NON_INSTALLER = (".aab", ".tar.gz", ".tgz", ".tar.xz", ".zip", ".flatpakref")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANDIDATES = os.path.join(ROOT, "data", "candidates.json")
INDEX = os.path.join(ROOT, "data", "index.json")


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


def truncate(text: str, limit: int = 140) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def request(url: str, token: str, payload=None, timeout: int = 45):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "User-Agent": "StarScout-Index/1.0",
            "Accept": "application/vnd.github+json",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
        method="POST" if data else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        remaining = resp.headers.get("X-RateLimit-Remaining")
        return json.loads(resp.read().decode("utf-8")), remaining


GQL_FIELDS = """
stargazerCount forkCount description pushedAt createdAt isArchived
primaryLanguage { name }
repositoryTopics(first: 8) { nodes { topic { name } } }
releases(last: 2) {
  nodes {
    tagName publishedAt isDraft isPrerelease
    releaseAssets(first: 25) { nodes { name } }
  }
}
"""


def graphql_batch(repos, token):
    parts = []
    for position, full in enumerate(repos):
        owner, name = full.split("/", 1)
        parts.append(
            f'r{position}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) '
            f"{{ {GQL_FIELDS} }}"
        )
    return request(GRAPHQL, token, {"query": "query {\n" + "\n".join(parts) + "\n}"})


def entry_from_graphql(node):
    if not node:
        return None
    assets = []
    latest_tag = ""
    latest_date = ""
    for release in (node.get("releases") or {}).get("nodes") or []:
        if release.get("isDraft") or release.get("isPrerelease"):
            continue
        if not latest_tag:
            latest_tag = release.get("tagName") or ""
            latest_date = (release.get("publishedAt") or "")[:10]
        for asset in (release.get("releaseAssets") or {}).get("nodes") or []:
            assets.append(asset.get("name"))
    platforms = platforms_from_assets(assets)
    topic_nodes = ((node.get("repositoryTopics") or {}).get("nodes") or [])
    topics = [
        node_topic["topic"]["name"]
        for node_topic in topic_nodes
        if node_topic and node_topic.get("topic") and node_topic["topic"].get("name")
    ]
    return {
        "s": int(node.get("stargazerCount") or 0),
        "f": int(node.get("forkCount") or 0),
        "l": ((node.get("primaryLanguage") or {}).get("name") or ""),
        "u": (node.get("pushedAt") or "")[:10],
        "c": (node.get("createdAt") or "")[:10],
        "d": truncate(node.get("description")),
        "k": topics,
        "p": platforms,
        "t": latest_tag,
        "a": latest_date,
        "x": 1 if node.get("isArchived") else 0,
    }


def entry_from_rest(repo_json, releases):
    assets = []
    latest_tag = ""
    latest_date = ""
    for release in releases or ():
        if release.get("draft") or release.get("prerelease"):
            continue
        if not latest_tag:
            latest_tag = release.get("tag_name") or ""
            latest_date = (release.get("published_at") or "")[:10]
        for asset in release.get("assets") or ():
            assets.append(asset.get("name"))
    platforms = platforms_from_assets(assets)
    return {
        "s": int(repo_json.get("stargazers_count") or 0),
        "f": int(repo_json.get("forks_count") or 0),
        "l": repo_json.get("language") or "",
        "u": (repo_json.get("pushed_at") or "")[:10],
        "c": (repo_json.get("created_at") or "")[:10],
        "d": truncate(repo_json.get("description")),
        "k": (repo_json.get("topics") or [])[:8],
        "p": platforms,
        "t": latest_tag,
        "a": latest_date,
        "x": 1 if repo_json.get("archived") else 0,
    }


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return default


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    parser.add_argument("--budget", type=int, default=4500, help="stop before this much GraphQL quota is used")
    parser.add_argument("--rest-only", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--batch", type=int, default=25)
    parser.add_argument("--refresh-days", type=int, default=2)
    parser.add_argument("--max-seconds", type=int, default=0, help="soft wall-clock stop, in seconds")
    args = parser.parse_args()

    candidates = load_json(CANDIDATES, {}).get("repositories", {})
    if not candidates:
        print("no candidates; run tools/build_index.py first", file=sys.stderr)
        return 2

    index = load_json(INDEX, {"v": "", "r": {}})
    entries = index.get("r") or {}

    started = time.time()
    fresh_cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - args.refresh_days * 86400))

    todo = []
    for full, meta in candidates.items():
        known = entries.get(full)
        if known and known.get("p") and str(known.get("at", "")) >= fresh_cutoff:
            continue
        todo.append((full, meta))
    todo.sort(key=lambda item: item[0])
    if args.limit:
        todo = todo[: args.limit]
    print(f"candidates={len(candidates)} need-refresh={len(todo)}", flush=True)

    added = 0
    skipped = 0
    used = 0
    today = time.strftime("%Y-%m-%d", time.gmtime())

    def record(full, entry, meta):
        nonlocal added, skipped
        declared = (meta or {}).get("p") or []
        source = "+".join((meta or {}).get("src") or [])
        if not entry or not entry.get("p"):
            # No installer in the newest stable releases. Keep the catalog's own word for
            # it — a published cask still proves a macOS installer — and keep whatever
            # metadata the lookup returned, so the card still has stars and a description.
            if declared:
                merged = dict(entry or {})
                merged["p"] = declared
                merged["at"] = today
                merged["src"] = "catalog" + (f"+{source}" if source else "")
                entries[full] = merged
                added += 1
            else:
                entries.pop(full, None)
                skipped += 1
            return
        entry["at"] = today
        entry["src"] = "releases" + (f"+{source}" if declared and source else "")
        entries[full] = entry
        added += 1

    if not args.rest_only and args.token:
        for offset in range(0, len(todo), args.batch):
            if used >= args.budget:
                print(f"budget reached at {used} points", flush=True)
                break
            if args.max_seconds and time.time() - started > args.max_seconds:
                print(f"time budget reached at {time.time() - started:.0f}s", flush=True)
                break
            chunk = todo[offset : offset + args.batch]
            try:
                payload, remaining = graphql_batch([full for full, _ in chunk], args.token)
            except urllib.error.HTTPError as err:
                print(f"graphql HTTP {err.code}: {err.read()[:200]!r}", flush=True)
                break
            except Exception as err:  # noqa: BLE001
                print(f"graphql error: {err}", flush=True)
                break
            if remaining is not None:
                try:
                    left = int(remaining)
                except ValueError:
                    left = None
                if left is not None:
                    used = max(used, args.budget - left) if left < args.budget else used
                    if left < 200:
                        print(f"quota low ({left}), stopping", flush=True)
                        break
            data = (payload.get("data") or {})
            for position, (full, meta) in enumerate(chunk):
                node = data.get(f"r{position}")
                record(full, entry_from_graphql(node), meta)
            if offset % (args.batch * 8) == 0:
                print(f"  ... {offset + len(chunk)}/{len(todo)} used~{used}", flush=True)
                save(index, entries)
            time.sleep(0.4)
    else:
        for full, meta in todo:
            try:
                repo_json, _ = request(f"{API}/repos/{full}", args.token)
                releases, _ = request(f"{API}/repos/{full}/releases?per_page=3", args.token)
            except urllib.error.HTTPError as err:
                if err.code in (403, 429):
                    print(f"rate limited at {full}; stopping", flush=True)
                    break
                record(full, None, meta)
                continue
            except Exception:  # noqa: BLE001
                continue
            record(full, entry_from_rest(repo_json, releases), meta)
            time.sleep(0.7)

    save(index, entries)
    print(f"entries={len(entries)} updated={added} no-installer={skipped} elapsed={time.time() - started:.0f}s")
    return 0


def save(index, entries):
    index["v"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    index["n"] = len(entries)
    index["r"] = dict(sorted(entries.items()))
    with open(INDEX, "w", encoding="utf-8") as handle:
        json.dump(index, handle, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    sys.exit(main())
