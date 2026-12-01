"""Writers. Each target prepares everything that can fail *before* publishing anything.

Bluesky blobs and Mastodon media ids are invisible until a record references them, so
uploading all media up front turns a download/resize/upload failure into a no-op instead
of a half-published thread.
"""
import time

from .mentions import swap
from .media import fetch_photo, fetch_video, photos_of, shrink, video_of
from .textutil import (LIMIT, MASTODON_LIMIT, build_richtext_with_mentions,
                       chunk_for_bluesky, chunk_text, glen, mastodon_eff)


class PostError(Exception):
    """A target failed. Anything already published stays in the ledger."""


def render(thread, limit_kind="bluesky", attribution="", credit="", note="", videos=True,
           mentions=None):
    """Thread -> list of {text, tweet} units, one per post, in order.

    A tweet longer than the target's cap becomes several consecutive posts; images ride
    on the first post of their tweet, matching where they appeared on X.

    `credit` goes at the bottom of the very first post, so a reader sees whose thread this
    is without scrolling to the end; `attribution` (which carries the source link) closes
    the thread. Both are empty for your own threads.

    `note` is your own words, prepended to the first post above the author's text - a line of
    context for your followers. It is split like any other text, so a long note pushes the
    original down into a further post rather than being truncated.

    `credit` may be several wordings, longest first: the first tweet is re-split against a
    limit lowered by the credit's length, and the longest wording that does not force the
    opening tweet to split into an extra post wins. If none of them fits, the shortest is
    used anyway and the opening tweet splits - the credit always appears on the first post,
    because a reader who meets the thread there is the one who needs to know whose it is.

    `mentions` (lowercase X handle -> mentions.Match or None) rewrites resolved @handles to
    their Bluesky handles before splitting, so the split counts the text that is posted, and
    each Bluesky unit carries `dids` (handle -> DID) for the handles its text mentions.
    Other targets ignore it.
    """
    to_bsky = {x: m.handle for x, m in (mentions or {}).items()
               if m} if limit_kind == "bluesky" else {}
    dids = {m.handle: m.did for m in (mentions or {}).values() if m}
    if to_bsky:
        note = swap(note, to_bsky)
        attribution = swap(attribution, to_bsky)
        credit = swap(credit, to_bsky) if isinstance(credit, str) else [
            swap(c, to_bsky) for c in credit]
    forms = [credit] if isinstance(credit, str) else list(credit)
    units = []
    for i, t in enumerate(thread.tweets):
        text = swap(t.text, to_bsky)
        if i == 0 and note.strip():
            text = f"{note.strip()}\n\n{text}"
        if t.quoted:
            text = f"{text}\n\n> {swap(t.quoted, to_bsky)}"
        last = i == len(thread.tweets) - 1
        reserve = len(attribution) if (last and attribution) else 0

        def split(cut=0):
            if limit_kind == "bluesky":
                return chunk_for_bluesky(text, reserve=reserve, limit=LIMIT - cut)
            return chunk_text(text, reserve=reserve, limit=MASTODON_LIMIT - cut,
                              url_eff=mastodon_eff)

        chunks, head = split(), ""
        if i == 0 and forms and forms[0]:
            free = len(chunks)                    # posts the opener needs with no credit
            for form in forms:
                chunks, head = split(len(form)), form
                if len(chunks) == free:           # longest wording that costs no extra post
                    break                         # ...otherwise the shortest one stands
        # One post carrying both lines reads as a stutter ("x-post from @a" twice), and the
        # closing line already names the author and carries the link - so the opener's credit
        # yields when they would collide.
        if head and last and attribution and len(chunks) == 1:
            chunks, head = split(), ""
        if head:
            chunks[0] = (chunks[0] + head).rstrip()
        if last and attribution:
            chunks[-1] = (chunks[-1] + attribution).strip()
        for j, c in enumerate(chunks):
            first = j == 0
            units.append({"text": c, "tweet": t,
                          "images": photos_of(t) if first else [],
                          "video": (video_of(t) if videos else None) if first else None,
                          "dids": {h: d for h, d in dids.items() if f"@{h}" in c}
                          if to_bsky else {}})
    return units


class Bluesky:
    name = "bluesky"

    def __init__(self, handle, app_password, pds="https://bsky.social"):
        self.handle, self.app_password, self.pds = handle, app_password, pds
        self.client = None

    def login(self):
        """Log in, retrying only *transient* failures.

        createSession is rate-limited to a handful of attempts per day, and a rejected
        credential is not transient - retrying a 401 three times burns a third of the
        daily quota to learn the same thing three times.
        """
        from atproto import Client
        from atproto_client.exceptions import UnauthorizedError
        self.client = Client(base_url=self.pds)
        last = None
        for attempt in range(3):
            try:
                self.client.login(self.handle, self.app_password)
                return
            except UnauthorizedError as e:
                raise PostError(
                    f"Bluesky rejected the credentials for {self.handle}: "
                    f"{getattr(e.response, 'content', e)}") from e
            except Exception as e:                       # network/5xx blips are common
                last = e
                time.sleep(2 * (attempt + 1))
        raise PostError(f"Bluesky login failed after 3 tries: {type(last).__name__}: {last}")

    def prepare(self, units):
        """Phase 1: upload every image and video as a blob. Nothing is visible yet."""
        from atproto import models
        for u in units:
            if u.get("video"):
                u["embed"] = self._video_embed(u["video"], models)
                continue
            embeds = []
            for m in u["images"]:
                data, _ = shrink(fetch_photo(m.url))
                blob = self.client.upload_blob(data).blob
                embeds.append(models.AppBskyEmbedImages.Image(alt=m.alt or "", image=blob))
            u["embed"] = models.AppBskyEmbedImages.Main(images=embeds) if embeds else None
        return units

    def _video_embed(self, m, models):
        """An app.bsky.embed.video for one MP4.

        `presentation="gif"` is what makes an X animated GIF loop silently in the client the
        way it does on X, rather than arriving as a 2-second video with a play button.

        The blob goes straight to the PDS (the "simple method" in Bluesky's video docs). Their
        video CDN only starts processing once the post reaches the firehose, so a fresh post can
        show an empty player for a few seconds.
        """
        try:
            blob = self.client.upload_blob(fetch_video(m)).blob
        except Exception as e:
            raise PostError(f"Bluesky rejected the video from {m.url}: {e}\n"
                            f"`--no-video` posts the thread without it.") from e
        ratio = (models.AppBskyEmbedDefs.AspectRatio(width=m.width, height=m.height)
                 if m.width and m.height else None)
        return models.AppBskyEmbedVideo.Main(
            video=blob, alt=m.alt or "", aspect_ratio=ratio,
            presentation="gif" if m.kind == "animated_gif" else None)

    def publish(self, units, start=0, refs=None):
        """Phase 2: create records, threading each onto the previous."""
        from atproto import client_utils, models
        root_ref = parent_ref = None
        if refs:
            root_ref = models.create_strong_ref(_Ref(*refs[0]))
            parent_ref = models.create_strong_ref(_Ref(*refs[-1]))
        out = list(refs or [])
        for i, u in enumerate(units):
            if i < start:
                continue
            reply = (models.AppBskyFeedPost.ReplyRef(parent=parent_ref, root=root_ref)
                     if parent_ref is not None else None)
            tb = build_richtext_with_mentions(u["text"], client_utils, u.get("dids"))
            resp = self.client.send_post(tb, reply_to=reply, embed=u.get("embed"))
            ref = models.create_strong_ref(resp)
            root_ref = root_ref or ref
            parent_ref = ref
            out.append((resp.uri, resp.cid))
            yield i, out
            time.sleep(1)


class _Ref:
    """Minimal (uri, cid) holder so a resumed run can rebuild a strong ref."""
    def __init__(self, uri, cid):
        self.uri, self.cid = uri, cid


class Mastodon:
    name = "mastodon"

    def __init__(self, base, token, all_public=False):
        self.base, self.token, self.all_public = base.rstrip("/"), token, all_public

    def _req(self, path, method="GET", body=None, raw=None, content_type=None,
             timeout=45, retries=2):
        import json as _json
        import urllib.error
        import urllib.request
        headers = {"Authorization": f"Bearer {self.token}",
                   "User-Agent": "xthread2social/0.1"}
        data = None
        if raw is not None:
            data = raw
            if content_type:
                headers["Content-Type"] = content_type
        elif body is not None:
            headers["Content-Type"] = "application/json"
            data = _json.dumps(body).encode()
        last = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    payload = r.read().decode("utf-8", "ignore")
                    return _json.loads(payload) if payload else {}
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise PostError(f"Mastodon token rejected (HTTP {e.code}) - expired, "
                                    f"or missing write:statuses/write:media scope")
                if e.code < 500:
                    raise PostError(f"Mastodon HTTP {e.code} {e.read()[:200].decode('utf-8','ignore')}")
                last = e
            except Exception as e:
                last = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
        raise PostError(f"Mastodon unreachable: {last}")

    def login(self):
        acct = self._req("/api/v1/accounts/verify_credentials", retries=1, timeout=20)
        self.username = acct.get("username", "?")

    def _multipart(self, filename, mime, data, fields):
        import uuid
        b = uuid.uuid4().hex
        nl = b"\r\n"
        buf = []
        for k, v in fields.items():
            buf += [b"--", b.encode(), nl,
                    f'Content-Disposition: form-data; name="{k}"'.encode(), nl, nl,
                    str(v).encode(), nl]
        buf += [b"--", b.encode(), nl,
                f'Content-Disposition: form-data; name="file"; filename="{filename}"'.encode(),
                nl, f"Content-Type: {mime}".encode(), nl, nl, data, nl,
                b"--", b.encode(), b"--", nl]
        return b"".join(buf), f"multipart/form-data; boundary={b}"

    def prepare(self, units):
        for u in units:
            attachments = [u["video"]] if u.get("video") else u["images"]
            ids = []
            for m in attachments:
                try:
                    data = fetch_video(m) if m.is_video else fetch_photo(m.url)
                except Exception as e:
                    raise PostError(f"could not fetch {m.url}: {e}\n"
                                    f"`--no-video` posts the thread without it.") from e
                raw, ctype = self._multipart(m.filename, m.mime, data,
                                            {"description": m.alt or ""})
                res = self._req("/api/v2/media", "POST", raw=raw, content_type=ctype,
                                timeout=300 if m.is_video else 120)
                mid = res.get("id")
                # 202 accepted, still transcoding. Video takes far longer than an image, and a
                # status that references an unfinished attachment is rejected.
                if mid and not res.get("url"):
                    for _ in range(60 if m.is_video else 8):
                        time.sleep(2)
                        if self._req(f"/api/v1/media/{mid}", timeout=30, retries=1).get("url"):
                            break
                if not mid:
                    raise PostError(f"Mastodon media upload returned no id for {m.url}")
                ids.append(mid)
            u["media_ids"] = ids
        return units

    def publish(self, units, start=0, refs=None):
        reply_to = refs[-1][0] if refs else None
        out = list(refs or [])
        for i, u in enumerate(units):
            if i < start:
                continue
            body = {"status": u["text"],
                    "visibility": "public" if (i == 0 or self.all_public) else "unlisted"}
            if reply_to:
                body["in_reply_to_id"] = reply_to
            if u.get("media_ids"):
                body["media_ids"] = u["media_ids"]
            res = self._req("/api/v1/statuses", "POST", body=body)
            reply_to = res.get("id")
            out.append((reply_to, res.get("url", "")))
            yield i, out
            time.sleep(1)
