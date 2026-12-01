"""Localhost listener so publishing never leaves the browser.

launchd owns the socket (127.0.0.1 only) and starts this handler *on connection* with the
connected socket as stdin/stdout, then reaps it - there is no idle daemon and nothing to
keep alive. The userscript calls it with GM_xmlhttpRequest, which is exempt from x.com's
CSP; a page-context fetch to 127.0.0.1 would be blocked outright.

Requests must carry `X-Token` matching the Keychain-stored LISTENER_TOKEN, so a random
page cannot make you publish. Two routes, deliberately: /preview renders and returns the
posts, /publish writes them. The browser shows the preview and asks before calling /publish.
"""
import errno
import json
import os
import shlex
import socket
import subprocess
import sys
import traceback
from contextlib import redirect_stdout

from . import __version__, config
from .cli import (attribution_for, build_targets, credit_for, is_mine, mention_map,
                  publish as do_publish)
from .ledger import DEFAULT as LEDGER_PATH
from .ledger import Busy
from .read_syndication import IncompleteError, ReadError, read_thread
from .targets import render

LOG = LEDGER_PATH.parent / "serve.log"
MAX_BODY = 64 * 1024
MAX_LOG = 512 * 1024


def log(msg):
    """Append one timestamped line, keeping the file bounded.

    launchd's own stderr file is easy to lose track of and nothing rotates it; a log that
    grows forever is a log nobody opens. When the file passes MAX_LOG the older half is
    dropped, which keeps months of ordinary use in a file small enough to read at once.
    """
    import time
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > MAX_LOG:
            tail = LOG.read_bytes()[-MAX_LOG // 2:].split(b"\n", 1)[-1]
            LOG.write_bytes(b"[log trimmed]\n" + tail)
        with open(LOG, "a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass                                     # never fail a publish over a log write


class Args:
    """The subset of the CLI's argparse namespace that render/publish read."""
    def __init__(self, to, all_public=False, no_attribution=False, note="", no_video=False,
                 no_mentions=False):
        self.to = to
        self.no_mentions = no_mentions
        self.all_public = all_public
        self.no_attribution = no_attribution
        self.note = note
        self.no_video = no_video


def _targets_wanted(payload):
    want = payload.get("to") or ["bluesky", "mastodon"]
    return [t for t in want if t in ("bluesky", "mastodon")]


def _thread(payload):
    """The read, cached for TTL. Editing the note re-previews; publishing re-reads what was
    previewed - neither should re-walk the chain against X.

    X virtualizes off-screen tweets out of the DOM, so the earliest tweet visible in the
    browser is often mid-thread rather than the real opener. Only the newest id is walked from
    (all the way to the true conversation root), while any earlier ids / focused tweet id are
    checked via `must_include` so a stray reply below the thread still cannot slip through.
    """
    from . import cache
    from .read_syndication import parse_ids
    urls = payload.get("urls") or []
    if not urls:
        raise ReadError("no tweet urls given")
    allow = bool(payload.get("allow_incomplete"))
    ids = parse_ids(urls)
    focus = parse_ids([payload["focus"]]) if payload.get("focus") else []
    must = sorted(set(ids[:-1] + focus), key=int)
    key = [ids[-1], *must]
    hit = cache.get(key, allow)
    if hit:
        return hit
    return cache.put(key, allow,
                     read_thread([ids[-1]], allow_incomplete=allow, must_include=must))


def _web_url(target, ref, handle):
    """Ledger refs -> something clickable. Bluesky stores at-uris, Mastodon stores urls."""
    if target == "mastodon":
        return ref[1] if len(ref) > 1 else ""
    uri = ref[0]
    return f"https://bsky.app/profile/{handle}/post/{uri.rsplit('/', 1)[-1]}" if uri else ""


def route_preview(payload):
    thread = _thread(payload)
    args = Args(_targets_wanted(payload), no_attribution=bool(payload.get("no_attribution")),
                note=payload.get("note", ""), no_video=bool(payload.get("no_video")),
                no_mentions=bool(payload.get("no_mentions")))
    out = {"author": thread.author, "tweets": len(thread.tweets),
           "source_url": thread.source_url, "warnings": list(thread.warnings),
           "urls": [t.url for t in thread.tweets], "mine": is_mine(thread),
           "credited": bool(credit_for(thread, args) or attribution_for(thread, args)),
           "targets": {}}
    mmap = mention_map(thread, args)
    out["mentions"] = {x: (m.handle if m else None) for x, m in mmap.items()}
    index = {t.id: i + 1 for i, t in enumerate(thread.tweets)}
    for kind in args.to:
        units = render(thread, kind, attribution_for(thread, args), credit_for(thread, args),
                       note=args.note, videos=not args.no_video, mentions=mmap)
        # A tweet longer than the target's cap becomes several posts; say so, so "1 tweet ->
        # 2 posts" reads as splitting rather than as the reader having grabbed a stray tweet.
        parts = {}
        for u in units:
            parts[u["tweet"].id] = parts.get(u["tweet"].id, 0) + 1
        seen = {}
        rows = []
        for u in units:
            tid = u["tweet"].id
            seen[tid] = seen.get(tid, 0) + 1
            vid = u.get("video")
            rows.append({"text": u["text"], "images": [m.url for m in u["images"]],
                         "video": ({"kind": vid.kind, "ms": vid.duration_ms} if vid else None),
                         "tweet": index.get(tid, 0), "part": seen[tid], "parts": parts[tid]})
        out["targets"][kind] = rows
    return out


def route_publish(payload):
    """Publish, keeping the handler's stdout clean - it is the socket, not a terminal."""
    thread = _thread(payload)
    args = Args(_targets_wanted(payload), all_public=bool(payload.get("all_public")),
                no_attribution=bool(payload.get("no_attribution")),
                note=payload.get("note", ""), no_video=bool(payload.get("no_video")),
                no_mentions=bool(payload.get("no_mentions")))
    targets = build_targets(args)
    if not targets:
        return {"error": f"no target configured - see {config.PATH}"}
    log(f"publish {thread.source_url} -> {', '.join(t.name for t in targets)}")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a") as fh:
        with redirect_stdout(fh):
            failures = do_publish(thread, args, targets)
    from .ledger import Ledger
    result, handle = {}, config.get("ATPROTO_HANDLE", "")
    for tgt in targets:
        count, refs = Ledger().done(thread.root_id, tgt.name)
        result[tgt.name] = {"posts": count, "failed": tgt.name in failures,
                            "url": _web_url(tgt.name, refs[0], handle) if refs else ""}
    notify(thread, result)
    return {"author": thread.author, "results": result, "log": str(LOG)}


def notify(thread, result):
    """A desktop notification, because the browser tab may already be gone."""
    ok = [f"{k} {v['posts']}" for k, v in result.items() if not v["failed"]]
    bad = [k for k, v in result.items() if v["failed"]]
    msg = ("failed: " + ", ".join(bad)) if bad else ("posted " + ", ".join(ok))
    if sys.platform == "darwin":
        cmd = ["osascript", "-e",
               f'display notification {shlex.quote(msg)} '
               f'with title "Xthread2social" subtitle "@{thread.author}"']
    else:
        cmd = ["notify-send", f"Xthread2social - @{thread.author}", msg]
    try:
        subprocess.run(cmd, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass                                     # no notifier installed is not a failure


ROUTES = {"/preview": route_preview, "/publish": route_publish}


def handle(method, path, headers, body):
    """-> (status, payload). Auth first: an unauthenticated caller learns nothing else."""
    token = config.get("LISTENER_TOKEN")
    if not token:
        return 503, {"error": "listener has no token; run xthread2social --install-listener"}
    if headers.get("x-token") != token:
        # Logged: "the token is not accepted" is otherwise indistinguishable from "the agent
        # is not running", and that guess costs a reinstall.
        log(f"{method} {path} 403 bad token")
        return 403, {"error": "bad or missing X-Token"}
    if path == "/ping":
        return 200, {"ok": True, "version": __version__}
    if method != "POST" or path not in ROUTES:
        return 404, {"error": f"no route for {method} {path}"}
    try:
        payload = json.loads(body or b"{}")
    except ValueError as e:
        return 400, {"error": f"bad json: {e}"}
    try:
        out = ROUTES[path](payload)
        log(f"{method} {path} 200")
        return 200, out
    except IncompleteError as e:
        # Not an error the user can fix by editing a URL: the replies may simply be other
        # people's. Hand it back as a question so the overlay can offer "publish anyway".
        log(f"{method} {path} needs_confirm: {e}")
        return 200, {"needs_confirm": str(e)}
    except Busy as e:
        log(f"{method} {path} 409 {e}")
        return 409, {"error": str(e)}
    except ReadError as e:
        log(f"{method} {path} 400 {e}")
        return 400, {"error": str(e)}
    except Exception as e:
        log(f"{method} {path} 500 {type(e).__name__}: {e}")
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a") as fh:
            traceback.print_exc(file=fh)
        return 500, {"error": f"{type(e).__name__}: {e}", "log": str(LOG)}


def read_request(fin):
    """Parse one HTTP request off a socket we were handed. No framework, no listener."""
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = fin.read(1)
        if not chunk:
            return None, None, {}, b""
        head += chunk
        if len(head) > MAX_BODY:
            return None, None, {}, b""
    raw, _, rest = head.partition(b"\r\n\r\n")
    lines = raw.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    method, path = (parts + ["", ""])[:2]
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    n = min(int(headers.get("content-length") or 0), MAX_BODY)
    body = rest + (fin.read(n - len(rest)) if n > len(rest) else b"")
    return method, path.split("?")[0], headers, body


def write_response(fout, status, payload):
    blob = json.dumps(payload).encode()
    fout.write(f"HTTP/1.1 {status} {'OK' if status == 200 else 'ERROR'}\r\n"
               f"Content-Type: application/json\r\n"
               f"Content-Length: {len(blob)}\r\n"
               f"Connection: close\r\n\r\n".encode() + blob)
    fout.flush()


def serve_one(fin, fout):
    """Read one request off a pair of byte streams, answer it, done.

    Both modes end up here: socket activation hands us the connection as stdin/stdout, and the
    foreground server hands us a connection's rfile/wfile. Keeping one function means the
    resident path can never drift from the path that is exercised every day on macOS.
    """
    method, path, headers, body = read_request(fin)
    if not method:
        return
    write_response(fout, *handle(method, path, headers, body))


def _server_classes():
    """The resident server and its handler.

    Built lazily so socketserver loads only where a resident server is used, and so the
    address-reuse choice below can be asserted in a test.
    """
    import socketserver

    class Handler(socketserver.StreamRequestHandler):
        timeout = 900                             # a slow upload must not be cut off

        def handle(self):
            serve_one(self.rfile, self.wfile)

    class Server(socketserver.ThreadingTCPServer):
        # On Windows SO_REUSEADDR lets another process bind this same address and receive
        # the connections, token included, so it stays off there and server_bind sets
        # SO_EXCLUSIVEADDRUSE. The cost is one retry while the port is in TIME_WAIT.
        allow_reuse_address = sys.platform != "win32"
        daemon_threads = True

        def server_bind(self):
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            super().server_bind()

    return Server, Handler


def serve_forever(port=None, host="127.0.0.1", ready=None):
    """A resident loopback server, for platforms without socket activation (Windows).

    Unused on macOS and Linux, where launchd and systemd start one handler per connection.
    Available anywhere as `xthread2social-serve --foreground`, which puts tracebacks on the
    terminal instead of in the log.
    """
    from .listener import PORT
    Server, Handler = _server_classes()
    want = PORT if port is None else port
    try:
        srv = Server((host, want), Handler)
    except OSError as e:
        if e.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE)):
            raise SystemExit(
                f"{host}:{want} is already taken - the listener is probably already running "
                f"(check with `xthread2social --doctor`), or something else holds the port.")
        raise
    with srv:
        log(f"foreground server listening on {host}:{srv.server_address[1]}")
        if ready:
            ready(srv)                            # tests use this to stop after one request
        srv.serve_forever()


def main(argv=None):
    config.load()
    config.resolve_secrets(config.SECRETS + ("LISTENER_TOKEN",))
    argv = sys.argv[1:] if argv is None else argv
    if "--foreground" in argv:
        serve_forever()
        return 0
    serve_one(sys.stdin.buffer, sys.stdout.buffer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
