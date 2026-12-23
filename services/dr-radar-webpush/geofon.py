"""Regional GEOFON observer with isolated Web Push review."""
from datetime import datetime, timezone
import os
import threading
import time
import requests
from early_seismic import CENTER, RULES, MAX_AGE_MS, ID_RE, _distance

URL = "https://geofon.gfz.de/fdsnws/event/1/query"


def parse(body):
    lines = body.decode("utf-8-sig").strip().splitlines()
    if not lines or len(lines) > 21:
        raise ValueError("invalid catalogue")
    fields = [s.strip().lower() for s in lines[0].lstrip("#").split("|")]
    required = {"eventid", "time", "latitude", "longitude", "magnitude"}
    if not required.issubset(fields):
        raise ValueError("invalid header")
    events = []
    for line in lines[1:]:
        row = dict(zip(fields, (s.strip() for s in line.split("|"))))
        if row.get("eventtype", "").lower() not in ("", "earthquake", "ke"):
            continue
        uid = row["eventid"]
        if not ID_RE.fullmatch(uid):
            raise ValueError("invalid id")
        dt = datetime.fromisoformat(row["time"].replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        lat, lon, mag = (float(row[k]) for k in ("latitude", "longitude", "magnitude"))
        if 17 <= lat <= 21 and -73 <= lon <= -67 and 4 <= mag < 10:
            events.append(dict(id=uid, eventTime=int(dt.timestamp()*1000),
                               latitude=lat, longitude=lon, magnitude=mag, place=row.get("eventlocationname","")))
    return events


def fetch(session, baseline):
    params = dict(format="text", minlatitude=17, maxlatitude=21, minlongitude=-73,
                  maxlongitude=-67, minmagnitude=4, limit=20, nodata=204)
    start = time.time() - (365*86400 if baseline else MAX_AGE_MS/1000)
    params["starttime"] = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    with session.get(URL, params=params, timeout=(4, 8), allow_redirects=False, stream=True) as r:
        if r.status_code == 204:
            return []
        if r.status_code != 200:
            raise requests.HTTPError(response=r)
        data = bytearray()
        for chunk in r.iter_content(8192):
            data.extend(chunk)
            if len(data) > 65536:
                raise ValueError("response too large")
        return parse(data)


def matches(a, b):
    return (abs(a[0]-b[0]) <= 30000 and abs(a[3]-b[3]) <= 0.7
            and _distance(a[1], a[2], b[1], b[2]) <= 40)


class Observer:
    def __init__(self, wake):
        self.web = os.getenv("GEOFON_WEB", "1") == "1"
        self.ready = {}
        self.checked = {}
        self.started = int(time.time()*1000)
        self.wake = wake
        self.lock = threading.Lock()
        self.seen = {src: {} for src in ("gfz", "emsc", "usgs")}
        self.paired = set()
        self.stats = dict(mode="reviewed-web" if self.web else "check-only", intervalSec=15, reviewErrors=0, probe=None, webSent=0, lastOk=None, error=None, errors=0,
                          baselineRows=None, signals=0, polls=0, eligible=0)
        for src in ("emsc", "usgs"):
            self.stats[src] = dict(pairs=0, gfzFirst=0, lastLeadSec=None)

    def health(self):
        with self.lock:
            return {k: v.copy() if isinstance(v, dict) else v for k,v in self.stats.items()}

    def note(self, src, events):
        now, tick = int(time.time()*1000), time.monotonic()
        with self.lock:
            baseline = self.stats["baselineRows"] is None
            for e in events:
                try:
                    key = str(e["id"])
                    row = tuple(float(e[k]) for k in ("eventTime","latitude","longitude","magnitude"))
                    t, lat, lon, mag = row
                    if (not key or key in self.seen[src] or not -300000 <= now-t <= MAX_AGE_MS
                            or not (17 <= lat <= 21 and -73 <= lon <= -67 and 4 <= mag < 10)):
                        continue
                    distance = _distance(*CENTER,lat,lon)
                    if mag < next((m for radius,m in RULES if distance <= radius), 10):
                        continue
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                bucket = self.seen[src]
                if len(bucket) >= 128:
                    old = next(iter(bucket))
                    del bucket[old]
                    if src == "gfz":
                        self.paired.difference_update([(old,"emsc"),(old,"usgs")])
                bucket[key] = (row,tick,baseline)
                if src == "gfz" and not baseline:
                    self.stats["eligible"] += 1
                    self.wake()
                    self.stats["signals"] += 1
            if src == "gfz":
                if baseline:
                    self.stats["baselineRows"] = len(events)
                self.stats.update(lastOk=int(now/1000), error=None, polls=self.stats["polls"]+1)
            # Approximate first observations in this process, never used for delivery.
            for uid,(g,gt,skip) in self.seen["gfz"].items():
                if skip or now-g[0] > MAX_AGE_MS:
                    continue
                for other in ("emsc","usgs"):
                    if (uid,other) in self.paired:
                        continue
                    hits = [v for v in self.seen[other].values() if matches(g,v[0])]
                    if len(hits) != 1 or hits[0][2]:
                        continue
                    if sum(matches(v[0],hits[0][0]) for v in self.seen["gfz"].values()) != 1:
                        continue
                    self.paired.add((uid,other))
                    lead = hits[0][1]-gt
                    s = self.stats[other]
                    s.update(pairs=s["pairs"]+1, gfzFirst=s["gfzFirst"]+int(lead>0),
                             lastLeadSec=round(lead,3))

    def check(self, session, rows, baseline):
        from gfz_web import AGE, ID, reviewed
        now = int(time.time()*1000)
        with self.lock:
            self.ready = {k:v for k,v in self.ready.items() if now-v["eventTime"] <= AGE}
        for row in rows:
            uid = row["id"]
            if not ID.fullmatch(uid):
                continue
            if baseline:
                if self.health()["probe"] is not None:
                    break
            elif (row["eventTime"] < self.started or not 0 <= now-row["eventTime"] <= AGE
                  or now-self.checked.get(uid,0)<60000):
                continue
            if len(self.checked)>=128:
                self.checked.pop(next(iter(self.checked)))
            self.checked[uid] = now
            with session.get(URL, params=dict(eventid=uid,format="xml",includearrivals="false"),
                             timeout=(4,8),allow_redirects=False,stream=True) as r:
                if r.status_code != 200:
                    raise requests.HTTPError(response=r)
                data = bytearray()
                for chunk in r.iter_content(8192):
                    data.extend(chunk)
                    if len(data)>262144:
                        raise ValueError("large XML")
                event = reviewed(bytes(data), row)
                if baseline and not event:
                    from xml.etree import ElementTree as ET
                    if b"<!" not in data and b"\0" not in data:
                        root = ET.fromstring(bytes(data))
                        for x in root.iter():
                            x.tag = x.tag.split("}")[-1]
                        for key in ("event","origin","magnitude"):
                            node = root.find(".//"+key)
                            if node is not None:
                                for path in ("type","evaluationMode","evaluationStatus","creationInfo/agencyID",
                                             "originID","description/text","preferredOriginID","preferredMagnitudeID",
                                             "time/value","mag/value"):
                                    value = node.findtext(path)
                                    if value:
                                        print("[gfz-sample]",key,path,repr(value[:110]),flush=True)
                                print("[gfz-sample]",key,repr(node.get("publicID","")[:120]),flush=True)
            with self.lock:
                if baseline:
                    self.stats["probe"] = "reviewed" if event else "filtered"
                elif event and event["eventTime"]>=self.started:
                    if uid not in self.ready:
                        self.wake()
                    self.ready[uid] = event
                else:
                    self.ready.pop(uid,None)
            break  # at most one detail query per poll

    def deliver(self, get, put, sender):
        with self.lock:
            rows = list(self.ready.values())
        if rows:
            from gfz_web import dispatch
            sent = dispatch(rows,get,put,sender,int(time.time()*1000))
            with self.lock:
                self.stats["webSent"] += sent
                for e in rows:
                    self.ready.pop(e["id"],None)

    def run(self, stop):
        delay = 15
        with requests.Session() as session:
            while not stop.is_set():
                try:
                    baseline = self.health()["baselineRows"] is None
                    rows = fetch(session, baseline)
                    self.note("gfz", rows)
                    if self.web and rows:
                        try:
                            # Known published manual solution, always excluded from the live queue.
                            sample = dict(id="gfz2025uoyy",eventTime=1760987626100,
                                          latitude=18.52,longitude=-70.51,magnitude=5.0)
                            self.check(session, [sample] if baseline else rows, baseline)
                        except requests.HTTPError:
                            raise
                        except Exception:
                            with self.lock:
                                self.stats["reviewErrors"] += 1
                    delay = 15
                except Exception as exc:
                    response = getattr(exc, "response", None)
                    code = getattr(response, "status_code", None)
                    retry = getattr(response, "headers", {}).get("Retry-After", "")
                    delay = min(900, delay*2)
                    if code == 429 or retry:
                        delay = max(delay, int(retry) if retry.isdecimal() and len(retry)<8 else 900)
                    with self.lock:
                        self.stats.update(error=str(code or type(exc).__name__), errors=self.stats["errors"]+1)
                stop.wait(delay)
