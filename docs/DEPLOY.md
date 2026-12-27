# Deploying on the Pi (pm2)

Python 3.9+ and pm2. No pip, no virtualenv — deliberately, so an unattended box does not break
during an OS upgrade two years from now.

## 1. Install

First decide **which user runs pm2**, because it determines ownership below. pm2 runs a separate
daemon per user, so if your existing apps are listed by a plain `pm2 ls`, they run as that user
and this one must too — mixing `sudo pm2` and `pm2` silently creates a second daemon and the app
will not appear alongside the others.

```bash
pm2 ls            # if this lists your apps without sudo, use that user below (assumed: pi)
```

```bash
sudo install -d -m 0755 /opt/wshistory
sudo cp scripts/wshistory.py ecosystem.config.js /opt/wshistory/
sudo chmod +x /opt/wshistory/wshistory.py

# pm2 writes the logs, so the log directory must be owned by the user pm2 runs as —
# root-owned 0755 gives "EACCES: permission denied, open '/var/log/wshistory/out.log'".
# /opt/wshistory can stay root-owned: the script only needs read + execute.
sudo install -d -m 0755 -o pi -g pi /var/log/wshistory
```

## 2. Configure

The script reads `/etc/wshistory.env` at runtime if the variables are not already in the
environment. Keep the token here rather than in `ecosystem.config.js`:

```bash
sudo tee /etc/wshistory.env >/dev/null <<'EOF'
WSH_REPO=Py-xxx/WSHistory
WSH_TOKEN=github_pat_...
EOF
sudo chown pi:pi /etc/wshistory.env   # the user pm2 runs as must be able to read it
sudo chmod 600 /etc/wshistory.env
```

Owned by the pm2 user and readable by nobody else. If this is left root-owned, the script runs
but exits with `WSH_TOKEN is required to publish`, because it silently found no env file.

`ecosystem.config.js` is committed to a public repo, and `pm2 save` writes the captured
environment into `~/.pm2/dump.pm2` — a token in either would end up in two places that are easy
to forget when rotating. One root-only file is simpler to reason about.

> **On the existing general token.** A token that "can do anything" works fine here, but it
> means a compromise of the Pi is a compromise of every repo on the account. A fine-grained
> token scoped to `WSHistory` with **Contents: read and write** is enough for Releases and
> limits the blast radius. Your call — worth five minutes if the Pi is exposed at all.

## 3. Backfill once

The only time relics.run is fetched in bulk — once, ever, for every user.

```bash
/opt/wshistory/wshistory.py backfill --days 30
```

Takes a few minutes; it sleeps between fetches on purpose. Re-running is safe — days already in
the manifest are skipped.

## 4. Start under pm2

```bash
cd /opt/wshistory
pm2 start ecosystem.config.js
pm2 save
```

Use the same user as your other pm2 apps — **no `sudo`** if they run as `pi`.

**`pm2 save` only persists what is currently running.** If the start failed and you saved
anyway, the dump records a list *without* this app and it will not come back after a reboot —
so fix the failure, start it, and save again. Confirm with `pm2 ls` that `wshistory` is in the
list before saving.

If pm2 is not yet set to survive reboots:

```bash
sudo pm2 startup      # prints a command to run
```

### What "stopped" means here

Between runs `pm2 ls` shows `wshistory` as **stopped**, with a restart count that climbs by one
each hour. That is correct. It is a oneshot job — `autorestart: false` stops pm2 restarting it
the instant it exits, and `cron_restart` starts it again on schedule.

```bash
pm2 logs wshistory --lines 50     # what it did
pm2 describe wshistory            # next cron firing, last exit code
```

## 5. Alerting when upstream is late

`check` exits non-zero when yesterday's file still is not published, so anything that reacts to
an exit code works:

```bash
/opt/wshistory/wshistory.py check || <your notifier>
```

Run it late enough that "late" means late — 09:00 UTC is about six hours past the usual publish.
Add it as a second pm2 app with `cron_restart: '0 9 * * *'`, or as a plain crontab line; it
needs no token, so it is the one part that can run unprivileged.

## 6. The hourly collector (`wshistory-hourly`)

A second pm2 app in the same `ecosystem.config.js`: once a night it asks Warframe.Market for
every item's hourly statistics, slowly, and publishes finished days (docs/FORMAT.md, "Hourly
dataset"). Same token, same env file.

```bash
sudo cp scripts/wshistory.py scripts/wshourly.py ecosystem.config.js /opt/wshistory/
sudo chmod +x /opt/wshistory/wshourly.py

# The spool holds raw responses for ~3 nights (~100 MB a night). Owned by the pm2 user.
# /var/lib/wshistory also holds `wfm-gate` and `wfm-gate.collector`, the Pi-wide WFM gate and the
# collector's run lock (below), created on first use.
sudo install -d -m 0755 -o pi -g pi /var/lib/wshistory /var/lib/wshistory/hourly
```

**Trial first** (20 items, nothing published, files written to `./wshh-out`):

```bash
cd /tmp && WSH_SPOOL=/tmp/wshh-trial /opt/wshistory/wshourly.py collect --max-items 20 --dry-run
# (uses the real gate, /var/lib/wshistory/wfm-gate, so a trial never overlaps another WFM caller)
ls -la /tmp/wshh-out
```

Then start it. Starting does not crawl in the daytime: outside 22:00–05:00 UTC the script only
publishes from the spool and exits, so the first real run is the next 00:30 UTC. The exception is a
missed night: when the last finished run started over 25 hours ago, it fetches at any hour, because
Warframe.Market only keeps 48 hours.

```bash
cd /opt/wshistory
pm2 start ecosystem.config.js --only wshistory-hourly
pm2 ls        # wshistory-hourly listed (stopped between runs, like wshistory)
pm2 save
```

What to expect:

| When | What |
|---|---|
| First night, ~00:30–03:00 UTC | `pm2 logs wshistory-hourly` shows progress every 250 items, then `run complete`. Nothing is published yet, except the day before yesterday, which goes out partly covered. |
| Second night | The first full day is published: one line per day with item count, rows and KiB for `_closed` and `_live`. **Note those sizes**: they decide how much WarStonks backfills. |
| Every night after | One day published, the spool trimmed. |

The first night's numbers are the real measure of the dataset. A trial from the Mac
(2026-12-16, 20 items) projected ~0.6 MB/day for `_closed` and ~2.5 MB/day for `_live`.

### The Pi-wide WFM gate

Everything on the Pi that calls Warframe.Market (this collector, and the Pulse bot) shares one
limit: **at most one request every 2.5 s for the whole Pi**. The Pi shares a home IP with a
WarStonks user whose app may be scanning at 2.5 req/s, and Warframe.Market's limit (3 req/s) is
per IP. The gate is a file and a lock; every caller, in any language, follows this protocol:

| | |
|---|---|
| File | `/var/lib/wshistory/wfm-gate` (env `WSH_WFM_GATE`), owned by the pm2 user, mode `0664`. Create it if missing. |
| Content | One decimal number and a newline: the Unix time, in seconds, of the last request sent from the Pi (e.g. `1797476500.123`). Empty or unreadable means 0. |
| Lock | An exclusive `flock(2)` on the file (`fcntl.flock(fd, LOCK_EX)` in Python). Node has no flock: the Pulse bot keeps a small python3 helper running that holds it (`scripts/wfm-gate-helper.py` in Pulse). Advisory: every caller must take it. |
| Run lock | `<gate>.collector` (`/var/lib/wshistory/wfm-gate.collector`): the collector holds an exclusive `flock` on it for its whole run. Callers test it without blocking (`LOCK_SH \| LOCK_NB`); while it is held, the bot's background jobs (scanner, tracking, catalog) wait. The kernel drops it if the collector dies. |

Per Warframe.Market request:

0. *Background callers only* (the collector): first wait **without** the lock until 0.25 s
   before `last + 2.5` (read the file unlocked for the estimate). A request already blocked on
   the lock then takes the next turn instead of racing for it. User-facing callers (the bot's
   commands) skip this and block on the lock straight away.
1. Open the file read-write (create it if missing) and take the exclusive lock (blocking).
2. Read the number `last`. If it is more than an hour in the future, treat it as 0 (broken clock or file).
3. Wait until `now ≥ last + 2.5` (sleep while holding the lock; that is what makes it Pi-wide).
4. Note `sent_at = now`, send the request, wait for it to finish.
5. Truncate the file and write `sent_at`.
6. Release the lock and close the file.

After an HTTP 429 (Warframe.Market asked the IP to slow down): take the lock, write
`now + wait − 2.5` if that is later than the current value (so everyone waits `wait` seconds;
use `Retry-After` when sent), release. A caller may space its own requests wider than 2.5 s
(the collector does after a 429) but never narrower.

The collector holds the lock only for one request at a time and waits for its turns unlocked,
so a bot user command waiting on the lock always gets the very next turn (at most one 2.5 s step
behind the collector, not two). The bot's background jobs pause for as long as the run lock is
held. Implementation: `WfmGate` (`call`, `back_off`, `collector_running`) in
`scripts/wshourly.py`; the bot's side is `src/market/gate.js` in Pulse.

### If something goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| `outside the night window … not fetching` at every start | Expected in daytime | Nothing; or `--anytime` to force a run by hand |
| `outside the night window … catching up now` | A night was missed (the Pi was off) | Nothing: it fetches once, ~2.7 h, at the usual pace |
| `HTTP 429, waiting …` lines | Warframe.Market asked us to slow down (or a WarStonks session on the same IP was busy) | Nothing: the pace doubles and recovers, and the gate holds the bot off too. Many in a row stop the night; the next night resumes |
| `PermissionError` on `wfm-gate` | The gate file was created by another user (e.g. the bot under a different account) | `sudo chown pi:pi /var/lib/wshistory/wfm-gate && sudo chmod 664 /var/lib/wshistory/wfm-gate`; run both under the same user |
| `another collector run holds the gate's run lock` | A second `collect` started while one was running (e.g. a hand-run trial during the nightly run) | Nothing: the running one carries on; start the trial after it finishes |
| `answered 403; stopping for the night` | Warframe.Market refused the client outright | Stop the app (`pm2 stop wshistory-hourly`) and find out why before running it again |
| `run stopped early: time budget` | The run took over 5 h | Check the logs for slow responses; `--max-hours` raises the budget |
| A day missing from `hourly-manifest.json` after a Pi outage | No run reached that day within its 3-day window | Hours not fetched within 48 h are gone at the source; the day is published from whatever runs saw it |
| Spool growing past ~400 MB | Days not publishing (token, GitHub down), so runs are kept | Fix the publish error in `pm2 logs`; `wshourly.py publish` retries without fetching |

## Why a missed run does not lose a day

pm2 has **no equivalent of systemd's `Persistent=true`** — if the Pi is off at 03:07, that
firing is simply skipped, with no catch-up.

So `publish` does not just do yesterday. It fills **any missing day in the last 7** (`--window`),
newest first. Correctness therefore does not depend on the scheduler having run: whatever fires
next picks up the gap, whether the Pi was off for an hour or three days.

That also makes the hourly schedule cheap — most runs find nothing to do and exit in well under
a second, having made one conditional request.

If the Pi is off for longer than the window, catch up by hand:

```bash
/opt/wshistory/wshistory.py publish --window 30
```

## Verifying it works

```bash
# What is published right now
curl -s https://github.com/Py-xxx/WSHistory/releases/download/manifest/manifest.json | head -20

# Force a specific day (idempotent — skipped if already published)
/opt/wshistory/wshistory.py publish --day 2026-08-16
```

## Failures seen in practice

Every one of these was hit during the first real deployment.

| Symptom | Cause | Fix |
|---|---|---|
| `EACCES: permission denied, open '/var/log/wshistory/out.log'` | Log directory owned by root, pm2 runs as `pi` | `sudo chown -R pi:pi /var/log/wshistory` |
| App missing after a reboot | `pm2 save` ran while the app was not started, so the dump recorded a list without it | Start it, confirm in `pm2 ls`, then `pm2 save` again |
| `WSH_TOKEN is required to publish` | `pi` cannot read `/etc/wshistory.env` | `sudo chown pi:pi /etc/wshistory.env` (keep it `600`) |
| App missing from your usual `pm2 ls` | Started under `sudo`, creating a second daemon under root | `sudo pm2 delete wshistory`, then start again without `sudo` |
| `--window` not in `publish --help` | An older copy of the script is still in `/opt/wshistory` | Re-copy from the repo |
