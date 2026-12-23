# Third-party sources

This repository stores **facts only**: which public GitHub repository publishes an
installer for which platform. It does not copy or redistribute descriptions,
icons, READMEs, screenshots or binaries from any upstream project.

## Catalogs used to discover candidates

| Source | What is read | Upstream license |
|---|---|---|
| [Homebrew Cask](https://formulae.brew.sh/docs/api/) | `url` / `homepage` fields, to learn a repository ships a macOS build | BSD-2-Clause (cask definitions) |
| [F-Droid](https://f-droid.org/) | `sourceCode` field of each app, to learn a repository ships an Android build | AGPL-3.0 (client code); the index file itself is public data |
| [Flathub](https://flathub.org/) | AppStream `url` nodes, to learn a repository ships a Linux build | AppStream metadata is supplied by each upstream project (commonly CC0-1.0 or MIT) |

Repository paths and installer file names are factual data. Only the specific
fields above are extracted; nothing is mirrored and every download always links
back to GitHub.

## GitHub API

Repository metadata and release asset names are read through the public GitHub
API under its normal terms. StarScout is an independent client and is not
affiliated with or endorsed by GitHub.
