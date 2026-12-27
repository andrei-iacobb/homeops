#!/usr/bin/env python3
"""Prometheus exporter for live Plex streams, read from Tautulli's get_activity.

Tautulli queries Plex on every get_activity call, so this polls every few
seconds and keeps counters for what a 15s scrape would miss.

Clients report their position about every 10s. Sync drift therefore compares
positions extrapolated from the last report, and is good to a few seconds only.

Only the fields in parse_session are read. IP addresses, emails, file paths,
machine ids and the API key are never exported or logged.
"""

import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATES = ("playing", "paused", "buffering")
MAX_LABEL_LEN = 120
MAX_BYTES = 8 * 1024 * 1024
MAX_VIEWERS = 200
# No new position for this long while "playing" means the client went quiet.
STALL_AFTER = 25.0
# Never extrapolate further than a client that reports on time would need.
MAX_EXTRAPOLATE = 12.0

log = logging.getLogger("tautulli-exporter")


class FetchError(Exception):
    """Carries only a short, secret-free description of the failure."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # The API key is in the query string; do not follow it anywhere else.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise FetchError(f"redirect {code} refused")


class Tautulli:
    def __init__(self, base_url, key, timeout=5):
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("TAUTULLI_URL must be an absolute http(s) URL")
        if not (key or "").strip():
            raise ValueError("TAUTULLI_API_KEY is empty")
        query = urllib.parse.urlencode({"apikey": key.strip(), "cmd": "get_activity"})
        self._url = f"{base_url.rstrip('/')}/api/v2?{query}"
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def activity(self):
        try:
            with self._opener.open(self._url, timeout=self.timeout) as resp:
                body = resp.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise FetchError(f"http {exc.code}") from None
        except OSError as exc:
            raise FetchError(f"transport {type(exc).__name__}") from None
        if len(body) > MAX_BYTES:
            raise FetchError("response exceeds size limit")
        try:
            response = json.loads(body)["response"]
            data = response["data"]
            ok = response["result"] == "success"
        except (ValueError, KeyError, TypeError, RecursionError):
            raise FetchError("unexpected response shape") from None
        # Tautulli returns an empty object when it cannot reach Plex.
        if not ok or not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
            raise FetchError("no activity data (Tautulli cannot reach Plex?)")
        return data


def num(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if 0 <= out < 1e15 else 0.0


def text(value):
    return str(value if value is not None else "").strip()[:MAX_LABEL_LEN] or "unknown"


def parse_session(raw):
    if not isinstance(raw, dict) or not raw.get("session_key"):
        return None
    position = num(raw.get("view_offset")) / 1000
    # Seconds into the film that Plex has ready. Some sessions report it from
    # the start of the transcode instead, which lands behind the position.
    ahead = num(raw.get("transcode_max_offset_available")) - position
    return {
        "session": text(raw["session_key"]),
        "user": text(raw.get("friendly_name")),
        "player": text(raw.get("player")),
        "product": text(raw.get("product")),
        "title": text(raw.get("full_title")),
        "media": text(raw.get("rating_key")),
        "resolution": text(raw.get("stream_video_full_resolution")),
        "location": text(raw.get("location")),
        "decision": text(raw.get("transcode_decision")),
        "video": text(raw.get("stream_video_decision")),
        "audio": text(raw.get("stream_audio_decision")),
        "state": text(raw.get("state")),
        "position": position,
        "duration": num(raw.get("duration")) / 1000,
        "bitrate": num(raw.get("stream_bitrate")) * 1000,
        "bandwidth": num(raw.get("bandwidth")) * 1000,
        "ahead": ahead if 0 <= ahead <= 3600 else None,
    }


class Tracker:
    """Turns successive polls into gauges and counters. `now` is monotonic seconds."""

    def __init__(self):
        self.sessions = {}
        self.viewers = {}
        self.last_poll = None

    def _viewer(self, s):
        key = (s["user"], s["player"])
        if key not in self.viewers and len(self.viewers) >= MAX_VIEWERS:
            key = ("other", "other")
        return self.viewers.setdefault(key, {"buffering": 0, "buffering_seconds": 0.0, "stalls": 0})

    def update(self, raw_sessions, now):
        elapsed = 0.0 if self.last_poll is None else max(0.0, now - self.last_poll)
        self.last_poll = now
        current = {}
        for s in filter(None, map(parse_session, raw_sessions)):
            old = self.sessions.get(s["session"])
            count = self._viewer(s)
            if s["state"] == "buffering":
                if old and old["state"] == "buffering":
                    count["buffering_seconds"] += elapsed
                else:
                    count["buffering"] += 1
            moved = not old or (old["position"], old["state"]) != (s["position"], s["state"])
            s["since"] = now if moved else old["since"]
            s["stalled"] = s["state"] == "playing" and now - s["since"] > STALL_AFTER
            if s["stalled"] and not old["stalled"]:
                count["stalls"] += 1
            s["estimate"] = s["position"]
            if s["state"] == "playing":
                s["estimate"] += min(now - s["since"], MAX_EXTRAPOLATE)
            current[s["session"]] = s
        self.sessions = current

    def drift(self):
        """Seconds between the furthest-apart viewers of each title."""
        groups = {}
        for s in self.sessions.values():
            groups.setdefault((s["media"], s["title"]), []).append(s)
        return {
            title: max(x["estimate"] for x in group) - min(x["estimate"] for x in group)
            for (_, title), group in groups.items()
            if len(group) > 1
        }


def esc(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render(tracker, up, last_success):
    out = []

    def metric(name, kind, help_text, samples):
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            body = ",".join(f'{k}="{esc(v)}"' for k, v in labels.items())
            out.append(f"{name}{{{body}}} {value}" if body else f"{name} {value}")

    metric("tautulli_up", "gauge", "Whether the last Tautulli activity poll succeeded.", [({}, int(up))])
    metric(
        "tautulli_last_success_timestamp_seconds", "gauge", "Unix time of the last successful poll.", [({}, last_success)]
    )
    # With Tautulli or Plex unreachable the streams are unknown, not zero.
    streams = list(tracker.sessions.values()) if up else []

    def ident(s):
        return {"session": s["session"], "user": s["user"], "player": s["player"]}

    def gauge(name, help_text, field):
        metric(name, "gauge", help_text, [(ident(s), s[field]) for s in streams if s[field] is not None])

    if up:
        decisions = {"direct play": 0, "copy": 0, "transcode": 0}
        for s in streams:
            decisions[s["decision"]] = decisions.get(s["decision"], 0) + 1
        metric("plex_streams", "gauge", "Active streams by Plex decision.", [({"decision": d}, n) for d, n in decisions.items()])
    info = ("product", "title", "resolution", "location", "video", "audio")
    metric(
        "plex_stream_info", "gauge", "Stream details, always 1.",
        [({**ident(s), **{k: s[k] for k in info}}, 1) for s in streams],
    )
    metric(
        "plex_stream_state", "gauge", "1 for the state the player reports.",
        [({**ident(s), "state": st}, int(s["state"] == st)) for s in streams for st in STATES],
    )
    metric(
        "plex_stream_stalled", "gauge", "1 when a playing stream has not moved for 25s (network drop or app closed).",
        [(ident(s), int(s["stalled"])) for s in streams],
    )
    gauge("plex_stream_position_seconds", "Last position the player reported.", "position")
    gauge("plex_stream_duration_seconds", "Length of the item.", "duration")
    gauge("plex_stream_bitrate_bps", "Bitrate of the stream being sent.", "bitrate")
    gauge("plex_stream_reserved_bandwidth_bps", "Bandwidth Plex reserves for the stream.", "bandwidth")
    gauge("plex_stream_server_ahead_seconds", "Playback Plex has prepared past the player's position.", "ahead")
    metric(
        "plex_watch_drift_seconds", "gauge", "Estimated gap between people watching the same title.",
        [({"title": t}, round(v, 3)) for t, v in (tracker.drift() if up else {}).items()],
    )
    for name, field, help_text in (
        ("plex_viewer_buffering_events_total", "buffering", "Times a player was seen entering the buffering state."),
        ("plex_viewer_buffering_seconds_total", "buffering_seconds", "Time players were seen buffering."),
        ("plex_viewer_stalls_total", "stalls", "Times a playing stream stopped moving for 25s."),
    ):
        metric(name, "counter", help_text, [({"user": u, "player": p}, v[field]) for (u, p), v in tracker.viewers.items()])
    return ("\n".join(out) + "\n").encode()


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.heartbeat = time.monotonic()
        self.last_success = 0.0
        self.body = render(Tracker(), False, 0.0)


def poll_once(client, tracker, state):
    try:
        tracker.update(client.activity()["sessions"], time.monotonic())
        up = True
    except FetchError as exc:
        log.warning("poll failed: %s", exc)
        up = False
    except Exception as exc:
        # Type only: exception text could echo the URL or session details.
        log.error("poll failed: %s", type(exc).__name__)
        up = False
    with state.lock:
        state.heartbeat = time.monotonic()
        if up:
            state.last_success = time.time()
        state.body = render(tracker, up, state.last_success)
    return up


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            with state.lock:
                body, alive = state.body, time.monotonic() - state.heartbeat < 120
            if path == "/metrics":
                self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
            elif path == "/healthz":
                self._send(200 if alive else 503, b"ok\n" if alive else b"poller stuck\n", "text/plain")
            else:
                self._send(404, b"not found\n", "text/plain")

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    try:
        client = Tautulli(os.environ.get("TAUTULLI_URL", ""), os.environ.pop("TAUTULLI_API_KEY", ""))
        interval = min(max(float(os.environ.get("POLL_SECONDS", "3")), 1), 60)
        port = int(os.environ.get("LISTEN_PORT", "9100"))
    except ValueError as exc:
        log.error("config error: %s", exc)
        return 2
    state, tracker, stop = State(), Tracker(), threading.Event()
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(state))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    log.info("polling Tautulli every %gs, serving :%d", interval, port)
    failures = 0
    while not stop.is_set():
        failures = 0 if poll_once(client, tracker, state) else failures + 1
        stop.wait(min(interval * 2 ** min(failures, 4), 60))
    server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
