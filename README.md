# Xthread2social

Republish an X thread to **your own** Bluesky and Mastodon accounts. No API keys, no server,
no paid tier. Design and rationale: [PLAN.md](PLAN.md).

```bash
xthread2social https://x.com/someone/status/<last-tweet>          # preview (default)
xthread2social <last-tweet-url> <first-tweet-url> --post          # publish
```

Give it the **last** tweet of the thread; it walks backwards to the first. Adding the first
tweet's URL too (either order) upgrades the completeness check from a warning to a proof.

## Platforms

macOS, Linux and Windows. The publishing engine is pure Python; three things differ per
platform, and `--install-listener` picks all three for you:

| | macOS | Linux | Windows |
|---|---|---|---|
| Secrets | Keychain (`security`) | libsecret (`secret-tool`) | DPAPI via `ctypes` |
| Listener | launchd, socket-activated | `systemd --user` socket, `Accept=yes` | resident server + Task Scheduler |
| Between publishes | no process | no process | one idle server |

macOS and Linux get socket activation: the init system holds `127.0.0.1:8765` and starts a
handler *per connection*, so nothing runs, leaks, or needs restarting between publishes.
Windows has no equivalent, so it runs a resident loopback server started at logon — the one
arrangement that can be registered and yet dead when you press the hotkey, which is why
`--doctor` there checks that the port answers, not just that the task exists. Both
arrangements call the same `serve_one()`, so the request path cannot drift between them.

**Only the macOS path has been run end to end.** Linux and Windows are covered by tests over
the unit text, the launcher script, the resident server and the Windows secret store's `ctypes`
marshalling (against a compiled DPAPI stub), and every directive they emit is checked against
systemd's and Microsoft's reference. `PLAN.md` records exactly which parts execute here and
which only read correctly. Before installing, `xthread2social --print-units` prints what would
be written and touches nothing, so on Linux you can pipe it through
`systemd-analyze verify /dev/stdin`. Afterwards `xthread2social --doctor` names the layer that
broke, `journalctl --user -u 'xthread2social@*'` holds the Linux handler's errors, and
`xthread2social-serve --foreground` runs the server in a console on any platform.

## Install (works the same on a new machine)

The Python tool must be installed on each machine — it needs local Python and the local
secret store. Nothing but the code is machine-specific, so it is a clone plus one install:

```bash
git clone https://github.com/borgr/Xthread2social      # anywhere you keep code
python3 -m venv ~/.venvs/xthread2social
~/.venvs/xthread2social/bin/pip install -e ./Xthread2social regex
ln -s ~/.venvs/xthread2social/bin/xthread2social ~/.local/bin/xthread2social   # must be on PATH
```

`pipx install -e ./Xthread2social` does the same in one line where pipx exists.
The userscript is **not** installed from the clone — see [Browser shortcut](#browser-shortcut).

Bare install needs only `atproto` and `pillow`. `pip install 'xthread2social[graphemes]'` adds
`regex`, which makes Bluesky's 300-**grapheme** limit exact instead of approximated.

## Configure

`~/.config/xthread2social/env` (not a repo-local `.env`, so the browser shortcut works from any
directory). Both targets are optional — an unconfigured one is skipped, not fatal.

```ini
ATPROTO_HANDLE=you.bsky.social
ATPROTO_APP_PASSWORD=keychain                # see below
MASTODON_BASE_URL=https://your.instance
MASTODON_ACCESS_TOKEN=keychain
X_HANDLES=yourxname                          # optional; your own threads then go uncredited
```

Secrets set to the literal `keychain` (or left blank) are read from the OS secret store, so
they never exist as plaintext on disk — the macOS Keychain, or libsecret on Linux (`secret-tool`,
from `libsecret-tools`, talking to GNOME Keyring or KWallet). With neither installed the env
file's own value is used, so `chmod 600` it. Store one without it passing through an editor or a
terminal transcript:

The Bluesky secret is an **app password** (Settings → Privacy and security → App passwords),
never your account password. The Mastodon secret is an access token from your instance's
Preferences → Development → New application, with scopes `read:accounts`, `write:statuses`,
`write:media` and nothing else — `read:accounts` only reads your own profile, and is what lets
`--check` verify the token before a publish rather than during one.

```bash
xthread2social --set-secret bluesky      # or: --set-secret mastodon
```

It prompts without echoing, stores the value, and immediately verifies it by logging in.
Rotating is the same command. Avoid shell `read` one-liners for this: `read -rs -p` is
bash-only, and pasting a multi-line block lets `read` swallow the wrong line — both failed
here, the second time storing an empty secret silently.

Rotating is the same command with a new value. `xthread2social --check` confirms it worked.

These are separate from the `discord_atproto_bridge` relay's credentials on purpose: this tool
must not be able to post as `colab-links`.

## What it does

- Walks the thread through X's public syndication endpoint — no auth, no browser.
- Refuses to post unless the chain is contiguous, single-author, and reaches the declared
  first tweet. Half-published threads are the failure this is built to prevent.
- Splits over-long tweets at sentence boundaries (300 graphemes Bluesky / 500 chars Mastodon),
  keeps links clickable, carries images on the post where they appeared.
- Reposts video and animated GIFs as video, choosing the largest MP4 variant under 40 MB. A GIF
  is marked as one, so Bluesky loops it silently instead of showing a play button. Bluesky wants a
  confirmed email on the posting account and caps video posts per day; Mastodon transcodes on its
  own side, which is why a video post takes longer to go out than a text one.
- Uploads **all** media before creating **any** post, so an image failure publishes nothing.
- Records progress per `(thread, target)`: re-run the same command to resume mid-thread.
- Holds a per-thread lock while publishing, so two tabs (or a retry after the browser gave up
  on a slow upload) cannot both start from "nothing posted yet" and publish it twice.
- Mastodon root is public, replies unlisted (`--all-public` to override).
- Credits someone else's thread twice: `🔁 x-post from @author` at the bottom of the **first**
  post, and `— x-post from @author <source>` on the last. The opening line always appears —
  it shrinks to `🔁 x-post @author` or `🔁 @author` to avoid costing an extra post, and takes
  the extra post if even the shortest wording will not fit. `--no-attribution`, or the
  **as mine** box in the overlay, drops both for a thread whose author asked you to carry it
  under your own name. Off by default and never remembered between threads.
- **Your own thread carries nothing at all** — no credit line, no self-reference, and no link
  back to X: reposting yourself is just posting. `--source-link` adds the bare tweet URL back
  when you do want to point at the original. Which handles count as you comes from `X_HANDLES`
  in the env file (comma-separated, `@` optional); with it unset, the Bluesky handle's first
  label is used, so set it if your X and Bluesky names differ — otherwise your own threads get
  credited to you as though a stranger wrote them.
- **Turns X @mentions into Bluesky mentions** — clickable, and they notify the person. Each
  mentioned handle, and the author's in the credit lines, is looked up on Bluesky's public
  AppView: `<handle>.bsky.social` if its display name matches the X one (or its bio links the
  X account), else a search for the X display name that has exactly one matching result.
  Anything ambiguous stays as written, since a wrong person is worse than no link; the
  preview prints a `[mention]` line per handle saying which rule matched. Answers are cached
  (found 30 days, not found 7). When the heuristic is wrong, or misses someone, write it down
  once in `~/.config/xthread2social/handles`:

  ```text
  yanaiela = yanai.bsky.social
  atticusg = -               # never link this one
  ```

  Your own X handles (`X_HANDLES`) always become `ATPROTO_HANDLE`. A resumed publish reuses
  the mapping the thread started with, so the posts split the same way. Mastodon posts keep
  the X handles unchanged. `--no-mentions` skips the lookup.

## Useful flags

| Flag | Effect |
|---|---|
| `--post` | actually publish (everything is preview-only by default) |
| `--to bluesky` / `--to mastodon` | one target instead of both |
| `--alt` | prompt for alt text per image and video (X's endpoint does not expose it) |
| `--no-mentions` | leave @handles as written on Bluesky, with no lookup |
| `--no-video` | post the text without the video or GIF, when a target rejects it |
| `--note TEXT` | your own words above the author's text on the first post |
| `--source-link` | on your own thread, link back to the tweet (off by default) |
| `--no-attribution` | someone else's thread with no credit at all, when its author asked you to post it as yours |
| `--allow-incomplete` | post even though the last tweet has replies (the overlay asks instead) |
| `--save-json f` / `--from-json f` | dump or reuse the parsed thread; `-` reads stdin |
| `--doctor` | check every layer and print which one is broken (see below) |
| `--print-units` | print what `--install-listener` would write, and install nothing |
| `--install-listener` | install the socket-activated agent for the browser shortcut, print its token |
| `--uninstall-listener` | remove that agent |

## Browser shortcut (no terminal)

One-time setup:

```bash
xthread2social --install-listener       # prints a token; installs the agent for your OS
```

On macOS that writes `~/Library/LaunchAgents/io.github.borgr.xthread2social.plist`; on Linux
`~/.config/systemd/user/xthread2social.socket` plus a template
`xthread2social@.service`, then `systemctl --user enable --now`. On Windows it writes a `.cmd`
under `%LOCALAPPDATA%` and registers it with Task Scheduler for logon. On a headless Linux box
`systemctl --user` needs `loginctl enable-linger $USER` first.

Then install the userscript **from the URL** (not from your disk, so a new machine gets it
with one click and pushed edits reach every browser):

<https://raw.githubusercontent.com/borgr/Xthread2social/main/userscript/xthread2social.user.js>

Opening that link with Tampermonkey installed shows its install screen. On the first use it
asks for the token above (also under Tampermonkey's menu → *Set publish token*); it is stored
per-browser, which is why this public file contains no secret.

Now, on any X thread, scroll to its last tweet and either click the **🔁 publish** button in
the bottom-right corner or press the hotkey (**Option+Shift+X** by default). An overlay shows
the thread as it will be posted, per target, with warnings; **Publish** posts it and shows the
links. Nothing leaves the browser and no terminal is involved.

The box at the top of that overlay adds **your own words** above the author's text on the
first post. The preview re-splits as you type, so the character counts and post boundaries
you see are the real ones — a long note pushes the original down into a further post rather
than being truncated. The read is cached for 30 minutes, which is what makes that instant
(and means a thread previewed a minute ago still publishes if X's endpoint goes down in
between). The posts themselves are not editable: rendering is derived from the thread, so an
edit would have to survive re-splitting, and this box covers what a note actually needs.

Next to the target checkboxes, **as mine** appears only on someone else's thread, and drops
both credit lines for the case where the author asked you to carry their thread under your own
name. It re-previews on the spot, because a dropped credit shortens the first post and can
re-split the whole thread. It starts unchecked every time the overlay opens.

**When a hotkey does nothing, it is taken.** Chrome (`Cmd+Shift+T` = reopen closed tab) and
other extensions (1Password grabs `Ctrl+Shift+X`) consume the keystroke before any page script
sees it, and nothing in a userscript can outrank them. Two ways out:

- Tampermonkey menu → *Change hotkey*, then press the combination you want. It is stored
  per-browser, so it survives script updates.
- Free the combination you'd rather use: `chrome://extensions/shortcuts` lists every
  extension-level binding; clear or reassign the one holding it. 1Password's is on that page.

The button never has this problem, which is why it is there. Tampermonkey menu →
*Self-test (is it loaded?)* reports the running version, how many tweets it can see on the
page, whether the token is stored, and whether the listener answers — the first thing to check
if a press does nothing.

How it works: the script collects tweet ids only and calls a listener on `127.0.0.1:8765`,
which launchd (or systemd) starts **on connection** and reaps afterwards — no daemon, nothing to restart
after a reboot. Requests must carry the token, so no other page can make you publish, and the
socket is bound to loopback only. `--uninstall-listener` removes the agent;
`--install-listener --rotate-token` issues a new token (and invalidates the old one).

An extension is required rather than a bookmarklet: x.com sends `default-src 'self'`, so
page-context requests to `127.0.0.1` are blocked. Tampermonkey's `GM_xmlhttpRequest` is exempt.

If the listener is ever down, Tampermonkey's menu → *Copy CLI command (fallback)* puts a
ready-to-run command on the clipboard for a terminal.

## Giving it to someone else

Everything is in this one repo: the Python runner and the userscript are two halves of the
same install, not two projects. Nothing here is account- or machine-specific — no credential,
no handle, no path — so a friend needs no fork and no edit:

1. macOS, Linux or Windows with Python 3.10+ (see [Platforms](#platforms) — only the macOS
   listener has run on real hardware).
2. The three blocks above, in order: **Install** (clone, venv, `pip install -e . regex`,
   symlink onto PATH), **Configure** (their own Bluesky app password and Mastodon access token
   with `read:accounts`, `write:statuses`, `write:media`), **Browser shortcut**
   (`--install-listener`, then install the userscript from the raw URL and paste the token it
   printed).
3. `xthread2social --doctor` first if anything looks wrong — it checks all five layers and is
   the answer to almost every "it stopped working".

The userscript is deliberately installed from the raw URL rather than from their clone, so
pushed fixes reach their browser on the next update check. Their token is theirs: it is
generated locally, lives in their own secret store, and is a capability for *their* listener only.

## When it breaks

Start here, always:

```bash
xthread2social --doctor
```

Five independent things can stop a publish — the env file, the stored secrets, the
socket-activated agent, X's syndication endpoint, and a stale copy of the userscript in the
browser — and from
inside Chrome they all surface as the same "listener not reachable". `--doctor` walks them in
order, prints a line per layer, tails the listener log, and logs in to both accounts without
posting. Fix the topmost `FAIL`; anything below it is usually a consequence.

`--doctor` logs in to both accounts, and Bluesky rate-limits session creation - it is a
diagnosis, not something to put in a loop or a cron job.

Two failures worth naming, because neither looks like a failure:

- **`serve binary`** — a plist pointing at a path that no longer exists (a moved or rebuilt
  venv) loads cleanly and then resets every connection. `--install-listener` again, from the
  interpreter the package is actually installed in.
- **`userscript (github)`** — reloading an x.com page does *not* reload the script. Tampermonkey
  swaps in a new copy only on an `@version` bump, so reinstall over the top from the raw URL.
  Every overlay prints its own version in its footer, so a stale copy is visible on sight.

Publishes through the browser are logged with timestamps to
`~/.local/share/xthread2social/serve.log`, trimmed at 512 KiB so it never needs attention.
The per-thread ledger sits beside it in `ledger.json`; deleting an entry makes that thread
publishable again, which is the only manual surgery this tool has.

The syndication endpoint is undocumented (it powers Vercel's `react-tweet`). If it stops
serving, `xthread2social --from-json` still accepts a thread from any source — that's the
fallback path, and the reason `thread.json` is the only interface between reading and posting.
`--doctor` fetches one ancient public tweet and checks the payload's *shape*, so a silent
change to the endpoint shows up as a `FAIL` line rather than as a mangled post.

```bash
python3 -m unittest discover -s tests      # offline, except one secret-store round-trip
```

---
More tools and guides by Leshem Choshen: [tools](https://borgr.github.io/tools/) · [guides](https://borgr.github.io/guides/) · [homepage](https://borgr.github.io/)
