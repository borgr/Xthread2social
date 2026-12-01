"""X @handles -> Bluesky accounts, so a mention on X is still a mention on Bluesky.

An X handle pasted into a Bluesky post is dead text at best, and at worst reads as a claim
about whoever owns that name there. Each mentioned handle is resolved, in this order:

1. `~/.config/xthread2social/handles` - your own `x_handle = bsky.handle` lines. Always wins;
   `x_handle = -` means "never link this one".
2. A cache of earlier answers (found: 30 days, not found: 7 days).
3. Same handle: `<x_handle>.bsky.social` exists and either its display name matches the X
   display name or its bio links the X account.
4. Name search: Bluesky's actor search for the X display name, accepted only when exactly one
   result's display name matches (or, among several, exactly one also links the X account or
   carries the X handle as its first label).

Anything else stays as written. A wrong link is worse than no link, so every step refuses on
ambiguity, and a name with fewer than two words is never searched.

Lookups use Bluesky's public AppView, which needs no login.
"""
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .ledger import DEFAULT as LEDGER_PATH

APPVIEW = "https://public.api.bsky.app/xrpc"
OVERRIDES = Path(os.environ.get(
    "XTHREAD2SOCIAL_HANDLES",
    Path(os.environ.get("XTHREAD2SOCIAL_ENV", Path.home() / ".config/xthread2social/env"))
    .parent / "handles"))
CACHE = LEDGER_PATH.parent / "handles.json"
FOUND_TTL = 30 * 86400
MISS_TTL = 7 * 86400

# An X handle: 1-15 word chars after an @ that is not part of an email, a URL path, or an
# already-qualified handle (@someone.bsky.social, @user@instance).
X_MENTION_RE = re.compile(r"(?<![\w@./])@([A-Za-z0-9_]{1,15})(?![\w@])(?!\.\w)")


@dataclass
class Match:
    handle: str          # Bluesky handle, no @
    did: str
    how: str             # "override" | "same handle" | "name search" | "cache: ..."


def mentioned(text):
    """X handles mentioned in `text`, in order of appearance, without duplicates."""
    seen = []
    for m in X_MENTION_RE.finditer(text or ""):
        if m.group(1).lower() not in [s.lower() for s in seen]:
            seen.append(m.group(1))
    return seen


def swap(text, mapping):
    """Replace each `@x_handle` that `mapping` (lowercase x handle -> bsky handle) resolves."""
    if not text or not mapping:
        return text

    def sub(m):
        bsky = mapping.get(m.group(1).lower())
        return f"@{bsky}" if bsky else m.group(0)
    return X_MENTION_RE.sub(sub, text)


# ---------- name matching ----------

_CUT = re.compile(r"\s[|/·•–—-]\s|[|(\[]")       # "Name | lab", "Name (she/her)", "Name - PhD"


def norm_name(name):
    """Display name reduced to lowercase ASCII words, without emoji, titles or taglines."""
    s = _CUT.split(name or "", 1)[0]
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^\w\s'-]", " ", s.lower())
    words = [w.strip("'-") for w in s.split()]
    return " ".join(w for w in words if w and w not in ("dr", "prof"))


def names_match(a, b):
    a, b = norm_name(a), norm_name(b)
    return bool(a) and a == b


def links_x(profile, x_handle):
    """Whether a Bluesky bio points at this X account (x.com/h, twitter.com/h)."""
    bio = (profile.get("description") or "").lower()
    h = re.escape(x_handle.lower())
    return bool(re.search(rf"(?:x|twitter)\.com/{h}\b", bio))


# ---------- network ----------

def http_get(method, params, timeout=8):
    """One public AppView call. Returns the decoded JSON, or None on any failure."""
    url = f"{APPVIEW}/{method}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "xthread2social/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "ignore"), strict=False)
    except urllib.error.HTTPError as e:
        # 400 is the AppView's answer for "no such actor": a real negative, not an outage.
        return {} if e.code == 400 else None
    except Exception:
        return None


def offline():
    """XTHREAD2SOCIAL_NO_LOOKUP=1 turns resolution off entirely - no network, no cache, no
    overrides - so the test suite renders the same text on every machine."""
    return os.environ.get("XTHREAD2SOCIAL_NO_LOOKUP", "") not in ("", "0")


# ---------- resolver ----------

class Resolver:
    def __init__(self, get=None, overrides=None, cache=None, now=time.time, extra=None):
        self.get = get or http_get
        self.extra = {k.lower(): v for k, v in (extra or {}).items()}   # wins over the file
        self.down = False             # set by the first unreachable call: stop asking
        self.overrides_path = Path(overrides or OVERRIDES)
        self.cache_path = Path(cache or CACHE)
        self.now = now
        self._overrides = None
        self._cache = None

    # -- stores --
    def overrides(self):
        if self._overrides is None:
            self._overrides = {}
            if self.overrides_path.exists():
                for line in self.overrides_path.read_text().splitlines():
                    line = line.split("#", 1)[0].strip()
                    if "=" not in line:
                        continue
                    k, v = (p.strip().lstrip("@") for p in line.split("=", 1))
                    if k:
                        self._overrides[k.lower()] = v
            self._overrides.update(self.extra)
        return self._overrides

    def cache(self):
        if self._cache is None:
            try:
                self._cache = json.loads(self.cache_path.read_text())
            except (OSError, ValueError):
                self._cache = {}
        return self._cache

    def _remember(self, x, match):
        c = self.cache()
        c[x.lower()] = ({"handle": match.handle, "did": match.did, "how": match.how,
                         "t": self.now()} if match else {"t": self.now()})
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(c, indent=1))
        except OSError:
            pass

    # -- lookups --
    def _call(self, method, params):
        """One lookup, or LookupError. After the first failure every later call fails at
        once, so an outage costs one timeout per thread rather than one per handle."""
        if self.down:
            raise LookupError("unreachable")
        r = self.get(method, params)
        if r is None:
            self.down = True
            raise LookupError("unreachable")
        return r

    def _profile(self, actor):
        p = self._call("app.bsky.actor.getProfile", {"actor": actor})
        return p if p.get("did") else None

    def _search(self, q):
        return self._call("app.bsky.actor.searchActors", {"q": q, "limit": 25}).get("actors") or []

    def resolve(self, x_handle, x_name=""):
        """Match or None. Never raises; an unreachable AppView is a None that is not cached."""
        if offline():
            return None
        x = x_handle.lstrip("@")
        key = x.lower()
        ov = self.overrides().get(key)
        if ov is not None:
            if ov in ("", "-"):
                return None
            try:
                p = self._profile(ov)
            except LookupError:
                return None
            return Match(p["handle"], p["did"], "override") if p else None
        hit = self.cache().get(key)
        if hit:
            ttl = FOUND_TTL if hit.get("did") else MISS_TTL
            if self.now() - hit.get("t", 0) < ttl:
                return (Match(hit["handle"], hit["did"], f"cache: {hit.get('how', '?')}")
                        if hit.get("did") else None)
        try:
            match = self._lookup(x, x_name)
        except LookupError:
            return None
        self._remember(x, match)
        return match

    def _lookup(self, x, x_name):
        p = self._profile(f"{x.lower()}.bsky.social")
        if p and (names_match(p.get("displayName"), x_name) or links_x(p, x)):
            return Match(p["handle"], p["did"], "same handle")
        if len(norm_name(x_name).split()) < 2:
            return None
        named = [a for a in self._search(x_name) if names_match(a.get("displayName"), x_name)]
        if len(named) > 1:
            named = [a for a in named
                     if links_x(a, x) or a["handle"].split(".")[0].lower() == x.lower()]
        if len(named) == 1:
            return Match(named[0]["handle"], named[0]["did"], "name search")
        return None

    def resolve_all(self, names):
        """{x_handle: display_name} -> {lowercase x_handle: Match or None}."""
        return {x.lower(): self.resolve(x, n) for x, n in names.items()}
