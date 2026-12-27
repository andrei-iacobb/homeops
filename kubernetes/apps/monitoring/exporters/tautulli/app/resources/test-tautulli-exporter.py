#!/usr/bin/env python3
"""Stdlib tests for tautulli-exporter.py. Run: python3 test-tautulli-exporter.py"""

import importlib.util
import json
import logging
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("exporter", os.path.join(HERE, "tautulli-exporter.py"))
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)

KEY = "api-key-SHOULD-NOT-LEAK"
PRIVATE = {"ip_address": "10.9.8.7", "email": "x@example.invalid", "file": "/media/private.mkv", "machine_id": "mid-LEAK"}


def session(key="1", user="Ann", player="Tablet", state="playing", pos=100, **extra):
    return {
        "session_key": key, "friendly_name": user, "player": player, "product": "Plex Web", "state": state,
        "full_title": 'A "Film"', "rating_key": "42", "view_offset": str(pos * 1000), "duration": "9000000",
        "stream_bitrate": "65000", "bandwidth": "137000", "transcode_decision": "transcode",
        "stream_video_decision": "copy", "stream_audio_decision": "transcode", "location": "wan",
        "stream_video_full_resolution": "4K", "transcode_max_offset_available": pos + 80, **PRIVATE, **extra,
    }


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.t = exporter.Tracker()

    def text(self, up=True):
        return exporter.render(self.t, up, 1.0).decode()

    def test_buffering_counts_entries_and_time(self):
        for now, state in ((0, "playing"), (3, "buffering"), (6, "buffering"), (9, "playing"), (12, "buffering")):
            self.t.update([session(state=state, pos=100 + now)], now)
        v = self.t.viewers[("Ann", "Tablet")]
        self.assertEqual((v["buffering"], v["buffering_seconds"]), (2, 3))

    def test_normal_ten_second_reports_never_stall(self):
        for now in range(0, 120, 3):
            self.t.update([session(pos=100 + now // 10 * 10)], now)
            self.assertFalse(self.t.sessions["1"]["stalled"])

    def test_stall_counts_once_and_recovers(self):
        for now in range(0, 60, 3):
            self.t.update([session()], now)
        self.assertTrue(self.t.sessions["1"]["stalled"])
        self.assertEqual(self.t.viewers[("Ann", "Tablet")]["stalls"], 1)
        self.t.update([session(pos=130)], 60)
        self.assertFalse(self.t.sessions["1"]["stalled"])

    def test_paused_is_not_a_stall(self):
        for now in range(0, 60, 3):
            self.t.update([session(state="paused")], now)
        self.assertEqual(self.t.viewers[("Ann", "Tablet")]["stalls"], 0)

    def test_drift_needs_two_viewers_and_allows_for_report_lag(self):
        self.t.update([session()], 0)
        self.assertEqual(self.t.drift(), {})
        two = lambda a, b: [session("1", pos=a), session("2", user="Bo", pos=b)]
        self.t.update(two(100, 107), 3)
        # Bo reports again 6s later; Ann's report is just older, the gap is unchanged.
        self.t.update(two(100, 113), 9)
        self.assertAlmostEqual(self.t.drift()['A "Film"'], 113 - 109, delta=3.01)

    def test_drift_ignores_different_titles(self):
        self.t.update([session("1"), session("2", rating_key="43", full_title="Other", pos=900)], 0)
        self.assertEqual(self.t.drift(), {})

    def test_server_ahead_dropped_when_not_absolute(self):
        self.t.update([session(pos=7773, transcode_max_offset_available=110)], 0)
        self.assertNotIn("server_ahead_seconds{", self.text())
        self.t.update([session()], 3)
        self.assertRegex(self.text(), r"server_ahead_seconds\{[^}]*\} 80\.0")

    def test_render_hides_private_fields_and_escapes(self):
        self.t.update([session()], 0)
        out = self.text()
        self.assertIn('title="A \\"Film\\""', out)
        for secret in PRIVATE.values():
            self.assertNotIn(secret, out)

    def test_down_hides_streams_but_keeps_counters(self):
        self.t.update([session(state="buffering")], 0)
        out = self.text(up=False)
        self.assertIn("tautulli_up 0", out)
        self.assertNotIn("plex_stream_state{", out)
        self.assertNotIn("plex_streams{", out)
        self.assertIn('plex_viewer_buffering_events_total{user="Ann",player="Tablet"} 1', out)

    def test_malformed_sessions_are_skipped(self):
        self.t.update([None, {}, "x", {"session_key": "9", "view_offset": "junk"}], 0)
        self.assertEqual(list(self.t.sessions), ["9"])


class HttpTests(unittest.TestCase):
    def serve(self, code, body, headers=()):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(code)
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return exporter.Tautulli(f"http://127.0.0.1:{srv.server_port}", KEY)

    def poll(self, client):
        state = exporter.State()
        with self.assertLogs("tautulli-exporter", logging.DEBUG) as logs:
            exporter.log.debug("start")
            up = exporter.poll_once(client, exporter.Tracker(), state)
        self.assertNotIn(KEY, "".join(logs.output) + state.body.decode())
        return up, state.body.decode()

    def test_success(self):
        body = json.dumps({"response": {"result": "success", "data": {"sessions": [session()]}}}).encode()
        up, out = self.poll(self.serve(200, body))
        self.assertTrue(up)
        self.assertIn('plex_streams{decision="transcode"} 1', out)

    def test_failures_report_down(self):
        empty = json.dumps({"response": {"result": "success", "data": {}}}).encode()
        for code, body, headers in ((200, empty, ()), (200, b"nope", ()), (401, b"", ()), (302, b"", (("Location", "/x"),))):
            up, out = self.poll(self.serve(code, body, headers))
            self.assertFalse(up)
            self.assertIn("tautulli_up 0", out)


if __name__ == "__main__":
    unittest.main()
