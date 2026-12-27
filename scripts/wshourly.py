#!/usr/bin/env python3
"""Archive Warframe.Market's hourly statistics for every tradable item, one UTC day per file.

Warframe.Market's `/v1/items/{slug}/statistics` only ever serves the last 48 hours at hourly
resolution. Anything older is gone, for everyone. This job keeps it: once a night, slowly, it
asks for every item's statistics, keeps the raw responses in a local spool, and publishes each
finished UTC day as two GitHub Release assets (closed trades, and live order-book rows) with an
index, `hourly-manifest.json`. WarStonks backfills new installs from it, and the Pulse bot can
read the same rows so its numbers match the app's.

Shares the publisher's rules (see `wshistory.py` and `docs/FORMAT.md`): standard library only,
idempotent, and never a manifest entry for a file that is not there.

**Gentle on purpose.** The Pi shares a home IP with a WarStonks user, and the Pulse bot runs on
the Pi too. Every Warframe.Market call from the Pi, from any process, goes through one shared
gate (`WfmGate`, protocol in docs/DEPLOY.md, "The Pi-wide WFM gate"): at most one request every
2.5 s for the whole Pi. This job also backs off on HTTP 429 and gives up for the night when the
API keeps refusing.

Why a day is published a night late: a run at time t holds [t-48h, t]. The night after day D
holds all of D, but the night after that also holds most of D, including any hour the first run
saw before Warframe.Market had finished aggregating it. D is published once a run that started
on D+2 has finished (the 24-hour overlap is deduplicated), or once D+3 has begun, when no run can
add anything to it any more.

Usage:
    wshourly.py collect                          # the nightly pm2 job: fetch, then publish
    wshourly.py collect --max-items 20 --dry-run # trial: fetch 20 items, publish nothing
    wshourly.py publish                          # publish finished days from the spool only
    wshourly.py publish --dry-run                # build the files locally and print their size
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wshistory import (  # noqa: E402  (sibling module, deployed alongside)
    DEFAULT_ENV_FILE,
    MANIFEST_TAG,
    Fatal,
    GitHub,
    load_env_file,
    log,
)

SCHEMA = 1
SOURCE = "warframe.market"
ENDPOINT = "/v1/items/{slug}/statistics"
WFM_ITEMS_URL = "https://api.warframe.market/v2/items"
WFM_STATISTICS_URL = "https://api.warframe.market/v1/items/{slug}/statistics"
HOURLY_MANIFEST_NAME = "hourly-manifest.json"
DEFAULT_SPOOL = "/var/lib/wshistory/hourly"
DEFAULT_WFM_GATE = "/var/lib/wshistory/wfm-gate"
# One Warframe.Market request per this many seconds for the whole Pi (collector and bot together).
PI_WFM_INTERVAL = 2.5
# A finished run older than this means last night's was missed: fetch at any hour (missed_a_night).
CATCH_UP_AFTER = dt.timedelta(hours=25)
# The collector waits unlocked until this long before its turn, then takes the gate (WfmGate.call).
UNLOCKED_LEAD = 0.25

# The same request headers WarStonks sends, so the archive holds exactly what the app would see.
WFM_HEADERS = {
    "Language": "en",
    "Platform": "pc",
    "Crossplay": "true",
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
}
USER_AGENT = (
    "WSHistory/1.0 (+https://github.com/{repo}) "
    "nightly statistics archive, at most one request every 2.5 s; contact via repo issues"
)

# Position is the contract; append only. Fields Warframe.Market adds later are appended after
# these, sorted, and named in each file's `columns`. `id` is Warframe.Market's per-row random id:
# meaningless outside their database, and it defeats compression, so it is the one field dropped.
COLUMNS = [
    "item_id", "domain", "order_type", "mod_rank", "subtype", "amber_stars", "cyan_stars",
    "datetime", "volume", "min_price", "max_price", "open_price", "closed_price",
    "avg_price", "wa_price", "median", "moving_avg", "donch_top", "donch_bot",
]
DROPPED_FIELDS = {"id"}
# What makes two rows the same observation. A later run's copy of a row replaces an earlier one.
ROW_KEY = ("item_id", "domain", "order_type", "mod_rank", "subtype", "amber_stars",
           "cyan_stars", "datetime")
FILES = {"closed": ("closed",), "live": ("buy", "sell")}

RUN_FORMAT = "%Y-%m-%dT%H%MZ"


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(moment: dt.datetime) -> str:
    return f"{moment:%Y-%m-%dT%H:%M:%SZ}"


# ── Warframe.Market ─────────────────────────────────────────────────────────────────────────

class Refused(Exception):
    """Warframe.Market said no in a way that should slow us down (429) or stop us (403)."""

    def __init__(self, status: int, retry_after: float | None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class WfmGate:
    """The Pi-wide Warframe.Market gate, shared by every process on the Pi (docs/DEPLOY.md).

    The gate file holds one number: the Unix time (seconds, decimal) of the last request sent
    from the Pi. A caller takes an exclusive `flock` on it, waits until `interval` seconds have
    passed since that time, sends its request, writes the time it sent it, and releases the lock.
    A value in the future is a back-off another process asked for after a 429: wait for it too.

    The collector is background work, so it yields: it waits *unlocked* until just before its
    turn and only then takes the lock. A Pulse user command already blocked on the lock therefore
    always gets the next turn. And for the whole run it holds `<gate>.collector`
    (`collector_running`), which tells the bot to hold its own background jobs.
    """

    def __init__(self, path: str, interval: float = PI_WFM_INTERVAL) -> None:
        self.path = path
        self.interval = interval
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def _open(self) -> int:
        descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o664)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return descriptor

    @staticmethod
    def _read(descriptor: int) -> float:
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            last = float(os.read(descriptor, 64).decode().strip() or 0)
        except ValueError:
            return 0.0
        # A stamp over an hour ahead is a broken clock or file, not a back-off: ignore it.
        return 0.0 if last > time.time() + 3600 else last

    @staticmethod
    def _write(descriptor: int, stamp: float) -> None:
        os.ftruncate(descriptor, 0)
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.write(descriptor, f"{stamp:.3f}\n".encode())

    def _peek(self) -> float:
        """The last request's time, read without the lock (an estimate for waiting unlocked)."""
        try:
            with open(self.path, "rb") as handle:
                last = float(handle.read(64).decode().strip() or 0)
        except (OSError, ValueError):
            return 0.0
        return 0.0 if last > time.time() + 3600 else last

    def call(self, send, interval: float | None = None):
        """Run `send()` (one Warframe.Market request) under the gate and return its result."""
        spacing = max(self.interval, interval or 0.0)
        # Wait unlocked until just before our turn, so a request already blocked on the lock
        # (the bot's user commands block straight away) takes the next turn instead of racing us.
        early = self._peek() + spacing - UNLOCKED_LEAD - time.time()
        if early > 0:
            time.sleep(early)
        descriptor = self._open()
        try:
            wait = self._read(descriptor) + spacing - time.time()
            if wait > 0:
                time.sleep(wait)
            sent_at = time.time()
            try:
                return send()
            finally:
                self._write(descriptor, sent_at)
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    @contextlib.contextmanager
    def collector_running(self):
        """Hold `<gate>.collector` for a whole run: the bot's background jobs pause while it is
        held, and the kernel drops it if this process dies. A second run is refused."""
        descriptor = os.open(self.path + ".collector", os.O_RDWR | os.O_CREAT, 0o664)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            raise Fatal("another collector run holds the gate's run lock")
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def back_off(self, seconds: float) -> None:
        """Hold every Pi process off Warframe.Market for `seconds` (after a 429)."""
        descriptor = self._open()
        try:
            until = time.time() + seconds - self.interval
            if until > self._read(descriptor):
                self._write(descriptor, until)
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def wfm_get(url: str, repo: str, timeout: int = 30) -> bytes:
    """GET a Warframe.Market URL. Returns the body *as sent*: gzip bytes when the server gzipped.

    Raises Refused on 429/403, Fatal on anything else that is not a 2xx. A 404 is a Fatal with
    `HTTP 404` in it, which the caller treats as "item gone", not as a failure of the run.
    """
    headers = dict(WFM_HEADERS)
    headers["User-Agent"] = USER_AGENT.format(repo=repo)
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            if response.headers.get("Content-Encoding", "").lower() != "gzip":
                body = gzip.compress(body, compresslevel=6, mtime=0)
            return body
    except urllib.error.HTTPError as error:
        if error.code in (403, 429):
            retry = error.headers.get("Retry-After") if error.headers else None
            try:
                retry_after = float(retry) if retry else None
            except ValueError:
                retry_after = None
            raise Refused(error.code, retry_after) from error
        raise Fatal(f"{url} -> HTTP {error.code}") from error
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        raise Fatal(f"{url} unreachable: {getattr(error, 'reason', error)}") from error


def fetch_item_list(repo: str, gate: WfmGate) -> list[dict]:
    """Every tradable item as {id, slug}. One request."""
    raw = gzip.decompress(gate.call(lambda: wfm_get(WFM_ITEMS_URL, repo, timeout=120)))
    data = json.loads(raw).get("data")
    if not isinstance(data, list) or not data:
        raise Fatal("Warframe.Market item list is empty or malformed")
    items = [{"id": entry["id"], "slug": entry["slug"]}
             for entry in data if isinstance(entry, dict) and entry.get("id") and entry.get("slug")]
    items.sort(key=lambda entry: entry["slug"])
    return items


# ── spool ───────────────────────────────────────────────────────────────────────────────────
#
# <spool>/runs/<YYYY-MM-DDTHHMMZ>/
#     items.json          the item list this run walks
#     <slug>.json.gz      Warframe.Market's response, as sent
#     state.json          {"gone": [...], "failed": [...], "finished_at": ...}
#     DONE                present once every item was attempted

def run_started_at(name: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(name, RUN_FORMAT).replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def list_runs(spool: str) -> list[tuple[dt.datetime, str]]:
    runs_dir = os.path.join(spool, "runs")
    if not os.path.isdir(runs_dir):
        return []
    runs = []
    for name in os.listdir(runs_dir):
        started = run_started_at(name)
        if started:
            runs.append((started, os.path.join(runs_dir, name)))
    runs.sort()
    return runs


def read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json_atomic(path: str, value) -> None:
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(value, handle, separators=(",", ":"))
    os.replace(temporary, path)


def write_bytes_atomic(path: str, payload: bytes) -> None:
    temporary = f"{path}.tmp"
    with open(temporary, "wb") as handle:
        handle.write(payload)
        # On disk before the rename: a power cut on 2026-12-21 left renamed but empty responses.
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def choose_run(spool: str, now: dt.datetime, resume_hours: float) -> str:
    """Resume the newest unfinished run if it is recent, else start a new one."""
    runs = list_runs(spool)
    if runs:
        started, path = runs[-1]
        if not os.path.exists(os.path.join(path, "DONE")) and now - started < dt.timedelta(hours=resume_hours):
            log(f"resuming run {os.path.basename(path)}")
            return path
    path = os.path.join(spool, "runs", now.strftime(RUN_FORMAT))
    os.makedirs(path, exist_ok=True)
    return path


def is_fetched(path: str) -> bool:
    """A response is on disk and not cut short: gzip's trailer is checked, not only its presence."""
    try:
        with gzip.open(path, "rb") as handle:
            return bool(handle.read())
    except (OSError, EOFError, zlib.error):
        return False


def missed_a_night(spool: str, now: dt.datetime) -> bool:
    """True when the last finished run is over a day old, so tonight's may be too late.

    Warframe.Market serves 48 hours: after an outage, every hour waited until the night is an hour
    of history lost for good. A spool without a finished run is a first install, not an outage."""
    finished = [started for started, path in list_runs(spool)
                if os.path.exists(os.path.join(path, "DONE"))]
    return bool(finished) and now - finished[-1] > CATCH_UP_AFTER


def collect(args, repo: str) -> str:
    """Walk every item once. Returns the run directory. Never publishes.

    Holds the gate's run lock throughout, so the Pulse bot holds its background jobs meanwhile
    (its user commands still get turns between ours)."""
    gate = WfmGate(args.wfm_gate)
    with gate.collector_running():
        return _collect(args, repo, gate)


def _collect(args, repo: str, gate: WfmGate) -> str:
    now = utc_now()
    run = choose_run(args.spool, now, args.resume_hours)
    items_path = os.path.join(run, "items.json")
    items = read_json(items_path, None)
    if items is None:
        items = fetch_item_list(repo, gate)
        write_json_atomic(items_path, items)
    if args.max_items:
        items = items[: args.max_items]

    state_path = os.path.join(run, "state.json")
    state = read_json(state_path, {"gone": [], "failed": []})
    gone = set(state.get("gone", []))
    deadline = time.monotonic() + args.max_hours * 3600

    def pending() -> list[dict]:
        return [item for item in items
                if item["slug"] not in gone
                and not is_fetched(os.path.join(run, f"{item['slug']}.json.gz"))]

    delay = args.delay
    consecutive_failures = 0
    aborted = None
    todo = pending()
    log(f"{len(todo)} of {len(items)} item(s) to fetch, one every {delay:.1f}s "
        f"(~{len(todo) * delay / 3600:.1f} h)")
    started = time.monotonic()

    # Two passes: anything that failed on the first is retried once at the end, when a
    # transient fault has had time to clear.
    for attempt in (1, 2):
        failed: list[str] = []
        for index, item in enumerate(todo):
            if time.monotonic() > deadline:
                aborted = f"time budget of {args.max_hours} h used up"
                break
            url = WFM_STATISTICS_URL.format(slug=urllib.parse.quote(item["slug"]))
            try:
                # The gate spaces this from the Pi's last Warframe.Market call, whoever made it.
                body = gate.call(lambda: wfm_get(url, repo), interval=delay)
                # Parse before keeping it: a truncated or HTML body must not reach the spool.
                payload = json.loads(gzip.decompress(body)).get("payload")
                if not isinstance(payload, dict):
                    raise Fatal(f"{item['slug']}: response has no payload")
                write_bytes_atomic(os.path.join(run, f"{item['slug']}.json.gz"), body)
                consecutive_failures = 0
                # Recover towards the configured pace after a back-off.
                delay = max(args.delay, delay * 0.9)
            except Refused as refusal:
                if refusal.status == 403:
                    aborted = "Warframe.Market answered 403; stopping for the night"
                    break
                consecutive_failures += 1
                delay = min(delay * 2, 30.0)
                wait = refusal.retry_after if refusal.retry_after is not None else delay * 5
                log(f"{item['slug']}: HTTP 429, waiting {wait:.0f}s, pace now one per {delay:.1f}s")
                # Through the gate, so the bot holds off too: the 429 was for the whole IP.
                gate.back_off(min(wait, 300))
                failed.append(item["slug"])
            except (Fatal, json.JSONDecodeError, OSError, EOFError) as error:
                if "HTTP 404" in str(error):
                    gone.add(item["slug"])  # delisted since the item list was fetched
                    continue
                consecutive_failures += 1
                failed.append(item["slug"])
                log(f"{item['slug']}: {error}")
            if consecutive_failures >= args.max_consecutive_failures:
                aborted = f"{consecutive_failures} failures in a row; stopping for the night"
                break
            if (index + 1) % 250 == 0:
                log(f"  {index + 1}/{len(todo)} fetched ({(time.monotonic() - started) / 60:.0f} min)")
        state = {"gone": sorted(gone), "failed": failed}
        write_json_atomic(state_path, state)
        if aborted or not failed:
            break
        todo = [item for item in items if item["slug"] in set(failed)]
        log(f"retrying {len(todo)} failed item(s)")

    if aborted:
        log(f"run stopped early: {aborted}")
    else:
        state["finished_at"] = iso(utc_now())
        write_json_atomic(state_path, state)
        if not args.max_items:
            with open(os.path.join(run, "DONE"), "w", encoding="utf-8") as handle:
                handle.write(state["finished_at"])
        log(f"run complete in {(time.monotonic() - started) / 60:.0f} min, "
            f"{len(state['failed'])} item(s) failed, {len(gone)} gone")
    return run


# ── building a day ──────────────────────────────────────────────────────────────────────────

def response_rows(item_id: str, payload: dict):
    """Flatten one statistics payload into row dicts: raw fields plus item_id/domain/order_type.

    The only normalisation: `statistics_closed` rows carry no `order_type`, so they get "closed"
    (live rows already say "buy" or "sell"). Everything else is Warframe.Market's, verbatim.
    """
    for section in ("statistics_closed", "statistics_live"):
        domains = payload.get(section)
        if not isinstance(domains, dict):
            continue
        for domain, rows in domains.items():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("datetime"), str):
                    continue
                record = {key: value for key, value in row.items() if key not in DROPPED_FIELDS}
                record["item_id"] = item_id
                record["domain"] = domain
                if section == "statistics_closed":
                    record["order_type"] = "closed"
                yield record


def sort_key(record: dict):
    def text(value):
        return "" if value is None else str(value)

    def number(value):
        return -1 if value is None else value

    return (record["item_id"], record["domain"], text(record.get("order_type")),
            number(record.get("mod_rank")), text(record.get("subtype")),
            number(record.get("amber_stars")), number(record.get("cyan_stars")),
            record["datetime"])


def assemble_day(day: str, runs: list[tuple[dt.datetime, str]]) -> dict:
    """Merge every spooled response that touches `day` into rows dated `day`.

    Runs are read oldest first so a later run's copy of a row wins: an hour seen while it was
    still being aggregated is replaced by the finished figure.
    """
    merged: dict[tuple, dict] = {}
    items_seen: set[str] = set()
    items_listed: dict[str, str] = {}
    used_runs = []
    for started, path in runs:
        items = read_json(os.path.join(path, "items.json"), [])
        for item in items:
            items_listed[item["id"]] = item["slug"]
        contributed = False
        for item in items:
            spooled = os.path.join(path, f"{item['slug']}.json.gz")
            if not os.path.exists(spooled):
                continue
            try:
                with open(spooled, "rb") as handle:
                    payload = json.loads(gzip.decompress(handle.read())).get("payload") or {}
            except (OSError, EOFError, json.JSONDecodeError) as error:
                log(f"{os.path.basename(path)}/{item['slug']}: unreadable spool file ({error})")
                continue
            for record in response_rows(item["id"], payload):
                if record["datetime"][:10] != day:
                    continue
                merged[tuple(record.get(key) for key in ROW_KEY)] = record
                items_seen.add(item["id"])
                contributed = True
        if contributed:
            used_runs.append(os.path.basename(path))
    hours = {record["datetime"][:13] for record in merged.values() if record["domain"] == "48hours"}
    return {
        "records": sorted(merged.values(), key=sort_key),
        "items": len(items_seen),
        "items_missing": sorted(set(items_listed) - items_seen),
        "coverage_hours": len(hours),
        "runs": used_runs,
    }


def encode_file(day: str, kind: str, records: list[dict], built: dict) -> tuple[bytes, int]:
    """One gzipped day file for `kind` ("closed" or "live"). Returns (bytes, row count)."""
    wanted = [record for record in records if record.get("order_type") in FILES[kind]]
    extras = sorted({key for record in wanted for key in record} - set(COLUMNS))
    columns = COLUMNS + extras
    document = {
        "schema": SCHEMA,
        "day": day,
        "kind": kind,
        "source": SOURCE,
        "endpoint": ENDPOINT,
        "generated_at": iso(utc_now()),
        "runs": built["runs"],
        "coverage_hours": built["coverage_hours"],
        "items": built["items"],
        "items_missing": built["items_missing"],
        "columns": columns,
        "rows": [[record.get(column) for column in columns] for record in wanted],
    }
    body = json.dumps(document, separators=(",", ":")).encode()
    return gzip.compress(body, compresslevel=9, mtime=0), len(wanted)


def runs_into(started: dt.datetime, day: dt.date) -> bool:
    """Can a run that started at `started` hold rows dated `day`? It holds [started-48h, started]."""
    start = dt.datetime.combine(day, dt.time(), tzinfo=dt.timezone.utc)
    return started > start and started - dt.timedelta(hours=48) < start + dt.timedelta(days=1)


def publishable_days(runs: list[tuple[dt.datetime, str]], now: dt.datetime) -> list[str]:
    """Days no future run can add to, and that some run touched. Newest first.

    A run starting at t holds [t-48h, t], so it can add to day D only while t < D+3 00:00.
    D is final once a finished run started on or after D+2 00:00, or once D+3 has begun.
    """
    if not runs:
        return []
    finished = [started for started, path in runs if os.path.exists(os.path.join(path, "DONE"))]
    earliest = (runs[0][0] - dt.timedelta(days=2)).date()
    candidates = []
    day = now.date() - dt.timedelta(days=1)
    while day >= earliest:
        start = dt.datetime.combine(day, dt.time(), tzinfo=dt.timezone.utc)
        final = any(started >= start + dt.timedelta(days=2) for started in finished) \
            or now >= start + dt.timedelta(days=3)
        touched = any(runs_into(started, day) for started, _ in runs)
        if final and touched:
            candidates.append(str(day))
        day -= dt.timedelta(days=1)
    return candidates


# ── publishing ──────────────────────────────────────────────────────────────────────────────

def hourly_manifest_url(repo: str) -> str:
    return f"https://github.com/{repo}/releases/download/{MANIFEST_TAG}/{HOURLY_MANIFEST_NAME}"


def load_hourly_manifest(github: GitHub) -> dict:
    release = github.release_by_tag(MANIFEST_TAG)
    for asset in (release or {}).get("assets", []):
        if asset["name"] == HOURLY_MANIFEST_NAME:
            request = urllib.request.Request(
                asset["browser_download_url"],
                headers={"User-Agent": f"WSHistory/1.0 (+https://github.com/{github.repo})"})
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read())
    return {"schema": SCHEMA, "source": SOURCE, "days": []}


def write_hourly_manifest(github: GitHub, manifest: dict) -> None:
    manifest["schema"] = SCHEMA
    manifest["source"] = SOURCE
    manifest["endpoint"] = ENDPOINT
    manifest["updated_at"] = iso(utc_now())
    manifest["days"].sort(key=lambda entry: entry["day"], reverse=True)
    release = github.ensure_release(MANIFEST_TAG, "Manifest")
    github.upload_asset(release, HOURLY_MANIFEST_NAME, json.dumps(manifest, indent=1).encode(),
                        "application/json", replace=True)


def publish(args, github: GitHub | None) -> int:
    runs = list_runs(args.spool)
    now = utc_now()
    manifest = load_hourly_manifest(github) if github else {"days": []}
    have = {entry["day"] for entry in manifest["days"]}
    days = [day for day in publishable_days(runs, now) if day not in have]
    if args.day:
        days = [args.day] if args.day not in have else []
    elif args.dry_run and not days and runs:
        # A trial has no final day yet; preview yesterday so the sizes can be read off.
        days = [str(now.date() - dt.timedelta(days=1))]
        log(f"dry run: no final day yet, previewing {days[0]} (incomplete)")
    if not days:
        log("hourly: nothing to publish")
    for day in days:
        built = assemble_day(day, runs)
        if not built["records"]:
            log(f"{day}: no rows in the spool, skipping")
            continue
        entry = {"day": day, "items": built["items"], "items_missing": len(built["items_missing"]),
                 "coverage_hours": built["coverage_hours"], "files": {}}
        tag = f"hourly-{day[:7]}"
        release = None if args.dry_run else github.ensure_release(
            tag, f"Hourly statistics {day[:7]}",
            body=f"Hourly Warframe.Market statistics. Source: {SOURCE}. See docs/FORMAT.md.")
        for kind in FILES:
            payload, rows = encode_file(day, kind, built["records"], built)
            filename = f"wshh_{day}_{kind}.json.gz"
            if args.dry_run:
                os.makedirs(args.out, exist_ok=True)
                write_bytes_atomic(os.path.join(args.out, filename), payload)
                url = os.path.join(args.out, filename)
            else:
                # The day is not in the manifest, so no client has been told about this asset:
                # replacing a leftover from a crashed run is safe and keeps sha256 truthful.
                url = github.upload_asset(release, filename, payload, "application/gzip", replace=True)
            entry["files"][kind] = {"file": filename, "url": url, "bytes": len(payload),
                                    "sha256": hashlib.sha256(payload).hexdigest(), "rows": rows}
        closed, live = entry["files"]["closed"], entry["files"]["live"]
        log(f"{day}: {built['items']} items ({entry['items_missing']} missing), "
            f"{built['coverage_hours']} h; closed {closed['rows']:,} rows {closed['bytes'] / 1024:.0f} KiB, "
            f"live {live['rows']:,} rows {live['bytes'] / 1024:.0f} KiB"
            f"{' (dry run)' if args.dry_run else ''}")
        if not args.dry_run:
            manifest["days"].append(entry)
            write_hourly_manifest(github, manifest)  # after each day, so a crash loses one at most
    prune_spool(args.spool, now, args.keep_days, manifest if github else None)
    return 0


def prune_spool(spool: str, now: dt.datetime, keep_days: int, manifest: dict | None) -> None:
    """Remove runs that can no longer contribute to an unpublished day."""
    if manifest is None:
        return
    published = {entry["day"] for entry in manifest["days"]}
    for started, path in list_runs(spool):
        if now - started < dt.timedelta(days=keep_days):
            continue
        touched = {str((started - dt.timedelta(hours=48) + dt.timedelta(days=offset)).date())
                   for offset in range(3)}
        if touched <= published or now - started > dt.timedelta(days=keep_days * 3):
            shutil.rmtree(path, ignore_errors=True)
            log(f"spool: removed run {os.path.basename(path)}")


# ── entry point ─────────────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", help="owner/name (env: WSH_REPO)")
    parser.add_argument("--env-file", default=os.environ.get("WSH_ENV_FILE", DEFAULT_ENV_FILE))
    parser.add_argument("--spool", help=f"spool directory (env: WSH_SPOOL, default {DEFAULT_SPOOL})")
    parser.add_argument("--wfm-gate",
                        help=f"the Pi-wide WFM gate file (env: WSH_WFM_GATE, default {DEFAULT_WFM_GATE})")
    sub = parser.add_subparsers(dest="command", required=True)

    def publish_options(p):
        p.add_argument("--dry-run", action="store_true",
                       help="build the day files into --out instead of publishing them")
        p.add_argument("--out", default="./wshh-out", help="where --dry-run writes files")
        p.add_argument("--day", help="publish exactly this day (if final and not yet published)")
        p.add_argument("--keep-days", type=int, default=3, help="spool runs kept at least this long")

    p = sub.add_parser("collect", help="fetch every item's statistics, then publish finished days")
    p.add_argument("--delay", type=float, default=PI_WFM_INTERVAL,
                   help=f"seconds between requests (min {PI_WFM_INTERVAL}; the Pi-wide gate enforces it too)")
    p.add_argument("--max-items", type=int, default=0, help="trial: only the first N items")
    p.add_argument("--max-hours", type=float, default=5.0, help="stop fetching after this long")
    p.add_argument("--max-consecutive-failures", type=int, default=20)
    p.add_argument("--resume-hours", type=float, default=20.0,
                   help="an unfinished run younger than this is resumed instead of restarted")
    p.add_argument("--night", default="22-5",
                   help="UTC hours a fetch may start in, START-END (default 22-5 = 00:00-07:00 SAST)")
    p.add_argument("--anytime", action="store_true", help="ignore --night (trials, catch-up by hand)")
    publish_options(p)
    p = sub.add_parser("publish", help="publish finished days from the spool, no Warframe.Market calls")
    publish_options(p)

    args = parser.parse_args()
    load_env_file(args.env_file)
    args.repo = args.repo or os.environ.get("WSH_REPO")
    args.spool = args.spool or os.environ.get("WSH_SPOOL", DEFAULT_SPOOL)
    args.wfm_gate = args.wfm_gate or os.environ.get("WSH_WFM_GATE", DEFAULT_WFM_GATE)
    if not args.repo:
        print("error: --repo or WSH_REPO is required", file=sys.stderr)
        return 2
    if getattr(args, "delay", PI_WFM_INTERVAL) < PI_WFM_INTERVAL:
        print(f"error: --delay below {PI_WFM_INTERVAL} s is not allowed (the Pi shares its IP "
              "with a WarStonks user and the bot)", file=sys.stderr)
        return 2
    token = os.environ.get("WSH_TOKEN", "")
    if not token and not args.dry_run:
        print("error: WSH_TOKEN is required to publish (or pass --dry-run)", file=sys.stderr)
        return 2
    os.makedirs(os.path.join(args.spool, "runs"), exist_ok=True)

    if args.command == "collect" and not args.anytime and not args.max_items:
        start_hour, _, end_hour = args.night.partition("-")
        hour, start_hour, end_hour = utc_now().hour, int(start_hour), int(end_hour)
        at_night = start_hour <= hour or hour < end_hour if start_hour > end_hour \
            else start_hour <= hour < end_hour
        if not at_night and missed_a_night(args.spool, utc_now()):
            log(f"collect: {hour:02d}:00 UTC is outside the night window {args.night}, but the last "
                "finished run is over a day old; catching up now")
        elif not at_night:
            # `pm2 start` runs a job at once; a two-hour crawl in daytime would share the home IP
            # with a user's WarStonks session. Publishing from the spool is harmless, so do that.
            log(f"collect: {hour:02d}:00 UTC is outside the night window {args.night}; "
                "not fetching (use --anytime to force)")
            return publish(args, None if args.dry_run else GitHub(args.repo, token))

    try:
        if args.command == "collect":
            collect(args, args.repo)
            if args.max_items and not args.dry_run:
                log("trial run (--max-items): not publishing")
                return 0
        return publish(args, None if args.dry_run else GitHub(args.repo, token))
    except Fatal as error:
        log(f"FATAL: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
