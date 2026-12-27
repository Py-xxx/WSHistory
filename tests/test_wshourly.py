"""Offline tests for the hourly collector: day slicing, dedupe, finality, encoding.

No network. Responses are synthetic but shaped like Warframe.Market's real
`/v1/items/{slug}/statistics` payload (checked against live responses 2026-12-16).

Run: python3 -m unittest discover -s tests
"""

import datetime as dt
import gzip
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import wshourly  # noqa: E402

UTC = dt.timezone.utc


def stamp(day: str, hour: int) -> str:
    return f"{day}T{hour:02d}:00:00.000+00:00"


def closed_row(day, hour, median, volume=3, rank=None):
    row = {"datetime": stamp(day, hour), "volume": volume, "min_price": median - 1,
           "max_price": median + 1, "open_price": median, "closed_price": median,
           "avg_price": median, "wa_price": median, "median": median, "donch_top": median + 5,
           "donch_bot": median - 5, "id": f"rand{day}{hour}{median}"}
    if rank is not None:
        row["mod_rank"] = rank
    return row


def live_row(day, hour, order_type, median):
    return {"datetime": stamp(day, hour), "volume": 10, "min_price": median, "max_price": median + 9,
            "avg_price": median + 2, "wa_price": median + 1, "median": median, "moving_avg": median,
            "order_type": order_type, "id": f"live{day}{hour}{order_type}"}


def payload(closed48=(), live48=(), closed90=(), live90=()):
    return {"payload": {
        "statistics_closed": {"48hours": list(closed48), "90days": list(closed90)},
        "statistics_live": {"48hours": list(live48), "90days": list(live90)},
    }}


def make_run(spool, started: dt.datetime, responses: dict, done=True, items=None):
    path = os.path.join(spool, "runs", started.strftime(wshourly.RUN_FORMAT))
    os.makedirs(path, exist_ok=True)
    listed = items or [{"id": f"id_{slug}", "slug": slug} for slug in responses]
    with open(os.path.join(path, "items.json"), "w") as handle:
        json.dump(listed, handle)
    for slug, body in responses.items():
        with open(os.path.join(path, f"{slug}.json.gz"), "wb") as handle:
            handle.write(gzip.compress(json.dumps(body).encode()))
    if done:
        open(os.path.join(path, "DONE"), "w").close()
    return path


class ResponseRows(unittest.TestCase):
    def test_closed_rows_get_order_type_and_lose_the_random_id(self):
        body = payload(closed48=[closed_row("2026-12-15", 3, 40, rank=5)],
                       live48=[live_row("2026-12-15", 3, "buy", 35)])
        rows = list(wshourly.response_rows("item1", body["payload"]))
        self.assertEqual(len(rows), 2)
        closed = next(row for row in rows if row["order_type"] == "closed")
        self.assertNotIn("id", closed)
        self.assertEqual(closed["domain"], "48hours")
        self.assertEqual(closed["mod_rank"], 5)
        self.assertEqual(closed["median"], 40)
        live = next(row for row in rows if row["order_type"] == "buy")
        self.assertEqual(live["item_id"], "item1")


class AssembleDay(unittest.TestCase):
    def test_slices_to_the_day_and_a_later_run_wins(self):
        with tempfile.TemporaryDirectory() as spool:
            day = "2026-12-15"
            first = make_run(spool, dt.datetime(2026, 12, 16, 0, 30, tzinfo=UTC), {
                "a": payload(closed48=[closed_row("2026-12-14", 23, 10), closed_row(day, 1, 20),
                                       closed_row(day, 23, 21, volume=1)]),
            })
            second = make_run(spool, dt.datetime(2026, 12, 17, 0, 30, tzinfo=UTC), {
                # The 23:00 hour finished aggregating after the first run saw it.
                "a": payload(closed48=[closed_row(day, 23, 22, volume=4), closed_row("2026-12-16", 2, 30)],
                             closed90=[closed_row(day, 0, 19, volume=9)]),
            })
            built = wshourly.assemble_day(day, wshourly.list_runs(spool))
            self.assertEqual({os.path.basename(first), os.path.basename(second)}, set(built["runs"]))
            hours = {(row["domain"], row["datetime"][11:13]): row for row in built["records"]}
            self.assertEqual(set(hours), {("48hours", "01"), ("48hours", "23"), ("90days", "00")})
            self.assertEqual(hours[("48hours", "23")]["volume"], 4)
            self.assertEqual(built["coverage_hours"], 2)
            self.assertEqual(built["items"], 1)

    def test_items_without_a_response_are_listed_missing(self):
        with tempfile.TemporaryDirectory() as spool:
            make_run(spool, dt.datetime(2026, 12, 16, 0, 30, tzinfo=UTC),
                     {"a": payload(closed48=[closed_row("2026-12-15", 4, 10)])},
                     items=[{"id": "id_a", "slug": "a"}, {"id": "id_b", "slug": "b"}])
            built = wshourly.assemble_day("2026-12-15", wshourly.list_runs(spool))
            self.assertEqual(built["items_missing"], ["id_b"])


class Finality(unittest.TestCase):
    def runs(self, *starts, done=True):
        return [(start, f"/nonexistent/{index}") for index, start in enumerate(starts)]

    def test_run_window(self):
        day = dt.date(2026, 12, 15)
        self.assertTrue(wshourly.runs_into(dt.datetime(2026, 12, 16, 0, 30, tzinfo=UTC), day))
        self.assertTrue(wshourly.runs_into(dt.datetime(2026, 12, 17, 0, 30, tzinfo=UTC), day))
        self.assertFalse(wshourly.runs_into(dt.datetime(2026, 12, 18, 0, 30, tzinfo=UTC), day))
        self.assertFalse(wshourly.runs_into(dt.datetime(2026, 12, 15, 0, 0, tzinfo=UTC), day))

    def test_a_day_waits_for_the_overlapping_run(self):
        with tempfile.TemporaryDirectory() as spool:
            make_run(spool, dt.datetime(2026, 12, 16, 0, 30, tzinfo=UTC), {"a": payload()})
            runs = wshourly.list_runs(spool)
            now = dt.datetime(2026, 12, 16, 3, 0, tzinfo=UTC)
            # The 16th's run holds the 15th and part of the 14th. The 14th is final at once (a run
            # on D+2 has finished; nothing later reaches it); the 15th waits for the 17th's run.
            self.assertEqual(wshourly.publishable_days(runs, now), ["2026-12-14"])
            make_run(spool, dt.datetime(2026, 12, 17, 0, 30, tzinfo=UTC), {"a": payload()})
            runs = wshourly.list_runs(spool)
            now = dt.datetime(2026, 12, 17, 3, 0, tzinfo=UTC)
            self.assertEqual(wshourly.publishable_days(runs, now), ["2026-12-15", "2026-12-14"])

    def test_an_unfinished_run_does_not_make_a_day_final(self):
        with tempfile.TemporaryDirectory() as spool:
            make_run(spool, dt.datetime(2026, 12, 16, 0, 30, tzinfo=UTC), {"a": payload()})
            make_run(spool, dt.datetime(2026, 12, 17, 0, 30, tzinfo=UTC), {"a": payload()}, done=False)
            runs = wshourly.list_runs(spool)
            now = dt.datetime(2026, 12, 17, 3, 0, tzinfo=UTC)
            self.assertEqual(wshourly.publishable_days(runs, now), ["2026-12-14"])
            # Once D+3 begins nothing can add to the 15th, so it goes out as it is.
            later = dt.datetime(2026, 12, 18, 0, 1, tzinfo=UTC)
            self.assertIn("2026-12-15", wshourly.publishable_days(runs, later))


class Encoding(unittest.TestCase):
    def built(self, records):
        return {"records": records, "items": 1, "items_missing": [], "coverage_hours": 1, "runs": ["r"]}

    def test_files_split_by_kind_with_authoritative_columns(self):
        records = [
            dict(item_id="i", domain="48hours", order_type="closed", datetime=stamp("2026-12-15", 1), median=5),
            dict(item_id="i", domain="48hours", order_type="buy", datetime=stamp("2026-12-15", 1), median=4),
            dict(item_id="i", domain="48hours", order_type="sell", datetime=stamp("2026-12-15", 1), median=6,
                 brand_new_field=1),
        ]
        closed, closed_rows = wshourly.encode_file("2026-12-15", "closed", records, self.built(records))
        live, live_rows = wshourly.encode_file("2026-12-15", "live", records, self.built(records))
        self.assertEqual((closed_rows, live_rows), (1, 2))
        document = json.loads(gzip.decompress(live))
        self.assertEqual(document["schema"], 1)
        self.assertEqual(document["source"], "warframe.market")
        self.assertEqual(document["columns"][: len(wshourly.COLUMNS)], wshourly.COLUMNS)
        self.assertEqual(document["columns"][-1], "brand_new_field")
        median = document["columns"].index("median")
        self.assertEqual([row[median] for row in document["rows"]], [4, 6])
        self.assertEqual(json.loads(gzip.decompress(closed))["kind"], "closed")


class Gate(unittest.TestCase):
    """The Pi-wide gate: calls from separate processes are spaced, and a back-off holds them."""

    def test_calls_from_two_processes_are_spaced_by_the_interval(self):
        import multiprocessing
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "wfm-gate")
            log_path = os.path.join(folder, "sent")
            workers = [multiprocessing.Process(target=_gate_worker, args=(path, log_path, 3))
                       for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(10)
            with open(log_path) as handle:
                stamps = sorted(float(line) for line in handle)
            self.assertEqual(len(stamps), 6)
            gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
            self.assertGreaterEqual(min(gaps), 0.2 - 0.01, gaps)
            with open(path) as handle:
                self.assertAlmostEqual(float(handle.read()), stamps[-1], delta=0.01)

    def test_a_back_off_holds_the_next_call(self):
        with tempfile.TemporaryDirectory() as folder:
            gate = wshourly.WfmGate(os.path.join(folder, "wfm-gate"), interval=0.1)
            gate.call(lambda: None)
            gate.back_off(0.5)
            started = time.time()
            gate.call(lambda: None)
            self.assertGreaterEqual(time.time() - started, 0.4)

    def test_a_stamp_far_in_the_future_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "wfm-gate")
            with open(path, "w") as handle:
                handle.write(f"{time.time() + 86400}\n")
            started = time.time()
            wshourly.WfmGate(path, interval=0.1).call(lambda: None)
            self.assertLess(time.time() - started, 0.5)

    def test_a_request_waiting_on_the_lock_gets_the_next_turn(self):
        """The bot's user commands block on the lock straight away; the collector waits unlocked
        until just before its turn, so the waiting request is never pushed back a turn."""
        import fcntl
        import multiprocessing
        interval = 0.4
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "wfm-gate")
            log_path = os.path.join(folder, "sent")
            open(log_path, "w").close()
            worker = multiprocessing.Process(target=_gate_worker, args=(path, log_path, 6, interval))
            worker.start()
            try:
                # Right after one of the collector's sends, as the bot would most often arrive.
                deadline = time.time() + 5
                while time.time() < deadline:
                    with open(log_path) as handle:
                        if len(handle.read().split()) >= 2:
                            break
                    time.sleep(0.005)
                waiting_since = time.time()
                descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
                fcntl.flock(descriptor, fcntl.LOCK_EX)  # what the bot's helper does
                try:
                    last = float(os.read(descriptor, 64).decode().strip() or 0)
                    time.sleep(max(0.0, last + interval - time.time()))
                    sent_at = time.time()
                    os.ftruncate(descriptor, 0)
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    os.write(descriptor, f"{sent_at:.3f}\n".encode())
                finally:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                    os.close(descriptor)
            finally:
                worker.join(15)
            self.assertLess(sent_at - waiting_since, interval + 0.15, "the bot took the next turn")
            with open(log_path) as handle:
                stamps = sorted([float(line) for line in handle] + [sent_at])
            gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
            self.assertGreaterEqual(min(gaps), interval - 0.01, gaps)

    def test_the_run_lock_is_held_for_a_run_and_a_second_run_is_refused(self):
        import fcntl
        with tempfile.TemporaryDirectory() as folder:
            gate = wshourly.WfmGate(os.path.join(folder, "wfm-gate"), interval=0.1)

            def held() -> bool:
                descriptor = os.open(gate.path + ".collector", os.O_RDONLY)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    return False
                except BlockingIOError:
                    return True
                finally:
                    os.close(descriptor)

            with gate.collector_running():
                self.assertTrue(held())
                with self.assertRaises(wshourly.Fatal):
                    with wshourly.WfmGate(gate.path).collector_running():
                        pass
            self.assertFalse(held())

    def test_collect_runs_under_the_run_lock(self):
        import fcntl
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "wfm-gate")
            seen = {}

            def fake_collect(args, repo, gate):
                descriptor = os.open(path + ".collector", os.O_RDONLY)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    seen["held"] = False
                except BlockingIOError:
                    seen["held"] = True
                finally:
                    os.close(descriptor)
                return "run"

            original = wshourly._collect
            wshourly._collect = fake_collect
            try:
                args = type("Args", (), {"wfm_gate": path})()
                self.assertEqual(wshourly.collect(args, "owner/repo"), "run")
            finally:
                wshourly._collect = original
            self.assertTrue(seen["held"])


class CatchUp(unittest.TestCase):
    """The 2026-12-21 outage: power back in daytime, and that night's run cut short."""

    NOW = dt.datetime(2026, 12, 23, 6, 8, tzinfo=UTC)

    def main_in_daytime(self, spool, now):
        """Runs `collect` at `now` with the fetch and the publish stubbed; returns what ran."""
        ran = []
        saved = (wshourly.collect, wshourly.publish, wshourly.utc_now, sys.argv)
        wshourly.collect = lambda *a: ran.append("collect")
        wshourly.publish = lambda *a: ran.append("publish") or 0
        wshourly.utc_now = lambda: now
        sys.argv = ["wshourly.py", "--repo", "o/r", "--env-file", "/nonexistent", "--spool", spool,
                    "collect", "--dry-run"]
        try:
            self.assertEqual(wshourly.main(), 0)
        finally:
            wshourly.collect, wshourly.publish, wshourly.utc_now, sys.argv = saved
        return ran

    def test_an_outage_is_caught_up_in_daytime(self):
        with tempfile.TemporaryDirectory() as spool:
            make_run(spool, dt.datetime(2026, 12, 20, 0, 30, tzinfo=UTC), {"a": payload()})
            make_run(spool, dt.datetime(2026, 12, 21, 0, 30, tzinfo=UTC), {}, done=False)
            self.assertEqual(self.main_in_daytime(spool, self.NOW), ["collect", "publish"])

    def test_a_normal_daytime_start_only_publishes(self):
        with tempfile.TemporaryDirectory() as spool:
            make_run(spool, dt.datetime(2026, 12, 23, 0, 30, tzinfo=UTC), {"a": payload()})
            for hour in (6, 21):
                self.assertEqual(self.main_in_daytime(spool, self.NOW.replace(hour=hour)), ["publish"])

    def test_a_first_install_waits_for_the_night(self):
        with tempfile.TemporaryDirectory() as spool:
            self.assertFalse(wshourly.missed_a_night(spool, self.NOW))

    def test_a_response_cut_short_is_fetched_again(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "a.json.gz")
            whole = gzip.compress(b'{"payload": {}}')
            self.assertFalse(wshourly.is_fetched(path))
            for broken in (b"", whole[:-6], b"\0" * 40, gzip.compress(b"")):
                with open(path, "wb") as handle:
                    handle.write(broken)
                self.assertFalse(wshourly.is_fetched(path), broken)
            wshourly.write_bytes_atomic(path, whole)
            self.assertTrue(wshourly.is_fetched(path))


def _gate_worker(path, log_path, count, interval=0.2):
    gate = wshourly.WfmGate(path, interval=interval)
    for _ in range(count):
        def send():
            with open(log_path, "a") as handle:
                handle.write(f"{time.time()}\n")
        gate.call(send)


if __name__ == "__main__":
    unittest.main()
