"""Reader A: build a Thread from X's public syndication endpoint.

No auth, no browser, no key. Each tweet's JSON carries `in_reply_to_status_id_str`,
so a thread is walked *backwards* from its last tweet. Verified 2026-08-19 against
an 8-tweet thread with 9 photos and expanded t.co links.
"""
import html
import json
import re
import time
import urllib.error
import urllib.request

from .media import best_variant
from .model import Media, Thread, Tweet

ENDPOINT = "https://cdn.syndication.twimg.com/tweet-result?id={id}&token=a"
NOTE_ENDPOINT = "https://api.fxtwitter.com/i/status/{id}"
UA = {"User-Agent": "Mozilla/5.0 (compatible; xthread2social/0.1)"}
STATUS_RE = re.compile(r"(?:twitter\.com|x\.com)/[^/]+/status(?:es)?/(\d+)")
MAX_HOPS = 100


class ReadError(Exception):
    """The thread could not be read or failed a completeness gate."""


class IncompleteError(ReadError):
    """The tail may have a continuation below it - the only gate a human can overrule.

    Separate from ReadError so callers can offer "post anyway" for this one case: replies to
    the last tweet are usually other people's, and a single-tweet post with strangers'
    replies is the common false positive.
    """


def parse_ids(urls):
    """Tweet ids from any mix of URLs or bare ids, deduped and numerically sorted.
    Order-insensitive by design: snowflake ids are time-ordered, so the caller can
    paste the two ends of a thread in either order."""
    ids = []
    for u in urls:
        u = u.strip()
        m = STATUS_RE.search(u)
        if m:
            ids.append(m.group(1))
        elif u.isdigit():
            ids.append(u)
        else:
            raise ReadError(f"not a tweet URL or id: {u!r}")
    return sorted(set(ids), key=int)


def fetch(tweet_id, timeout=20, retries=2):
    url = ENDPOINT.format(id=tweet_id)
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                raise ReadError(f"tweet {tweet_id} is unavailable (HTTP {e.code}) - "
                                f"deleted, or a protected account the endpoint won't serve")
            last = e
        except Exception as e:
            last = e
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    raise ReadError(f"could not fetch tweet {tweet_id}: {last}")


def fetch_note(tweet_id, timeout=20, retries=2):
    """Full payload for a long post (>280 chars) via FxTwitter's keyless JSON API.

    X's syndication endpoint truncates `text` at ~280 chars and leaves only an `{id}` stub in
    `note_tweet` with no body. FxTwitter resolves `note_tweet_results` inline into `tweet`.
    """
    url = NOTE_ENDPOINT.format(id=tweet_id)
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            tweet = data.get("tweet")
            if tweet:
                return tweet
            last = ValueError("response contained no tweet object")
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                raise ReadError(f"note_tweet {tweet_id} is unavailable (HTTP {e.code})")
            last = e
        except Exception as e:
            last = e
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    raise ReadError(f"tweet {tweet_id} is a long post truncated by X's syndication endpoint, "
                    f"and fetching its full text failed: {last}")


def _fx_text_of(fx, media_details=()):
    """Extract unescaped text and expanded URL list from an FxTwitter `tweet` dict."""
    raw = fx.get("raw_text") or {}
    if raw.get("text"):
        text = raw["text"]
        links = []
        for f in raw.get("facets") or []:
            if f.get("type") == "media" and f.get("original"):
                text = text.replace(f["original"], "")
            elif f.get("type") == "url" and f.get("original") and f.get("replacement"):
                text = text.replace(f["original"], f["replacement"])
                links.append(f["replacement"])
        for m in media_details:
            if m.get("url"):
                text = text.replace(m["url"], "")
        return html.unescape(text).strip(), links
    text = fx.get("text") or ""
    if not text:
        raise ReadError(f"note_tweet {fx.get('id', '?')} carried no full text")
    for m in media_details:
        if m.get("url"):
            text = text.replace(m["url"], "")
    return text.strip(), []


def _text_of(d, note_fetcher=fetch_note):
    """Visible text: `note_tweet` for long posts, otherwise `text`.

    X appends a t.co link to the text for each attached photo; those are removed by
    matching `mediaDetails[].url` exactly, rather than by slicing `display_text_range`
    (whose indices are UTF-16 units over partly-unescaped text - two off-by-N traps).
    Remaining t.co links are expanded, then HTML entities are unescaped.

    On `cdn.syndication.twimg.com`, a long post (>280 chars) carries `note_tweet: {"id": ...}`
    with no `text` field and a mid-sentence truncated `d["text"]`; those are resolved through
    `note_fetcher` rather than silently truncated.
    """
    note_obj = d.get("note_tweet")
    note = (note_obj or {}).get("text") if isinstance(note_obj, dict) else None
    if note:
        text = note
        ents = ((note_obj or {}).get("entity_set") or d.get("entities") or {})
    elif note_obj:
        if not d.get("id_str"):
            raise ReadError("truncated note_tweet has no id_str to resolve")
        return _fx_text_of(note_fetcher(d["id_str"]), d.get("mediaDetails") or ())
    else:
        text = d.get("text", "")
        ents = d.get("entities") or {}
    for m in d.get("mediaDetails") or []:
        if m.get("url"):
            text = text.replace(m["url"], "")
    for u in ents.get("urls") or []:
        if u.get("url") and u.get("expanded_url"):
            text = text.replace(u["url"], u["expanded_url"])
    text = html.unescape(text).strip()
    return text, [u["expanded_url"] for u in (ents.get("urls") or [])
                  if u.get("expanded_url")]


def _media_of(d):
    """mediaDetails -> Media, one per attachment.

    For video and animated GIF, `media_url_https` is the poster frame and the playable MP4 is
    in `video_info.variants`, so that is what the url points at.
    """
    out = []
    for m in d.get("mediaDetails") or []:
        kind = m.get("type", "photo")
        url = m.get("media_url_https") or ""
        alt = m.get("ext_alt_text") or ""
        if kind in ("video", "animated_gif"):
            info = m.get("video_info") or {}
            best = best_variant(info)
            if not best:
                out.append(Media(url="", kind=kind, alt=alt, mime="video/mp4"))
                continue
            w, h = (info.get("aspect_ratio") or [0, 0])[:2]
            out.append(Media(url=best["url"], kind=kind, alt=alt, mime="video/mp4",
                             duration_ms=int(info.get("duration_millis") or 0),
                             width=int(w), height=int(h)))
            continue
        if not url:
            continue
        mime = "image/png" if url.endswith(".png") else "image/jpeg"
        out.append(Media(url=url, kind=kind, alt=alt, mime=mime))
    return out


def _quoted_of(d, note_fetcher=fetch_note):
    q = d.get("quoted_tweet")
    if not q:
        return ""
    qtext, _ = _text_of(q, note_fetcher=note_fetcher)
    return f"@{(q.get('user') or {}).get('screen_name', '?')}: {qtext}"


def _names_of(d):
    """X handle -> display name for the author, everyone mentioned, and a quoted author.

    The display name is what lets a mention be matched to a Bluesky account by name.
    """
    out = {}
    note = d.get("note_tweet") if isinstance(d.get("note_tweet"), dict) else {}
    for ents in ((note or {}).get("entity_set") or {}, d.get("entities") or {}):
        for m in ents.get("user_mentions") or []:
            if m.get("screen_name"):
                out.setdefault(m["screen_name"], m.get("name") or "")
    for u in (d.get("user") or {}, (d.get("quoted_tweet") or {}).get("user") or {}):
        if u.get("screen_name"):
            out[u["screen_name"]] = u.get("name") or out.get(u["screen_name"], "")
    return out


def to_tweet(d, note_fetcher=fetch_note):
    text, links = _text_of(d, note_fetcher=note_fetcher)
    return Tweet(
        id=d["id_str"],
        text=text,
        author=(d.get("user") or {}).get("screen_name", ""),
        media=_media_of(d),
        links=links,
        quoted=_quoted_of(d, note_fetcher=note_fetcher),
        reply_to=d.get("in_reply_to_status_id_str") or "",
        reply_count=int(d.get("conversation_count") or 0),
        names=_names_of(d),
    )


def walk(tail, declared_root="", fetcher=fetch, pause=0.4, note_fetcher=fetch_note):
    """Walk backwards from `tail`, stopping at the declared root, the conversation
    root, or the first tweet by a different author. Returns oldest-first."""
    chain, seen, author, cur = [], set(), None, tail
    for _ in range(MAX_HOPS):
        t = to_tweet(fetcher(cur), note_fetcher=note_fetcher)
        if author is None:
            author = t.author
        elif t.author != author:
            break
        chain.append(t)
        seen.add(t.id)
        if cur == declared_root or not t.reply_to or t.reply_to in seen:
            break
        cur = t.reply_to
        if pause:
            time.sleep(pause)
    else:
        raise ReadError(f"thread longer than {MAX_HOPS} tweets - refusing to continue")
    chain.reverse()
    return chain


def check(chain, declared_root="", allow_incomplete=False, must_include=()):
    """The completeness gates, all run before anything is posted. Returns warnings."""
    if not chain:
        raise ReadError("no tweets read")
    if declared_root and chain[0].id != declared_root:
        raise ReadError(
            f"incomplete: walked back to {chain[0].id} but you declared {declared_root} as the "
            f"first tweet. Pass only the last tweet to walk as far as the chain goes.")
    seen = {t.id for t in chain}
    missing = [tid for tid in must_include if tid not in seen]
    if missing:
        raise ReadError(
            f"incomplete: walked back to {chain[0].id} without passing through {missing[0]} - "
            f"a reply outside the thread may have been picked up.")
    for a, b in zip(chain, chain[1:]):
        if b.reply_to != a.id:
            raise ReadError(f"gap in the chain: {b.id} replies to {b.reply_to}, not {a.id}")

    warnings = []
    # Nothing proves the tail is the end, but replies to it mean there may be more below.
    if not declared_root and chain[-1].reply_count:
        msg = (f"the last tweet ({chain[-1].id}) has {chain[-1].reply_count} repl(y/ies) - if any "
               f"is the author's own continuation, the thread is longer than what was read. "
               f"Replies from other people are harmless.")
        if not allow_incomplete:
            raise IncompleteError(msg)
        warnings.append(msg)
    novariant = [t.id for t in chain for m in t.media if m.is_video and not m.url]
    if novariant:
        warnings.append(f"no MP4 variant for the video on {len(novariant)} tweet(s) "
                        f"({', '.join(novariant)}) - those post as text only")
    noalt = sum(1 for t in chain for m in t.media if m.kind == "photo" and not m.alt)
    if noalt:
        warnings.append(f"{noalt} image(s) have no alt text - the syndication endpoint does not "
                        f"expose it; add alt with --alt or accept it")
    return warnings


def read_thread(urls, allow_incomplete=False, fetcher=fetch, pause=0.4,
                note_fetcher=fetch_note, must_include=()):
    ids = parse_ids(urls)
    if not ids:
        raise ReadError("no tweet URL given")
    tail, declared_root = ids[-1], (ids[0] if len(ids) > 1 else "")
    chain = walk(tail, declared_root, fetcher=fetcher, pause=pause, note_fetcher=note_fetcher)
    warnings = check(chain, declared_root, allow_incomplete, must_include=must_include)
    return Thread(author=chain[0].author, tweets=chain,
                  source_url=chain[0].url, warnings=warnings)
