# StarScout platform index

Which GitHub repositories actually ship an installer, and for which platform.
StarScout reads this index instead of checking repositories one by one, so a
search costs no GitHub requests at all.

## Files

- `data/candidates.json` - repositories that a package catalog already lists
  (Homebrew Cask, F-Droid, Flathub), each with the platform that catalog proves.
- `data/index.json` - the shipped index. One entry per repository:

| field | meaning |
|---|---|
| `p` | platforms with a real installer: `ios` `android` `macos` `windows` `linux` |
| `s` | stargazers |
| `f` | forks |
| `l` | primary language |
| `d` | description (trimmed) |
| `k` | topics (up to 8) |
| `u` | pushed at, `YYYY-MM-DD` |
| `c` | created at, `YYYY-MM-DD` |
| `t` | newest stable release tag |
| `a` | newest stable release date |
| `at` | when this entry was verified |
| `src` | where the platform facts came from |

An installer only counts when the asset file name ends with a real package
suffix: `.ipa` `.apk` `.dmg` `.pkg` `.exe` `.msi` `.appimage` `.deb` `.rpm`
`.snap` `.flatpak`. Source archives (`app-linux.tar.gz`) and CLI binaries inside
them (`tool-darwin-arm64`) never count, and `.aab` is not installable.

## Running it

```
python tools/build_index.py
python tools/enrich_releases.py --token $GITHUB_TOKEN --budget 4200
```

`build_index.py` needs no token. `enrich_releases.py` uses GraphQL at 25
repositories per request and stops on its own before the quota runs out; the next
run continues where it stopped, because entries verified in the last two days are
skipped.
