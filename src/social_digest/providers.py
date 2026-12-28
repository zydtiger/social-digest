"""Paid provider requests, pagination and normalization. No implicit retries."""

import datetime as dt
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

import requests

from .config import Config
from .store import Ledger, fingerprint

TWITTER = "https://api.tikhub.io/api/v1/twitter/web"
TIKHUB = "https://api.tikhub.io/api/v1/xiaohongshu/app_v2"

TWITTER_ENDPOINT_MICRO = {
    "/fetch_search_timeline": 5000,
    "/fetch_tweet_detail": 1000,
    "/fetch_post_comments": 1000,
}
XHS_ENDPOINT_MICRO = 10000


class ProviderError(RuntimeError):
    pass


class UnbilledProviderError(ProviderError):
    pass


def is_unbilled_tikhub_error(provider: str, body: dict) -> bool:
    if provider not in {"twitter", "xhs"} or not isinstance(body, dict):
        return False
    if body.get("http_status") != 400:
        return False
    detail = body.get("detail")
    if not isinstance(detail, dict):
        return False
    message = str(detail.get("message", "")).lower()
    return "won't be charged" in message or "not be charged" in message


def successful(provider: str, body: dict) -> None:
    upstream = body.get("data")
    if body.get("code") != 200 or not isinstance(upstream, dict):
        raise ProviderError("TikHub returned an API error; inspect private raw artifact")
    if provider == "twitter":
        if upstream.get("status") == "error" or upstream.get("error"):
            raise ProviderError("TikHub Twitter upstream failure; inspect private raw artifact")
        return
    if upstream.get("success") is False or upstream.get("code", 0) not in (0, 200):
        raise ProviderError("TikHub upstream failure; inspect private raw artifact")
    if "data" not in upstream:
        raise ProviderError("TikHub response is missing upstream data")


def group_query(query: str) -> str:
    """Wrap bare top-level OR queries in parentheses without double-wrapping grouped queries."""
    stripped = query.strip()
    depth = 0
    tokens = []
    current = []
    for ch in stripped:
        if ch == "(":
            depth += 1
            current.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch.isspace() and depth == 0:
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    return f"({stripped})" if "OR" in tokens else stripped


class Providers:
    def __init__(self, config: Config, ledger: Ledger, env: dict[str, str]):
        self.config, self.ledger, self.env = config, ledger, env
        self.session = requests.Session()

    def get(self, provider: str, endpoint: str, params: dict) -> tuple[dict, str]:
        key = fingerprint([provider, endpoint, params])
        body = self.ledger.cached(key)
        if body is None:
            secret = self.env.get("TIKHUB_API_KEY")
            if not secret:
                raise ProviderError("missing TIKHUB_API_KEY")
            micro = (
                TWITTER_ENDPOINT_MICRO.get(endpoint, 5000)
                if provider == "twitter"
                else XHS_ENDPOINT_MICRO
            )
            self.ledger.reserve(key, provider, micro)
            headers = {"Authorization": f"Bearer {secret}"}
            base = TWITTER if provider == "twitter" else TIKHUB
            try:
                response = self.session.get(
                    base + endpoint,
                    params=params,
                    headers=headers,
                    timeout=45,
                    allow_redirects=False,
                )
            except requests.RequestException:
                raise ProviderError(
                    "provider transport failed; request billing is uncertain"
                ) from None
            try:
                body = response.json()
            except ValueError:
                body = {"http_status": response.status_code, "invalid_json": True}
            if not isinstance(body, dict):
                body = {"http_status": response.status_code, "invalid_json": True}
            if response.status_code != 200:
                body["http_status"] = response.status_code
            self.ledger.complete(key, body)
            if response.status_code != 200:
                if is_unbilled_tikhub_error(provider, body):
                    raise UnbilledProviderError(
                        f"provider HTTP {response.status_code} (unbilled); response cached"
                    )
                raise ProviderError(f"provider HTTP {response.status_code}; response cached")
        if is_unbilled_tikhub_error(provider, body):
            raise UnbilledProviderError("cached unbilled provider response is unusable")
        if not isinstance(body, dict) or body.get("invalid_json") or body.get("http_status"):
            raise ProviderError("cached provider response is unusable")
        successful(provider, body)
        return body, str((self.ledger.directory / "raw" / f"{key}.json").resolve())


def timestamp(value) -> str | None:
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            number = float(value)
            if number > 1e12:
                number /= 1000
            result = dt.datetime.fromtimestamp(number, dt.UTC)
        else:
            try:
                result = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except ValueError:
                result = parsedate_to_datetime(str(value))
        return result.astimezone(dt.UTC).isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


def twitter_item(tweet: dict, raw: str) -> dict | None:
    identifier = str(tweet.get("tweet_id") or tweet.get("id") or "")
    if not identifier:
        return None
    author = str(tweet.get("screen_name") or "")
    if not author and isinstance(tweet.get("author"), dict):
        author = str(tweet["author"].get("screen_name") or tweet["author"].get("userName") or "")
    return {
        "id": f"twitter:{identifier}",
        "provider": "twitter",
        "source_id": identifier,
        "url": f"https://x.com/i/status/{identifier}",
        "author": author,
        "published_at": timestamp(tweet.get("created_at") or tweet.get("createdAt")),
        "text": str(tweet.get("text", "")),
        "kind": "tweet",
        "raw": [raw],
        "metrics": {
            "likeCount": tweet.get("favorites", tweet.get("likes", tweet.get("likeCount", 0))),
            "retweetCount": tweet.get("retweets", tweet.get("retweetCount", 0)),
            "replyCount": tweet.get("replies", tweet.get("replyCount", 0)),
        },
    }


def xhs_item(note: dict, raw: str) -> dict | None:
    identifier = str(note.get("id", ""))
    if not identifier:
        return None
    url = f"https://www.xiaohongshu.com/explore/{identifier}"
    if note.get("xsec_token"):
        url += "?" + urlencode({"xsec_token": note["xsec_token"]})
    return {
        "id": f"xhs:{identifier}",
        "provider": "xhs",
        "source_id": identifier,
        "url": url,
        "author": note.get("user", {}).get("nickname", ""),
        "published_at": timestamp(note.get("timestamp", note.get("time"))),
        "text": "\n".join(str(note.get(k, "")) for k in ("title", "desc")).strip(),
        "kind": str(note.get("type", "normal")),
        "raw": [raw],
        "metrics": {
            k: note.get(k, 0) for k in ("liked_count", "comments_count", "collected_count")
        },
    }


def collect(
    api: Providers, since: str, until: str, coverage: list[str] | None = None
) -> list[dict]:
    items = {}

    def add(item):
        if item and item["published_at"] and since <= item["published_at"][:10] < until:
            existing = items.get(item["id"])
            if existing:
                existing["raw"] = list(dict.fromkeys(existing["raw"] + item["raw"]))
            else:
                items[item["id"]] = item

    cfg = api.config
    twitter_unbilled_exc: UnbilledProviderError | None = None
    if cfg.twitter.enabled:
        twitter_before = sum(1 for item in items.values() if item["provider"] == "twitter")
        try:
            queries = cfg.twitter.queries + [f"from:{name}" for name in cfg.twitter.watchlist]
            for query in dict.fromkeys(queries):
                cursor = ""
                seen = set()
                keyword = f"{group_query(query)} since:{since} until:{until}"
                for _ in range(cfg.twitter.max_pages):
                    params = {"keyword": keyword, "search_type": cfg.twitter.sort}
                    if cursor:
                        params["cursor"] = cursor
                    body, raw = api.get("twitter", "/fetch_search_timeline", params)
                    upstream = body["data"]
                    timeline = upstream.get("timeline")
                    if not isinstance(timeline, list):
                        raise ProviderError("TikHub Twitter search response has no timeline list")
                    for tweet in timeline:
                        if isinstance(tweet, dict):
                            add(twitter_item(tweet, raw))
                    next_cursor = str(upstream.get("next_cursor") or "")
                    if (
                        not timeline
                        or not next_cursor
                        or next_cursor == cursor
                        or next_cursor in seen
                    ):
                        break
                    seen.add(next_cursor)
                    cursor = next_cursor
        except UnbilledProviderError as exc:
            if not cfg.xhs.enabled:
                raise
            twitter_unbilled_exc = exc
            twitter_after = sum(1 for item in items.values() if item["provider"] == "twitter")
            if twitter_after > twitter_before:
                message = (
                    f"Twitter collection stopped early ({exc}); partial Twitter coverage retained."
                )
            else:
                message = f"Twitter collection failed ({exc}); digest covers Xiaohongshu only."
            if coverage is not None and message not in coverage:
                coverage.append(message)
    if cfg.xhs.enabled:
        xhs_before = sum(1 for item in items.values() if item["provider"] == "xhs")
        try:
            for query in dict.fromkeys(cfg.xhs.queries):
                params = {
                    "keyword": query,
                    "page": 1,
                    "sort_type": cfg.xhs.sort,
                    "note_type": "不限",
                    "time_filter": "不限",
                }
                seen = set()
                for _ in range(cfg.xhs.max_pages):
                    body, raw = api.get("xhs", "/search_notes", params)
                    upstream = body["data"]
                    values = upstream["data"].get("items")
                    if not isinstance(values, list):
                        raise ProviderError("TikHub search response has no items list")
                    for value in values:
                        if value.get("model_type") == "note":
                            add(xhs_item(value["note"], raw))
                    page = upstream.get("next_page")
                    if not values or not page or page in seen or page <= params["page"]:
                        break
                    seen.add(page)
                    if not upstream.get("search_id") or not upstream.get("search_session_id"):
                        raise ProviderError(
                            "TikHub pagination is missing search session identifiers"
                        )
                    params = {
                        **params,
                        "page": page,
                        "search_id": upstream["search_id"],
                        "search_session_id": upstream["search_session_id"],
                    }
        except UnbilledProviderError as exc:
            if not cfg.twitter.enabled or (
                twitter_unbilled_exc is not None
                and not any(item["provider"] == "twitter" for item in items.values())
            ):
                raise
            xhs_after = sum(1 for item in items.values() if item["provider"] == "xhs")
            if xhs_after > xhs_before:
                message = (
                    f"Xiaohongshu collection stopped early ({exc}); partial XHS coverage retained."
                )
            else:
                message = f"Xiaohongshu collection failed ({exc}); digest covers Twitter only."
            if coverage is not None and message not in coverage:
                coverage.append(message)
    return list(items.values())


def enrich(api: Providers, item: dict, comments: bool) -> dict:
    result = dict(item)
    if item["provider"] == "twitter":
        body, raw = api.get("twitter", "/fetch_tweet_detail", {"tweet_id": item["source_id"]})
        detail = body["data"]
        returned_id = str(detail.get("id") or detail.get("tweet_id") or "")
        if returned_id != item["source_id"]:
            raise ProviderError("TikHub Twitter detail did not return the requested tweet")
        full_text = str(detail.get("text") or detail.get("display_text") or "").strip()
        if not full_text:
            raise ProviderError("TikHub Twitter detail response has no tweet text")
        result["text"] = full_text
        result["raw"] = [*item["raw"], raw]
        if comments:
            body, raw = api.get("twitter", "/fetch_post_comments", {"tweet_id": item["source_id"]})
            thread = body["data"].get("thread")
            if not isinstance(thread, list):
                raise ProviderError("TikHub Twitter comments response has no thread list")
            result["comments"] = [
                {
                    "id": str(x.get("id") or x.get("tweet_id") or ""),
                    "text": str(x.get("text") or x.get("display_text") or ""),
                }
                for x in thread[:20]
                if isinstance(x, dict)
            ]
            result["raw"].append(raw)
    else:
        endpoint = "/get_video_note_detail" if item["kind"] == "video" else "/get_image_note_detail"
        body, raw = api.get("xhs", endpoint, {"note_id": item["source_id"]})
        values = body["data"]["data"]
        if not isinstance(values, list) or not values:
            raise ProviderError("TikHub detail response has no note list")
        # Image detail wraps notes in note_list; video detail returns the notes directly.
        notes = values if item["kind"] == "video" else values[0].get("note_list", [])
        matches = [note for note in notes if str(note.get("id")) == item["source_id"]]
        if not matches:
            raise ProviderError("TikHub detail did not return the requested note")
        note = matches[0]
        result["text"] = "\n".join(str(note.get(k, "")) for k in ("title", "desc")).strip()
        if not result["text"]:
            raise ProviderError("TikHub detail response has no note text")
        result["raw"] = [*item["raw"], raw]
        if comments:
            body, raw = api.get("xhs", "/get_note_comments", {"note_id": item["source_id"]})
            values = body["data"]["data"].get("comments")
            if not isinstance(values, list):
                raise ProviderError("TikHub comments response has no comments list")
            result["comments"] = [
                {"id": str(x.get("id", "")), "text": str(x.get("content", ""))} for x in values[:20]
            ]
            result["raw"].append(raw)
    return result
