import hashlib
import io
import os
import unittest
from datetime import datetime, timedelta
from email.message import Message
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, ProxyHandler, build_opener
from urllib.response import addinfourl

spec = spec_from_file_location("rotation", Path(__file__).with_name("rotate-signed-feed.py"))
rotation = module_from_spec(spec)
spec.loader.exec_module(rotation)


class Response(io.BytesIO):
    def __init__(self, data, url, status=200):
        super().__init__(data)
        self.url = url
        self.status = status


class RotationTest(unittest.TestCase):
    def setUp(self):
        self.sets = {
            phase: tuple(f"{phase}/{name}".encode() for name in rotation.NAMES)
            for phase in rotation.ORDER
        }
        pins = {phase: tuple((len(data), hashlib.sha256(data).hexdigest()) for data in files)
                for phase, files in self.sets.items()}
        self.public = self.sets["C3To026"]
        self.replies = None
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "github-output"
        for mock in (
            patch.object(rotation, "PINS", pins),
            patch.object(rotation, "public_open", side_effect=self.href),
            patch.object(rotation, "git_file", side_effect=self.git_file),
            patch.object(rotation, "sleep"),
            patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.output)}),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def href(self, request, timeout):
        self.assertEqual(timeout, 15)
        self.assertEqual(request.get_header("Cache-control"), "no-cache")
        self.assertTrue(request.full_url.startswith(rotation.ORIGIN))
        name = request.full_url.removeprefix(rotation.ORIGIN)
        index = rotation.NAMES.index(name)
        if self.replies is not None:
            return self.replies(request, index)
        return Response(self.public[index], request.full_url)

    def git_file(self, commit, name):
        if commit == "HEAD":
            self.assertIn(name, ("index.html", "README.md"))
            return b"synthetic site"
        phase = next(phase for phase, expected in rotation.COMMITS.items() if expected == commit)
        return self.sets[phase][rotation.NAMES.index(name)]

    def build(self, name, now):
        self.output.unlink(missing_ok=True)
        destination = self.root / name
        rotation.build(destination, now)
        fields = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        self.assertEqual(
            tuple((destination / name).read_bytes() for name in rotation.NAMES),
            self.sets[fields["phase"]],
        )
        return fields

    def test_missed_cron_moves_one_phase_per_successful_deployment(self):
        runs = ("2026-12-23T15:43:30+00:00", "2026-12-23T21:16:44+00:00", "2026-12-24T01:51:08+00:00")
        for index, (at, expected) in enumerate(zip(runs, rotation.ORDER, strict=True)):
            now = datetime.fromisoformat(at)
            previous = rotation.identify_public_phase()
            fields = self.build(f"run{index}", now)
            self.assertEqual(fields, {"phase": expected, "previous": previous, "finished": "false"})
            rotation.guard(previous, expected, lambda: now)
            self.public = self.sets[expected]
            rotation.verify(expected)

    def test_failed_publish_retries_same_next_phase(self):
        self.public = self.sets["WToBridge"]
        for index in (1, 10):
            now = rotation.START + timedelta(hours=index)
            self.assertEqual(self.build(f"retry{index}", now)["phase"], "BridgeTo026")

    def test_mixed_or_unknown_stops_before_building_artifact(self):
        for index, public in enumerate((
            (self.sets["WToBridge"][0], *self.sets["BridgeTo026"][1:]),
            (b"unknown", *self.sets["C3To026"][1:]),
        )):
            self.public = public
            destination = self.root / f"unknown{index}"
            with self.assertRaisesRegex(ValueError, "Unknown or mixed"):
                rotation.build(destination, rotation.START)
            self.assertFalse(destination.exists())
        rotation.git_file.assert_not_called()

    def test_timeout_stops_selection_and_readback_is_bounded(self):
        def timeout(request, index):
            raise TimeoutError("synthetic")
        self.replies = timeout
        with self.assertRaises(TimeoutError):
            rotation.build(self.root / "timeout", rotation.START)
        with self.assertRaises(TimeoutError):
            rotation.verify("WToBridge")
        self.assertEqual(rotation.sleep.call_count, 14)
        self.assertFalse((self.root / "timeout").exists())
        rotation.git_file.assert_not_called()

    def test_redirect_is_not_followed(self):
        requested = []

        class Redirect(HTTPSHandler):
            def https_open(self, request):
                requested.append(request.full_url)
                if len(requested) > 1:
                    raise AssertionError("unexpected second request")
                headers = Message()
                headers["Location"] = "https://redirect.invalid/unexpected"
                response = addinfourl(io.BytesIO(b""), headers, request.full_url, 302)
                response.msg = "Found"
                return response

        opener = build_opener(ProxyHandler({}), rotation.NoPublicRedirect(), Redirect())
        with patch.object(rotation, "public_open", opener.open), self.assertRaises(HTTPError) as error:
            rotation.identify_public_phase()
        self.assertEqual(error.exception.code, 302)
        self.assertTrue(error.exception.fp.closed)
        self.assertEqual(requested, [rotation.ORIGIN + rotation.NAMES[0]])

    def test_non_200_or_unexpected_response_url_refused(self):
        for url, status in ((rotation.ORIGIN + "foreign", 200), (None, 404)):
            self.replies = lambda request, index: Response(self.public[index], url or request.full_url, status)
            with self.assertRaisesRegex(ValueError, "Unexpected public response"):
                rotation.identify_public_phase()

    def test_predeploy_guard_refuses_state_drift_and_crossing_expiry(self):
        rotation.guard("C3To026", "WToBridge", lambda: rotation.START)
        with self.assertRaisesRegex(ValueError, "changed before deployment"):
            rotation.guard("C3To026", "BridgeTo026", lambda: rotation.START)
        self.public = self.sets["BridgeTo026"]
        with self.assertRaisesRegex(ValueError, "changed before deployment"):
            rotation.guard("C3To026", "WToBridge", lambda: rotation.START)
        with self.assertRaisesRegex(ValueError, "expired before deployment"):
            rotation.guard("C3To026", "WToBridge", lambda: rotation.END)

    def test_predeploy_guard_checks_clock_after_readback(self):
        moments = iter((rotation.END - timedelta(seconds=1), rotation.END))
        def clock():
            moment = next(moments)
            if moment == rotation.END:
                self.assertEqual(rotation.public_open.call_count, 4)
            return moment
        with self.assertRaisesRegex(ValueError, "expired before deployment"):
            rotation.guard("C3To026", "WToBridge", clock)

    def test_expiry_picks_exact_c3_and_still_requires_public_readback(self):
        self.public = (b"mixed", *self.sets["WToBridge"][1:])
        fields = self.build("expiry", rotation.END)
        self.assertEqual(fields, {"phase": "C3To026", "previous": "expiry", "finished": "true"})
        rotation.guard("expiry", "C3To026", lambda: rotation.END)
        rotation.public_open.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Exact signed bytes mismatch"):
            rotation.verify("C3To026")
        self.public = self.sets["C3To026"]
        rotation.verify("C3To026")
        with self.assertRaisesRegex(ValueError, "Invalid expiry fallback"):
            rotation.guard("expiry", "C3To026", lambda: rotation.END - timedelta(seconds=1))

    def test_local_pinned_bytes_mismatch_stops_before_creating_artifact(self):
        self.public = self.sets["BridgeTo026"]
        rotation.git_file.side_effect = None
        rotation.git_file.return_value = b"not checked bytes"
        destination = self.root / "bad-pin"
        with self.assertRaisesRegex(ValueError, "Exact signed bytes mismatch"):
            rotation.build(destination, rotation.START)
        self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
