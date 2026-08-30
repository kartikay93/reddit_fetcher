#!/usr/bin/env python3
"""
reddit_fetcher.py

Fetches posts, comments, and subreddit ("group") info from Reddit.

Two access modes:
1. Public JSON endpoints (default) — no credentials needed, but Reddit
   rate-limits/blocks these more aggressively, especially search.
2. OAuth app-only mode (recommended for search) — free, no password
   required. Get a client_id/secret at https://www.reddit.com/prefs/apps
   (choose app type "script"), then either:
     export REDDIT_CLIENT_ID=xxxx
     export REDDIT_CLIENT_SECRET=yyyy
   or pass --client-id / --client-secret on the command line.
   The script automatically switches to OAuth when these are present.

Usage examples:
    python reddit_fetcher.py python                      # shorthand keyword search
    python reddit_fetcher.py search "machine learning"    # same, explicit
    python reddit_fetcher.py posts python --limit 10
    python reddit_fetcher.py posts python --limit 10 --sort top --time week
    python reddit_fetcher.py comments python 1abcxyz
    python reddit_fetcher.py subreddit python

Output:
    Prints a summary to stdout and saves full results (json or csv) to ./reddit_output/
"""

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

PUBLIC_BASE_URL = "https://www.reddit.com"
OAUTH_BASE_URL = "https://oauth.reddit.com"
TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
# Reddit blocks the default python-requests user agent, so set a descriptive one.
USER_AGENT = "reddit-fetcher-script/1.0 (by u/your_username)"
OUTPUT_DIR = "reddit_output"

# Populated at runtime by _get_oauth_token() if credentials are available.
_OAUTH_TOKEN = {"value": None, "expires_at": 0}


def _get_oauth_token(client_id, client_secret):
    """
    Get an app-only OAuth token (client_credentials grant).
    This does NOT need a Reddit username/password — just the free
    client_id/secret pair from https://www.reddit.com/prefs/apps.
    """
    now = time.time()
    if _OAUTH_TOKEN["value"] and now < _OAUTH_TOKEN["expires_at"]:
        return _OAUTH_TOKEN["value"]

    resp = requests.post(
        TOKEN_URL,
        auth=(client_id, client_secret),
        data={"grant_type": "client_credentials"},
        headers={"User-Agent": USER_AGENT},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    _OAUTH_TOKEN["value"] = data["access_token"]
    _OAUTH_TOKEN["expires_at"] = now + data.get("expires_in", 3600) - 60
    return _OAUTH_TOKEN["value"]


def _get(path, params=None, retries=3, backoff=2, client_id=None, client_secret=None):
    """
    GET a Reddit JSON endpoint with basic retry/backoff for rate limits.
    `path` is a URL path like "/r/python/hot.json" or "/search.json".
    Uses OAuth (oauth.reddit.com) if client_id/client_secret are supplied
    (or found in REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET env vars),
    otherwise falls back to the public www.reddit.com endpoints.
    """
    client_id = client_id or os.environ.get("REDDIT_CLIENT_ID")
    client_secret = client_secret or os.environ.get("REDDIT_CLIENT_SECRET")

    headers = {"User-Agent": USER_AGENT}
    if client_id and client_secret:
        try:
            token = _get_oauth_token(client_id, client_secret)
            headers["Authorization"] = f"Bearer {token}"
            base = OAUTH_BASE_URL
        except requests.HTTPError as e:
            print(f"OAuth token request failed ({e}); falling back to public endpoint.", file=sys.stderr)
            base = PUBLIC_BASE_URL
    else:
        base = PUBLIC_BASE_URL

    url = f"{base}{path}"
    for attempt in range(retries):
        resp = requests.get(url, headers=headers, params=params, timeout=15)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 429:  # rate limited
            wait = backoff ** (attempt + 1)
            print(f"Rate limited, waiting {wait}s...", file=sys.stderr)
            time.sleep(wait)
            continue
        if resp.status_code in (401, 403) and base == OAUTH_BASE_URL:
            raise RuntimeError(
                "Reddit rejected the OAuth request (401/403). Double-check "
                "REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET are correct and the "
                "app type at reddit.com/prefs/apps is set to 'script'."
            )
        if resp.status_code == 403 and base == PUBLIC_BASE_URL:
            raise RuntimeError(
                "Reddit rejected the public request (403) — this happens often for "
                "search or high-volume use. Set up free OAuth credentials (see the "
                "top of this file) and re-run with --client-id/--client-secret or "
                "the REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET env vars."
            )
        resp.raise_for_status()
    raise RuntimeError(f"Failed to fetch {url} after {retries} retries")


def _save(data, filename, fmt="json", output_path=None):
    """
    Save data to disk as json or csv.
    - filename: default name used when --output isn't given
    - output_path: explicit path/filename from --output (overrides filename + OUTPUT_DIR)
    - data may be a list of flat dicts (posts/comments/search results) or a
      dict (subreddit info / comments payload with a nested "comments" list)
    """
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    path = output_path or os.path.join(OUTPUT_DIR, filename)

    if fmt == "json":
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    elif fmt == "csv":
        rows = data
        # comments payload is {"post": {...}, "comments": [...]}; write the comments list
        if isinstance(data, dict) and "comments" in data:
            rows = data["comments"]
        elif isinstance(data, dict):
            rows = [data]

        if not rows:
            with open(path, "w", encoding="utf-8") as f:
                f.write("")
        else:
            fieldnames = list(rows[0].keys())
            with open(path, "w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)

    print(f"Saved -> {path}")


def _fmt_time(unix_ts):
    return datetime.fromtimestamp(unix_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# ---------------------------------------------------------------------------
# Posts
# ---------------------------------------------------------------------------

def fetch_posts(subreddit, limit=25, sort="hot", time_filter="all", client_id=None, client_secret=None):
    """
    Fetch posts from a subreddit.
    sort: hot | new | top | rising | controversial
    time_filter (only used for top/controversial): hour|day|week|month|year|all
    """
    path = f"/r/{subreddit}/{sort}.json"
    params = {"limit": min(limit, 100)}
    if sort in ("top", "controversial"):
        params["t"] = time_filter

    posts = []
    after = None
    while len(posts) < limit:
        if after:
            params["after"] = after
        data = _get(path, params=params, client_id=client_id, client_secret=client_secret)
        children = data["data"]["children"]
        if not children:
            break
        for child in children:
            d = child["data"]
            posts.append({
                "id": d.get("id"),
                "title": d.get("title"),
                "author": d.get("author"),
                "subreddit": d.get("subreddit"),
                "score": d.get("score"),
                "upvote_ratio": d.get("upvote_ratio"),
                "num_comments": d.get("num_comments"),
                "created_utc": d.get("created_utc"),
                "created_readable": _fmt_time(d["created_utc"]) if d.get("created_utc") else None,
                "url": d.get("url"),
                "permalink": f"{PUBLIC_BASE_URL}{d.get('permalink')}" if d.get("permalink") else None,
                "selftext": d.get("selftext"),
                "is_video": d.get("is_video"),
                "over_18": d.get("over_18"),
                "flair": d.get("link_flair_text"),
            })
            if len(posts) >= limit:
                break
        after = data["data"].get("after")
        if not after:
            break
        time.sleep(1)  # be polite to Reddit's servers

    return posts[:limit]


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------

def fetch_comments(subreddit, post_id, limit=None, sort="best", client_id=None, client_secret=None):
    """
    Fetch all comments for a given post (flattened, with depth preserved).
    sort: best | top | new | controversial | old | qa
    """
    path = f"/r/{subreddit}/comments/{post_id}.json"
    params = {"sort": sort}
    if limit:
        params["limit"] = limit

    data = _get(path, params=params, client_id=client_id, client_secret=client_secret)
    # data[0] = the post itself, data[1] = comment tree
    post_info = data[0]["data"]["children"][0]["data"]
    comment_listing = data[1]["data"]["children"]

    comments = []

    def walk(node, depth=0):
        if node.get("kind") != "t1":  # skip "more" stubs
            return
        d = node["data"]
        comments.append({
            "id": d.get("id"),
            "author": d.get("author"),
            "body": d.get("body"),
            "score": d.get("score"),
            "depth": depth,
            "created_utc": d.get("created_utc"),
            "created_readable": _fmt_time(d["created_utc"]) if d.get("created_utc") else None,
            "is_submitter": d.get("is_submitter"),
            "permalink": f"{PUBLIC_BASE_URL}{d.get('permalink')}" if d.get("permalink") else None,
        })
        replies = d.get("replies")
        if isinstance(replies, dict):
            for child in replies["data"]["children"]:
                walk(child, depth + 1)

    for child in comment_listing:
        walk(child)

    return {
        "post": {
            "id": post_info.get("id"),
            "title": post_info.get("title"),
            "author": post_info.get("author"),
            "score": post_info.get("score"),
            "num_comments": post_info.get("num_comments"),
            "selftext": post_info.get("selftext"),
        },
        "comments": comments,
    }


# ---------------------------------------------------------------------------
# Subreddit ("group") info
# ---------------------------------------------------------------------------

def fetch_subreddit_info(subreddit, client_id=None, client_secret=None):
    """Fetch metadata about a subreddit (a Reddit 'group')."""
    path = f"/r/{subreddit}/about.json"
    data = _get(path, client_id=client_id, client_secret=client_secret)["data"]
    return {
        "name": data.get("display_name"),
        "title": data.get("title"),
        "subscribers": data.get("subscribers"),
        "active_users": data.get("accounts_active"),
        "created_utc": data.get("created_utc"),
        "created_readable": _fmt_time(data["created_utc"]) if data.get("created_utc") else None,
        "description": data.get("public_description"),
        "over_18": data.get("over18"),
        "url": f"{PUBLIC_BASE_URL}{data.get('url')}" if data.get("url") else None,
    }


def search_subreddits(query, limit=25, client_id=None, client_secret=None):
    """Search for subreddits ('groups') matching a keyword."""
    path = "/subreddits/search.json"
    params = {"q": query, "limit": min(limit, 100)}
    data = _get(path, params=params, client_id=client_id, client_secret=client_secret)
    results = []
    for child in data["data"]["children"]:
        d = child["data"]
        results.append({
            "name": d.get("display_name"),
            "title": d.get("title"),
            "subscribers": d.get("subscribers"),
            "description": d.get("public_description"),
            "url": f"{PUBLIC_BASE_URL}{d.get('url')}" if d.get("url") else None,
        })
    return results


def search_posts(query, subreddit=None, limit=25, sort="relevance", time_filter="all",
                  client_id=None, client_secret=None):
    """Search for posts by keyword, optionally scoped to a subreddit."""
    if subreddit:
        path = f"/r/{subreddit}/search.json"
        params = {"q": query, "restrict_sr": 1}
    else:
        path = "/search.json"
        params = {"q": query}
    params.update({"limit": min(limit, 100), "sort": sort, "t": time_filter})

    data = _get(path, params=params, client_id=client_id, client_secret=client_secret)
    results = []
    for child in data["data"]["children"]:
        d = child["data"]
        results.append({
            "id": d.get("id"),
            "title": d.get("title"),
            "subreddit": d.get("subreddit"),
            "author": d.get("author"),
            "score": d.get("score"),
            "num_comments": d.get("num_comments"),
            "permalink": f"{PUBLIC_BASE_URL}{d.get('permalink')}" if d.get("permalink") else None,
        })
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

KNOWN_COMMANDS = {"posts", "comments", "subreddit", "group-search", "search"}


def main():
    # Shorthand: `python reddit_fetcher.py <keyword>` is treated as
    # `python reddit_fetcher.py search <keyword>` so you don't have to
    # type the subcommand every time.
    if len(sys.argv) > 1 and sys.argv[1] not in KNOWN_COMMANDS and not sys.argv[1].startswith("-"):
        sys.argv.insert(1, "search")

    parser = argparse.ArgumentParser(description="Fetch posts, comments, and subreddit info from Reddit.")
    parser.add_argument("--format", default="json", choices=["json", "csv"],
                         help="Output file format (default: json)")
    parser.add_argument("--output", default=None,
                         help="Explicit output file path (overrides the auto-generated name)")
    parser.add_argument("--client-id", default=None,
                         help="Reddit OAuth client_id (or set REDDIT_CLIENT_ID env var). "
                              "Free to create at reddit.com/prefs/apps — no password needed.")
    parser.add_argument("--client-secret", default=None,
                         help="Reddit OAuth client_secret (or set REDDIT_CLIENT_SECRET env var).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_posts = sub.add_parser("posts", help="Fetch posts from a subreddit")
    p_posts.add_argument("subreddit")
    p_posts.add_argument("--limit", type=int, default=25)
    p_posts.add_argument("--sort", default="hot", choices=["hot", "new", "top", "rising", "controversial"])
    p_posts.add_argument("--time", dest="time_filter", default="all",
                          choices=["hour", "day", "week", "month", "year", "all"])

    p_comments = sub.add_parser("comments", help="Fetch comments for a post")
    p_comments.add_argument("subreddit")
    p_comments.add_argument("post_id")
    p_comments.add_argument("--sort", default="best", choices=["best", "top", "new", "controversial", "old", "qa"])

    p_sub = sub.add_parser("subreddit", help="Fetch info about a subreddit/group")
    p_sub.add_argument("subreddit")

    p_subsearch = sub.add_parser("group-search", help="Search for subreddits/groups")
    p_subsearch.add_argument("query")
    p_subsearch.add_argument("--limit", type=int, default=25)

    p_search = sub.add_parser("search", help="Search for posts")
    p_search.add_argument("query")
    p_search.add_argument("--subreddit", default=None)
    p_search.add_argument("--limit", type=int, default=25)
    p_search.add_argument("--sort", default="relevance",
                           choices=["relevance", "hot", "top", "new", "comments"])
    p_search.add_argument("--time", dest="time_filter", default="all",
                           choices=["hour", "day", "week", "month", "year", "all"])

    args = parser.parse_args()
    cid, csec = args.client_id, args.client_secret

    try:
        if args.command == "posts":
            results = fetch_posts(args.subreddit, args.limit, args.sort, args.time_filter,
                                   client_id=cid, client_secret=csec)
            print(f"\nFetched {len(results)} posts from r/{args.subreddit} ({args.sort}):\n")
            for p in results:
                print(f"  [{p['score']:>5}] {p['title'][:80]}  ({p['num_comments']} comments)")
            _save(results, f"{args.subreddit}_posts_{args.sort}.{args.format}", args.format, args.output)

        elif args.command == "comments":
            result = fetch_comments(args.subreddit, args.post_id, sort=args.sort,
                                     client_id=cid, client_secret=csec)
            print(f"\nPost: {result['post']['title']}")
            print(f"Fetched {len(result['comments'])} comments\n")
            for c in result["comments"][:20]:
                indent = "  " * c["depth"]
                body = (c["body"] or "")[:80].replace("\n", " ")
                print(f"{indent}- u/{c['author']} [{c['score']}]: {body}")
            _save(result, f"{args.subreddit}_{args.post_id}_comments.{args.format}", args.format, args.output)

        elif args.command == "subreddit":
            info = fetch_subreddit_info(args.subreddit, client_id=cid, client_secret=csec)
            print(f"\nr/{info['name']} — {info['title']}")
            print(f"  Subscribers: {info['subscribers']:,}" if info['subscribers'] else "  Subscribers: N/A")
            print(f"  Created: {info['created_readable']}")
            print(f"  Description: {(info['description'] or '')[:150]}")
            _save(info, f"{args.subreddit}_info.{args.format}", args.format, args.output)

        elif args.command == "group-search":
            results = search_subreddits(args.query, args.limit, client_id=cid, client_secret=csec)
            print(f"\nFound {len(results)} subreddits matching '{args.query}':\n")
            for r in results:
                subs = f"{r['subscribers']:,}" if r['subscribers'] else "N/A"
                print(f"  r/{r['name']} ({subs} subscribers) — {(r['title'] or '')[:60]}")
            _save(results, f"group_search_{args.query.replace(' ', '_')}.{args.format}", args.format, args.output)

        elif args.command == "search":
            results = search_posts(args.query, args.subreddit, args.limit, args.sort, args.time_filter,
                                    client_id=cid, client_secret=csec)
            scope = f"r/{args.subreddit}" if args.subreddit else "all of Reddit"
            print(f"\nFound {len(results)} posts matching '{args.query}' in {scope}:\n")
            for r in results:
                print(f"  [{r['score']:>5}] r/{r['subreddit']}: {r['title'][:70]}")
            _save(results, f"search_{args.query.replace(' ', '_')}.{args.format}", args.format, args.output)

    except RuntimeError as e:
        print(f"\nError: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

# ---------------------------------------------------------------------------
# How to set up free OAuth credentials (recommended, especially for search)
# ---------------------------------------------------------------------------
# 1. Log into Reddit, go to https://www.reddit.com/prefs/apps
# 2. Click "create app" / "create another app"
# 3. Name it anything, choose type "script", set redirect uri to
#    http://localhost:8080 (unused, but required by the form)
# 4. You'll get a client_id (under the app name) and a client_secret.
#    No Reddit password or session/cookie is ever stored or sent by this
#    script — just those two strings.
# 5. Either export them as env vars:
#      export REDDIT_CLIENT_ID=xxxx
#      export REDDIT_CLIENT_SECRET=yyyy
#    or pass them per-run:
#      python reddit_fetcher.py search python --client-id xxxx --client-secret yyyy
#
# The script automatically uses OAuth when these are set, and falls back to
# the public (unauthenticated) endpoints otherwise.
