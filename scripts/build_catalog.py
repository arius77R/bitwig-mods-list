#!/usr/bin/env python3
"""Builds catalog.json for Patchbay Launcher (format 1).

For every known source (sources.json in this repository plus the launcher's built-in ones) it stores the
complete release list (what GET /repos/{repo}/releases returns, page after page, trimmed to the fields the
launcher reads) and the recursive file tree of the default branch (GET /repos/{repo}/git/trees/HEAD?recursive=1).
The launcher answers those API requests from this file, read through raw.githubusercontent.com.

The file is rewritten only when a repository's data changed, or once a day (generated_at is the launcher's
sign that the Action still runs: it ignores a catalog older than 48 hours). Standard library only.

  GITHUB_TOKEN=... python3 scripts/build_catalog.py --out catalog.json [--sources sources.json]
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request

FORMAT = 1
API = "https://api.github.com"
PAGE, MAX_PAGES = 100, 5          # as the launcher (Mods.PAGE, Mods.MAX_PAGES)
HEARTBEAT = dt.timedelta(hours=20)  # rewrite at least this often, even unchanged
# The launcher's built-in sources (Sources.BUILTIN) and the launcher itself (its self-update reads /releases/latest).
BUILTIN = [
    "shaboogen-dev/Patchbay",
    "shaboogen-dev/Mods",
    "polarity/bitwig-mods",
    "polarity/bitwig-devices",
    "csabacsaba/bw6themes",
    "arius77R/patchbay-launcher",
]
RELEASE_KEYS = ["tag_name", "name", "draft", "prerelease", "html_url", "published_at", "created_at", "body"]
ASSET_KEYS = ["name", "browser_download_url", "digest", "created_at", "updated_at", "size"]
TREE_KEYS = ["path", "type", "sha", "size"]


class RateLimited(Exception):
    """GitHub's hourly limit is used up and does not come back soon enough to wait for it."""


MAX_WAIT = 300  # seconds we are willing to wait for the limit to come back; longer: stop and keep the old data


def get(path):
    """GET an API path; returns (status, parsed JSON or None). Raises RateLimited when the limit is used up."""
    req = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "bitwig-mods-list-catalog",
    })
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (404, 409, 451):   # gone, empty repository, blocked: not in the catalog
                return e.code, None
            if e.code in (403, 429):        # the limit (or GitHub's abuse protection)
                wait = None
                if e.headers.get("Retry-After", "").isdigit():
                    wait = int(e.headers["Retry-After"])
                elif e.headers.get("X-RateLimit-Remaining") == "0" and e.headers.get("X-RateLimit-Reset", "").isdigit():
                    wait = max(1, int(e.headers["X-RateLimit-Reset"]) - int(time.time()) + 1)
                if wait is None or wait > MAX_WAIT or attempt == 2:
                    raise RateLimited(f"HTTP {e.code} for {path}, limit comes back in {wait if wait is not None else '?'} s")
                print(f"rate limited, waiting {wait} s", file=sys.stderr)
                time.sleep(wait)
                continue
            if e.code >= 500 and attempt < 2:
                time.sleep(5)
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < 2:
                time.sleep(5)
                continue
            raise
    return 0, None


def releases(repo):
    out = []
    for page in range(1, MAX_PAGES + 1):
        status, data = get(f"/repos/{repo}/releases?per_page={PAGE}&page={page}")
        if status != 200 or not isinstance(data, list):
            return None if page == 1 else out
        for r in data:
            if r.get("draft"):
                continue
            item = {k: r.get(k) for k in RELEASE_KEYS if k in r}
            item["assets"] = [{k: a.get(k) for k in ASSET_KEYS if k in a} for a in r.get("assets", [])]
            out.append(item)
        if len(data) < PAGE:
            break
    return out


def tree(repo):
    status, data = get(f"/repos/{repo}/git/trees/HEAD?recursive=1")
    if status != 200 or not isinstance(data, dict):
        return None
    return {"truncated": bool(data.get("truncated")),
            "tree": [{k: e.get(k) for k in TREE_KEYS if k in e} for e in data.get("tree", [])]}


def known_repos(sources_file):
    repos = list(BUILTIN)
    try:
        with open(sources_file, encoding="utf-8") as f:
            for s in json.load(f).get("sources", []):
                repo = str(s.get("repo", "")).strip().strip("/")
                if repo.count("/") == 1:
                    repos.append(repo)
    except FileNotFoundError:
        print(f"warning: {sources_file} not found, built-in sources only", file=sys.stderr)
    seen, out = set(), []
    for r in repos:
        if r.lower() not in seen:
            seen.add(r.lower())
            out.append(r)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="catalog.json")
    ap.add_argument("--sources", default="sources.json")
    args = ap.parse_args()

    old = None
    try:
        with open(args.out, encoding="utf-8") as f:
            old = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    kept = old.get("repos", {}) if isinstance(old, dict) and old.get("format") == FORMAT else {}

    repos, limited = {}, False
    for repo in known_repos(args.sources):
        key = repo.lower()
        if limited:                       # the limit is used up: what the last run found stays
            if key in kept:
                repos[key] = kept[key]
            continue
        entry = {}
        try:
            rel = releases(repo)
            if rel is not None:
                entry["releases"] = rel
            tr = tree(repo)
            if tr is not None:
                entry["tree"] = tr
        except RateLimited as e:
            print(f"::warning::{e}: the rest keeps the last run's data", file=sys.stderr)
            limited = True
            if key in kept:
                repos[key] = kept[key]
            continue
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            print(f"::warning::{repo}: {e}; keeping the last run's data", file=sys.stderr)
            if key in kept:
                repos[key] = kept[key]
            continue
        if entry:
            repos[key] = entry
        print(f"{repo}: {len(entry.get('releases', []))} releases, "
              f"{len(entry.get('tree', {}).get('tree', []))} tree entries", file=sys.stderr)

    if not repos:
        print("error: nothing could be read from GitHub; catalog.json left as it is", file=sys.stderr)
        sys.exit(1)

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    if old and old.get("format") == FORMAT and old.get("repos") == repos:
        try:
            at = dt.datetime.fromisoformat(str(old.get("generated_at")).replace("Z", "+00:00"))
            if now - at < HEARTBEAT:
                print("unchanged; catalog.json left as it is", file=sys.stderr)
                return
        except ValueError:
            pass
    catalog = {"format": FORMAT, "generated_at": now.isoformat().replace("+00:00", "Z"), "repos": repos}
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        f.write("\n")
    os.replace(tmp, args.out)
    print(f"wrote {args.out}: {len(repos)} repositories, {os.path.getsize(args.out)} bytes", file=sys.stderr)


if __name__ == "__main__":
    main()
