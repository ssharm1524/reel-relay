"""X (Twitter) posts and accounts via the public fxtwitter API - no login, no API key."""
import re
from urllib.parse import urlparse

import httpx

FX_API = "https://api.fxtwitter.com"
_HOSTS = {
    "x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com",
    "fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com",
}
_NOT_ACCOUNTS = {
    "home", "i", "search", "explore", "notifications", "messages", "settings",
    "intent", "share", "hashtag", "compose", "login", "signup", "tos", "privacy",
}
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_STATUS_RE = re.compile(r"^/([A-Za-z0-9_]{1,15}|i/web)/status(?:es)?/(\d+)")


def parse_url(url: str) -> tuple[str, str] | None:
    """('post', status_id) or ('account', handle) for an X link; None for anything else."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in _HOSTS:
        return None
    m = _STATUS_RE.match(parsed.path)
    if m:
        return "post", m.group(2)
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) == 1 and _HANDLE_RE.match(parts[0]) and parts[0].lower() not in _NOT_ACCOUNTS:
        return "account", parts[0]
    return None


def _get(path: str) -> dict:
    resp = httpx.get(
        f"{FX_API}{path}",
        headers={"User-Agent": "reel-relay (personal link saver)"},
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=True,
    )
    if resp.status_code == 404:
        raise RuntimeError("X says this does not exist, or it is private")
    if resp.status_code != 200:
        raise RuntimeError(f"fxtwitter answered {resp.status_code}: {resp.text[:200]}")
    return resp.json()


def _author(a: dict) -> dict:
    handle = a.get("screen_name") or ""
    return {"name": a.get("name") or handle, "handle": handle, "url": f"https://x.com/{handle}"}


def post_content(tweet: dict) -> dict:
    media = tweet.get("media") or {}
    content = {
        "platform": "x",
        "type": "post",
        "author": _author(tweet.get("author") or {}),
        "text": tweet.get("text") or "",
        "created_at": tweet.get("created_at"),
        "stats": {k: tweet.get(k) for k in ("likes", "retweets", "replies", "views", "bookmarks")},
        "images": [p["url"] for p in media.get("photos") or [] if p.get("url")],
        "videos": [v["url"] for v in media.get("videos") or [] if v.get("url")],
    }
    quote = tweet.get("quote")
    if quote:
        content["quote"] = {"author": _author(quote.get("author") or {}), "text": quote.get("text") or ""}
    return content


def fetch_post(status_id: str) -> dict:
    tweet = _get(f"/status/{status_id}").get("tweet")
    if not tweet:
        raise RuntimeError("fxtwitter returned no post")
    return post_content(tweet)


def account_content(user: dict) -> dict:
    website = user.get("website") or {}
    avatar = user.get("avatar_url") or ""
    return {
        "platform": "x",
        "type": "account",
        "name": user.get("name") or user.get("screen_name"),
        "handle": user.get("screen_name"),
        "url": user.get("url") or f"https://x.com/{user.get('screen_name')}",
        "bio": user.get("description") or "",
        "location": user.get("location") or "",
        "website": website.get("url") if isinstance(website, dict) else website,
        "joined": user.get("joined"),
        "followers": user.get("followers"),
        "following": user.get("following"),
        "posts": user.get("tweets"),
        "media_count": user.get("media_count"),
        "verified": bool((user.get("verification") or {}).get("verified")),
        "images": [avatar.replace("_normal.", "_400x400.")] if avatar else [],
    }


def fetch_account(handle: str) -> dict:
    user = _get(f"/{handle}").get("user")
    if not user:
        raise RuntimeError("fxtwitter returned no account")
    return account_content(user)
