"""Offline tests for the daily publisher: the manifest always describes the file being served.

No network: GitHub and the asset download are faked.
Run: python3 -m unittest discover -s tests
"""

import contextlib
import gzip
import hashlib
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import wshistory  # noqa: E402

DAY = "2026-12-18"
FILE = f"wsh_{DAY}.json.gz"
RAW = json.dumps({"Wisp Prime Set": [
    {"item_id": "a", "order_type": wshistory.KEEP_ORDER_TYPES[0], "datetime": f"{DAY}T00:00:00.000+00:00"},
]}).encode()


class FakeGitHub(wshistory.GitHub):
    """Keeps the served files in memory; `_call` is the only way the publisher writes."""

    def __init__(self):
        super().__init__("o/r", "token")
        self.files, self.uploads, self.deletes = {}, 0, 0

    def ensure_release(self, tag, name, body=None):
        return {"upload_url": "https://up/assets{?name}",
                "assets": [{"id": f, "name": f, "browser_download_url": f"https://dl/{f}"} for f in self.files]}

    def _call(self, method, url, *, data=None, content_type=None, timeout=120):
        if method == "DELETE":
            self.deletes += 1
            del self.files[url.rsplit("/", 1)[1]]
            return None
        name = url.split("name=")[1]
        if name in self.files:
            raise wshistory.Fatal("HTTP 422 already_exists")
        self.files[name] = data
        self.uploads += 1
        return {"browser_download_url": f"https://dl/{name}"}

    def open(self, request, timeout=0):
        served = self.files[request.full_url.rsplit("/", 1)[1]]
        if isinstance(served, Exception):
            raise served
        return contextlib.closing(io.BytesIO(served))


class PublishDay(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        clock = iter(["2026-12-19T03:05:17Z", "2026-12-19T03:07:04Z", "2026-12-19T03:09:00Z"])
        real = wshistory.transform

        def transform(raw, day, repo):  # each run stamps its own time, as in production
            document = json.loads(gzip.decompress(real(raw, day, repo)[0]))
            document["generated_at"] = next(clock)
            return gzip.compress(json.dumps(document).encode(), mtime=0), len(document["rows"])

        for target, value in (("fetch_upstream", lambda *a, **k: RAW), ("transform", transform), ("log", lambda *_: None)):
            patcher = mock.patch.object(wshistory, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("urllib.request.urlopen", self.github.open)
        patcher.start()
        self.addCleanup(patcher.stop)

    def publish(self):
        manifest = {"days": []}  # what a stale manifest looks like to the run
        self.assertTrue(wshistory.publish_day(self.github, manifest, DAY))
        return manifest["days"][0]

    def assert_describes_served_file(self, entry):
        served = self.github.files[FILE]
        self.assertEqual(entry["sha256"], hashlib.sha256(served).hexdigest())
        self.assertEqual(entry["bytes"], len(served))
        self.assertEqual(entry["rows"], 1)
        self.assertEqual(entry["url"], f"https://dl/{FILE}")

    def test_second_run_with_a_stale_manifest_keeps_the_file_and_its_checksum(self):
        first = self.publish()
        second = self.publish()
        self.assertEqual(second, first)
        self.assertEqual((self.github.uploads, self.github.deletes), (1, 0))
        self.assert_describes_served_file(second)

    def test_a_damaged_published_file_is_replaced(self):
        good = self.publish()
        for broken in (b"not gzip", self.github.files[FILE][:40], gzip.compress(b'{"schema":1}')):
            self.github.files[FILE] = broken
            with self.subTest(broken=broken[:8]), mock.patch.object(
                    wshistory, "transform", lambda *a: (gzip.compress(b"{}"), 1)):
                self.assert_describes_served_file(self.publish())
        self.assertTrue(good)

    def test_a_failed_read_stops_the_run_instead_of_guessing(self):
        self.publish()
        self.github.files[FILE] = urllib.error.URLError("down")
        manifest = {"days": []}
        with self.assertRaises(wshistory.Fatal):
            wshistory.publish_day(self.github, manifest, DAY)
        self.assertEqual(manifest["days"], [])


if __name__ == "__main__":
    unittest.main()
