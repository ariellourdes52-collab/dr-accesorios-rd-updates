"""Passive EMSC timing only. No delivery imports, persistence or polling."""
import json
import threading
import time
from collections import OrderedDict
from early_seismic import normalize_feature

URL = "wss://www.seismicportal.eu/standing_order/websocket"


class Shadow:
    def __init__(self):
        self.lock = threading.Lock()
        self.seen = OrderedDict()
        self.baseline = False
        self.stats = dict(mode="observe", connected=False, connections=0, errors=0,
                          error=None, frames=0, invalid=0, lastFrame=None, eligible=0,
                          pairs=0, wsFirst=0, httpFirst=0, lastLeadSec=None)

    def health(self):
        with self.lock:
            return self.stats.copy()

    def record(self, source, events):
        now = time.monotonic()
        with self.lock:
            for event in events:
                uid = event["id"]
                if uid not in self.seen:
                    if len(self.seen) >= 256:
                        self.seen.popitem(last=False)
                    self.seen[uid] = {"baseline": not self.baseline}
                row = self.seen[uid]
                if source in row:
                    continue
                row[source] = now
                if source == "ws":
                    self.stats["eligible"] += 1
                if not row["baseline"] and "http" in row and "ws" in row:
                    lead = row["http"] - row["ws"]
                    self.stats["pairs"] += 1
                    self.stats["wsFirst"] += int(lead > 0)
                    self.stats["httpFirst"] += int(lead < 0)
                    self.stats["lastLeadSec"] = round(lead, 3)
            if source == "http":
                self.baseline = True

    def receive(self, raw):
        with self.lock:
            self.stats["frames"] += 1
            self.stats["lastFrame"] = int(time.time())
        try:
            msg = json.loads(raw)
            if str(msg["action"]).lower() not in ("insert", "update", "create"):
                return
            event = normalize_feature(msg["data"], int(time.time() * 1000))
            if (event and 17 <= event["latitude"] <= 21 and
                    -73 <= event["longitude"] <= -67 and event["magnitude"] >= 4):
                self.record("ws", [event])
        except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
            with self.lock:
                self.stats["invalid"] += 1

    def run(self, stop):
        delay = 10
        while not stop.is_set():
            try:
                from websockets.sync.client import connect
                with connect(URL, open_timeout=8, close_timeout=2, ping_interval=20,
                             ping_timeout=15, max_size=65536, max_queue=4,
                             compression=None) as ws:
                    with self.lock:
                        self.stats.update(connected=True, error=None)
                        self.stats["connections"] += 1
                    started = time.monotonic()
                    while not stop.is_set():
                        try:
                            self.receive(ws.recv(timeout=30))
                        except TimeoutError:
                            pass
                        if time.monotonic() - started > 90:
                            delay = 10
            except Exception as exc:
                with self.lock:
                    self.stats["errors"] += 1
                    self.stats["error"] = type(exc).__name__
            finally:
                with self.lock:
                    self.stats["connected"] = False
            if stop.wait(delay):
                break
            delay = min(300, delay * 2)
