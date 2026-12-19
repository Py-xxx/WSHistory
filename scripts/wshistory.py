#!/usr/bin/env python3
"""Fetch one day of relics.run price history, compress it, publish it to GitHub Releases.

Runs unattended on a Raspberry Pi, once a day, for years. That shapes every decision here:

* **Standard library only.** No pip, no virtualenv, no dependency that can break during an
  unattended OS upgrade eighteen months from now.
* **Idempotent.** Re-running for a day already published is a no-op, not a duplicate. Safe to
  invoke from cron, a retry timer, and by hand on the same day.
* **Fails loudly, never partially.** A day is either fully published and in the manifest, or
  absent. There is no state where the manifest advertises a file that is not there.

See `docs/FORMAT.md` for the published contract. This script is the only writer of it.

Usage:
    wshistory.py publish            # yesterday (UTC), the normal cron invocation
    wshistory.py publish --day 2026-08-16
    wshistory.py backfill --days 30 # one-time, at setup
    wshistory.py check              # is today's upstream file out yet? (for alerting)
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zlib

SCHEMA = 1
SOURCE = "relics.run"
UPSTREAM = "https://relics.run/history/price_history_{day}.json"

# Excluded on purpose — see FORMAT.md. An asking price is what a seller hopes for.
KEEP_ORDER_TYPES = ("closed", "buy")

# Position is the contract. Append only; never reorder, never remove without bumping SCHEMA.
COLUMNS = [
    "item_id", "mod_rank", "subtype", "amber_stars", "cyan_stars", "order_type",
    "volume", "min_price", "max_price", "open_price", "closed_price",
    "avg_price", "wa_price", "median", "moving_avg", "donch_top", "donch_bot",
]

MANIFEST_TAG = "manifest"
MANIFEST_NAME = "manifest.json"
HOURLY_MANIFEST_URL = "https://github.com/{repo}/releases/download/manifest/hourly-manifest.json"

# Identifies us to relics.run so the operator can see who is calling and reach us. Being
# anonymous is what gets a polite integration blocked.
USER_AGENT = (
    "WSHistory/1.0 (+https://github.com/{repo}) "
    "one-request-per-day re-publisher; contact via repo issues"
)


class Fatal(Exception):
    """Anything that should stop the run without publishing a partial day."""


def log(message: str) -> None:
    print(f"[{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}] {message}", flush=True)


# ── upstream ────────────────────────────────────────────────────────────────────────────────

def fetch_upstream(day: str, repo: str, timeout: int = 120) -> bytes | None:
    """One day's raw JSON, or None when upstream has not published it yet.

    A 404 is the *expected* state for today and for yesterday before ~03:00 UTC — relics.run
    publishes a day early the following morning. Treating it as an error would turn the normal
    case into noise and, worse, into a retry storm.
    """
    url = UPSTREAM.format(day=day)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT.format(repo=repo)})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise Fatal(f"upstream returned HTTP {error.code} for {day}") from error
    except urllib.error.URLError as error:
        raise Fatal(f"upstream unreachable for {day}: {error.reason}") from error


def transform(raw: bytes, day: str, repo: str) -> tuple[bytes, int]:
    """Raw upstream JSON -> the gzipped payload we publish. Returns (bytes, row count).

    Deliberately does no modelling: fields are carried through verbatim, including nulls.
    This project transports and compresses; deriving anything belongs in WarStonks, where the
    catalogue is.
    """
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as error:
        raise Fatal(f"upstream JSON for {day} did not parse: {error}") from error
    if not isinstance(parsed, dict) or not parsed:
        raise Fatal(f"upstream payload for {day} is not a non-empty object")

    rows: list[list] = []
    seen_days: set[str] = set()
    for records in parsed.values():
        if not isinstance(records, list):
            continue
        for record in records:
            if record.get("order_type") not in KEEP_ORDER_TYPES:
                continue
            item_id = record.get("item_id")
            if not item_id:
                # Without an id the row cannot be joined to anything downstream.
                continue
            stamp = record.get("datetime")
            if isinstance(stamp, str):
                seen_days.add(stamp[:10])
            rows.append([record.get(column) for column in COLUMNS])

    if not rows:
        raise Fatal(f"no {'/'.join(KEEP_ORDER_TYPES)} rows found for {day} — refusing to publish an empty day")

    # Upstream names the file by day; assert the contents agree, so a mislabelled or shifted
    # archive is caught here rather than silently landing under the wrong date forever.
    if seen_days and seen_days != {day}:
        raise Fatal(f"{day}: payload contains dates {sorted(seen_days)} — refusing to publish")

    document = {
        "schema": SCHEMA,
        "day": day,
        "source": SOURCE,
        "generated_at": f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "columns": COLUMNS,
        "rows": rows,
    }
    body = json.dumps(document, separators=(",", ":")).encode()
    # mtime=0 so the same input always produces byte-identical output; makes re-runs verifiable.
    payload = gzip.compress(body, compresslevel=9, mtime=0)
    return payload, len(rows)


# ── github ──────────────────────────────────────────────────────────────────────────────────

class GitHub:
    """The slice of the GitHub REST API this needs, over urllib."""

    def __init__(self, repo: str, token: str) -> None:
        self.repo = repo
        self.token = token

    def _call(self, method: str, url: str, *, data: bytes | None = None,
              content_type: str | None = None, timeout: int = 120):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"WSHistory/1.0 (+https://github.com/{self.repo})",
        }
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        # One retry on 5xx/network: a Pi on domestic broadband will hit transient failures, and
        # losing a day to a blip is worse than one extra call.
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    raw = response.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as error:
                if error.code >= 500 and attempt == 1:
                    time.sleep(5)
                    continue
                raise Fatal(f"GitHub {method} {url} -> HTTP {error.code}: "
                            f"{error.read()[:300].decode('utf-8', 'replace')}") from error
            except urllib.error.URLError as error:
                if attempt == 1:
                    time.sleep(5)
                    continue
                raise Fatal(f"GitHub unreachable: {error.reason}") from error

    def release_by_tag(self, tag: str):
        try:
            return self._call("GET", f"https://api.github.com/repos/{self.repo}/releases/tags/{tag}")
        except Fatal as error:
            if "HTTP 404" in str(error):
                return None
            raise

    def ensure_release(self, tag: str, name: str, body: str | None = None) -> dict:
        existing = self.release_by_tag(tag)
        if existing:
            return existing
        log(f"creating release {tag}")
        return self._call(
            "POST", f"https://api.github.com/repos/{self.repo}/releases",
            data=json.dumps({"tag_name": tag, "name": name,
                             "body": body or f"Daily price history. Source: {SOURCE}. See docs/FORMAT.md."}).encode(),
            content_type="application/json",
        )

    def upload_asset(self, release: dict, filename: str, payload: bytes,
                     content_type: str, *, replace: bool) -> str:
        for asset in release.get("assets", []):
            if asset["name"] == filename:
                if not replace:
                    return asset["browser_download_url"]
                self._call("DELETE", f"https://api.github.com/repos/{self.repo}/releases/assets/{asset['id']}")
                break
        upload_url = release["upload_url"].split("{")[0]
        created = self._call("POST", f"{upload_url}?name={filename}",
                             data=payload, content_type=content_type)
        return created["browser_download_url"]


def published_asset(release: dict, filename: str, day: str, repo: str) -> tuple[bytes, int] | None:
    """The day file already on the release, as (bytes, row count); None when absent or unusable.

    A day file is never replaced once it is good: its bytes are what the manifest's sha256 must
    describe. This matters when the manifest we read was stale (a second run minutes after the
    first gets a cached copy): the file is there, and a fresh transform has another generated_at.
    """
    asset = next((a for a in release.get("assets", []) if a["name"] == filename), None)
    if asset is None:
        return None
    request = urllib.request.Request(
        asset["browser_download_url"], headers={"User-Agent": f"WSHistory/1.0 (+https://github.com/{repo})"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = response.read()
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise Fatal(f"{filename}: could not read the published file, HTTP {error.code}") from error
        return None
    except urllib.error.URLError as error:
        raise Fatal(f"{filename}: could not read the published file: {error.reason}") from error
    try:
        body = json.loads(gzip.decompress(payload))
        if body["schema"] == SCHEMA and body["day"] == day and body["rows"]:
            return payload, len(body["rows"])
    except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError):
        pass
    log(f"{filename}: the published file is damaged, replacing it")
    return None


# ── manifest ────────────────────────────────────────────────────────────────────────────────

def load_manifest(github: GitHub) -> dict:
    release = github.release_by_tag(MANIFEST_TAG)
    for asset in (release or {}).get("assets", []):
        if asset["name"] == MANIFEST_NAME:
            request = urllib.request.Request(
                asset["browser_download_url"],
                headers={"User-Agent": f"WSHistory/1.0 (+https://github.com/{github.repo})"},
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read())
    return {"schema": SCHEMA, "source": SOURCE, "days": []}


def write_manifest(github: GitHub, manifest: dict) -> None:
    manifest["schema"] = SCHEMA
    manifest["source"] = SOURCE
    manifest["updated_at"] = f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
    # Optional pointer to the second dataset (FORMAT.md, "Hourly dataset"). An added top-level key,
    # so the schema stays 1 and builds that predate it ignore it. Only this process writes this
    # file; the hourly job writes its own manifest, so the two never race.
    manifest["datasets"] = {"hourly": HOURLY_MANIFEST_URL.format(repo=github.repo)}
    # Newest first, so a client wanting the last N days reads a prefix and stops.
    manifest["days"].sort(key=lambda entry: entry["day"], reverse=True)
    release = github.ensure_release(MANIFEST_TAG, "Manifest")
    github.upload_asset(release, MANIFEST_NAME,
                        json.dumps(manifest, indent=1).encode(),
                        "application/json", replace=True)


# ── commands ────────────────────────────────────────────────────────────────────────────────

def publish_day(github: GitHub, manifest: dict, day: str) -> bool:
    """Publish one day. Returns False when there is nothing to do."""
    if any(entry["day"] == day for entry in manifest["days"]):
        log(f"{day}: already published, skipping")
        return False

    raw = fetch_upstream(day, github.repo)
    if raw is None:
        log(f"{day}: not published upstream yet")
        return False

    filename = f"wsh_{day}.json.gz"
    tag = f"data-{day[:7]}"

    # Asset first, manifest second, always. The manifest is the index clients trust, so it must
    # never advertise a file that is not there; the reverse (an asset not yet indexed) is
    # harmless and self-corrects on the next run.
    release = github.ensure_release(tag, f"Price history {day[:7]}")
    existing = published_asset(release, filename, day, github.repo)
    if existing:
        payload, row_count = existing
        url = next(a["browser_download_url"] for a in release["assets"] if a["name"] == filename)
        log(f"{day}: file already published, indexing it as it is")
    else:
        payload, row_count = transform(raw, day, github.repo)
        url = github.upload_asset(release, filename, payload, "application/gzip", replace=True)

    manifest["days"].append({
        "day": day,
        "file": filename,
        "url": url,
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "rows": row_count,
    })
    log(f"{day}: published {row_count:,} rows, {len(payload)/1024:.0f} KiB "
        f"({len(raw)/len(payload):.0f}x smaller than upstream)")
    return True


def command_publish(args, github: GitHub) -> int:
    """Publish any day missing from the recent window — not just yesterday.

    Self-healing on purpose. The scheduler cannot be relied on to have run: pm2 has no
    equivalent of systemd's `Persistent=true`, so a Pi that is off at the scheduled time simply
    misses that firing with no catch-up. If this only ever published yesterday, a box off for
    two days would lose those days for good.

    Walking a small window instead means correctness does not depend on the scheduler at all —
    any missed day is picked up by the next run that happens to fire, whatever the cause.
    """
    manifest = load_manifest(github)

    if args.day:
        if publish_day(github, manifest, args.day):
            write_manifest(github, manifest)
        return 0

    today = dt.datetime.now(dt.timezone.utc).date()
    have = {entry["day"] for entry in manifest["days"]}
    # Newest first, so the most useful day lands even if a later fetch fails.
    missing = [
        str(today - dt.timedelta(days=offset))
        for offset in range(1, args.window + 1)
        if str(today - dt.timedelta(days=offset)) not in have
    ]
    if not missing:
        log("nothing to do — window is complete")
        return 0

    published = 0
    for index, day in enumerate(missing):
        if index:
            time.sleep(args.delay)  # unhurried against a free host when filling a gap
        if publish_day(github, manifest, day):
            write_manifest(github, manifest)  # after each, so a crash loses at most one
            published += 1

    if published:
        log(f"published {published} day(s)")
    # Publishing nothing is not a failure: most runs fire before upstream is ready.
    return 0


def command_backfill(args, github: GitHub) -> int:
    manifest = load_manifest(github)
    today = dt.datetime.now(dt.timezone.utc).date()
    published = 0
    # Newest first: if the run is interrupted, what survives is the most useful window.
    for offset in range(1, args.days + 1):
        day = f"{today - dt.timedelta(days=offset)}"
        try:
            if publish_day(github, manifest, day):
                published += 1
                write_manifest(github, manifest)   # after each day, so a crash loses one at most
                time.sleep(args.delay)             # deliberately unhurried against a free host
        except Fatal as error:
            log(f"{day}: FAILED — {error}")
    log(f"backfill complete: {published} day(s) published")
    return 0


def command_check(args, github: GitHub) -> int:
    """Is upstream late? Exit 1 when it is, so cron/systemd can alert.

    'Late' means yesterday's file still is not up well past the usual ~03:00 UTC publish.
    """
    day = args.day or f"{dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)}"
    url = UPSTREAM.format(day=day)
    request = urllib.request.Request(
        url, method="HEAD", headers={"User-Agent": USER_AGENT.format(repo=github.repo)})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            log(f"{day}: upstream present ({response.headers.get('Content-Length')} bytes)")
            return 0
    except urllib.error.HTTPError as error:
        if error.code == 404:
            log(f"{day}: UPSTREAM LATE — not published yet")
            return 1
        log(f"{day}: upstream HTTP {error.code}")
        return 1
    except urllib.error.URLError as error:
        log(f"{day}: upstream unreachable — {error.reason}")
        return 1


DEFAULT_ENV_FILE = "/etc/wshistory.env"


def load_env_file(path: str) -> None:
    """Read `KEY=VALUE` lines into the environment, without overriding what is already set.

    Exists so the token never has to live in `ecosystem.config.js` — that file is committed,
    and pm2 also bakes the environment into `~/.pm2/dump.pm2` on `pm2 save`, which would put a
    credential in a second place that is easy to forget about. Reading it at runtime from a
    root-only file keeps it in exactly one location, and rotating it means editing that file
    rather than restarting with a fresh environment.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except FileNotFoundError:
        return
    except OSError as error:
        log(f"warning: could not read {path}: {error}")
        return

    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        # Real environment wins, so an operator can override for a one-off run.
        if key and key not in os.environ:
            os.environ[key] = value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", help="owner/name (env: WSH_REPO)")
    parser.add_argument("--env-file", default=os.environ.get("WSH_ENV_FILE", DEFAULT_ENV_FILE),
                        help=f"KEY=VALUE file read if the environment is unset (default: {DEFAULT_ENV_FILE})")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("publish")
    p.add_argument("--day", help="publish exactly this day instead of filling the window")
    p.add_argument("--window", type=int, default=7,
                   help="how many days back to fill in when a run was missed (default: 7)")
    p.add_argument("--delay", type=float, default=3.0, help="seconds between upstream fetches")
    p.set_defaults(fn=command_publish)
    p = sub.add_parser("backfill")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--delay", type=float, default=3.0, help="seconds between upstream fetches")
    p.set_defaults(fn=command_backfill)
    p = sub.add_parser("check"); p.add_argument("--day"); p.set_defaults(fn=command_check)

    args = parser.parse_args()
    load_env_file(args.env_file)
    args.repo = args.repo or os.environ.get("WSH_REPO")
    if not args.repo:
        print(f"error: --repo, WSH_REPO, or WSH_REPO in {args.env_file} is required",
              file=sys.stderr)
        return 2
    token = os.environ.get("WSH_TOKEN", "")
    if not token and args.command != "check":
        print("error: WSH_TOKEN is required to publish", file=sys.stderr)
        return 2

    try:
        return args.fn(args, GitHub(args.repo, token))
    except Fatal as error:
        log(f"FATAL: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
