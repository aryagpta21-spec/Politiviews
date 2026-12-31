"""Social media posts as "Said" sources: Truth Social and Bluesky.

Both are read from public feeds that need no account or key:
  * Truth Social: the site's public statuses feed (Mastodon-style API). Truth Social sometimes refuses requests from
    cloud servers; then the collector reads the public archive at trumpstruth.org, which mirrors each post and links
    to the original.
  * Bluesky: the public AppView API (public.api.bsky.app). An account is used only if Bluesky marks it verified,
    or its handle is an official domain (for example ending in .senate.gov or .house.gov), so a look-alike account
    can never be quoted.

Only the person's own original posts count: reposts, replies and quote-posts of someone else are skipped. A post
becomes one paragraph of the person's words; quote_miner then picks quotes from it like any transcript, so every
quote is an exact excerpt of the post, and the item links to the post itself.

Posts are saved in data/said_cache/social/ so each run only asks for new ones.
"""
import datetime as dt
import html
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

UA = {"User-Agent": "Mozilla/5.0 (PolitiViews, a student civic project; politiviews.org)", "Accept": "application/json"}
OFFICIAL = re.compile(r"\.(senate|house)\.gov$|\.gov$")


def _get(url, as_json=True, timeout=40):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        t = r.read().decode("utf-8", "replace")
    return json.loads(t) if as_json else t


def clean_html(s):
    s = re.sub(r"<br\s*/?>", "\n", s or "", flags=re.I)
    s = re.sub(r"</p>\s*<p>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s).replace("\u00a0", " ")
    s = re.sub(r"https?://\S+", "", s)                 # links aren't words they said
    return re.sub(r"[ \t]+", " ", s).strip()


def _cache(path):
    p = Path(path)
    return (p, json.loads(p.read_text())) if p.exists() else (p, {})


def _paras(text):
    return [x.strip() for x in re.split(r"\n+", text) if len(x.strip().split()) >= 6]


# ---------------------------------------------------------------- Truth Social
def truth_posts(account_id, handle, since, cache_dir, log=print, pages=40):
    """[{url, date, text}] of the account's own posts since a date (YYYY-MM-DD)."""
    path, seen = _cache(Path(cache_dir) / f"truth_{account_id}.json")
    newest = max(seen) if seen else None
    max_id, got = None, 0
    try:
        for _ in range(pages):
            q = {"exclude_replies": "true", "exclude_reblogs": "true", "limit": 40}
            if max_id:
                q["max_id"] = max_id
            items = _get(f"https://truthsocial.com/api/v1/accounts/{account_id}/statuses?" + urllib.parse.urlencode(q))
            if not items:
                break
            stop = False
            for it in items:
                max_id = it["id"]
                if newest and int(it["id"]) <= int(newest):
                    stop = True; break
                if it.get("reblog") or it.get("in_reply_to_id") or it.get("quote"):
                    continue
                text = clean_html(it.get("content"))
                if text:
                    seen[it["id"]] = {"url": it.get("url") or f"https://truthsocial.com/@{handle}/posts/{it['id']}",
                                      "date": it["created_at"][:10], "text": text}
                    got += 1
                if it["created_at"][:10] < since:
                    stop = True
            if stop:
                break
    except Exception as e:
        log(f"    Truth Social feed refused ({e!r}); reading the trumpstruth.org archive instead")
        got += _truth_archive(handle, seen)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(seen))
    log(f"    Truth Social @{handle}: {got} new posts, {len(seen)} saved")
    return [v for v in seen.values() if v["date"] >= since]


def _truth_archive(handle, seen):
    """Fallback: the trumpstruth.org RSS feed. Each item links to the original Truth Social post."""
    try:
        xml = _get("https://trumpstruth.org/feed", as_json=False)
    except Exception:
        return 0
    n = 0
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
        link = re.search(r"<truth:originalUrl>([^<]+)</truth:originalUrl>", item) or re.search(r"<link>([^<]+)</link>", item)
        date = re.search(r"<pubDate>([^<]+)</pubDate>", item)
        body = re.search(r"<description>(.*?)</description>", item, re.S)
        if not (link and date and body):
            continue
        url = link.group(1).strip()
        m = re.search(r"/posts/(\d+)", url)
        if not m or "truthsocial.com" not in url or m.group(1) in seen:
            continue
        text = clean_html(re.sub(r"^<!\[CDATA\[|\]\]>$", "", body.group(1).strip()))
        if not text or text.startswith("RT "):
            continue
        try:
            d = dt.datetime.strptime(date.group(1).strip()[:25], "%a, %d %b %Y %H:%M:%S").date().isoformat()
        except ValueError:
            continue
        seen[m.group(1)] = {"url": url, "date": d, "text": text}
        n += 1
    return n


# ---------------------------------------------------------------- Bluesky
BSKY = "https://public.api.bsky.app/xrpc"


def bsky_trusted(profile):
    """Only quote an account Bluesky marks verified, or one whose handle is an official .gov domain."""
    v = (profile.get("verification") or {}).get("verifiedStatus")
    return v == "valid" or bool(OFFICIAL.search(profile.get("handle", "")))


def bsky_posts(handle, since, cache_dir, log=print, pages=30):
    path, seen = _cache(Path(cache_dir) / f"bsky_{handle}.json")
    try:
        prof = _get(f"{BSKY}/app.bsky.actor.getProfile?actor={urllib.parse.quote(handle)}")
    except Exception as e:
        log(f"    Bluesky {handle}: profile not found ({e!r})"); return []
    if not bsky_trusted(prof):
        log(f"    Bluesky {handle}: not verified and not an official domain, skipped"); return []
    cursor, got = None, 0
    try:
        for _ in range(pages):
            q = {"actor": prof["did"], "limit": 100, "filter": "posts_no_replies"}
            if cursor:
                q["cursor"] = cursor
            page = _get(f"{BSKY}/app.bsky.feed.getAuthorFeed?" + urllib.parse.urlencode(q))
            stop = False
            for f in page.get("feed", []):
                post = f.get("post", {})
                if f.get("reason") or post.get("author", {}).get("did") != prof["did"]:
                    continue                                   # a repost, or someone else's post
                rec = post.get("record", {})
                if rec.get("reply") or (rec.get("embed") or {}).get("$type", "").startswith("app.bsky.embed.record"):
                    continue
                rkey = post["uri"].rsplit("/", 1)[-1]
                d = (rec.get("createdAt") or "")[:10]
                if rkey in seen:
                    stop = True; break
                if d < since:
                    stop = True; break
                text = re.sub(r"https?://\S+", "", rec.get("text", "")).strip()
                if text:
                    seen[rkey] = {"url": f"https://bsky.app/profile/{prof['handle']}/post/{rkey}", "date": d, "text": text}
                    got += 1
            cursor = page.get("cursor")
            if stop or not cursor:
                break
    except Exception as e:
        log(f"    Bluesky {handle}: stopped early ({e!r})")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(seen))
    log(f"    Bluesky @{prof['handle']}: {got} new posts, {len(seen)} saved")
    return [v for v in seen.values() if v["date"] >= since]


# ---------------------------------------------------------------- into documents for quote_miner
def to_docs(posts, platform, account, role_for, last_name):
    """posts -> the document shape quote_miner uses. role_for(date) gives 'As President, Trump' or None."""
    out = []
    for p in posts:
        try:
            d = dt.date.fromisoformat(p["date"])
        except ValueError:
            continue
        role = role_for(d)
        paras = _paras(p["text"])
        if not role or not paras:
            continue
        ds = d.strftime("%B %-d, %Y")
        out.append({"url": p["url"], "title": f"Post on {platform}", "date": d, "ds": ds,
                    "where": f"Post on {platform} ({account})", "src": f"{platform} ({account})",
                    "ctx": f"{role} wrote this in a post on {platform} on {ds}.", "paras": paras})
    return out
