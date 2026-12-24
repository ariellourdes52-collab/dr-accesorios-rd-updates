"""Optional wake only. Apps Script independently verifies sources and owns delivery."""
import json
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
from email.utils import parsedate_to_datetime

import requests
from early_seismic import CENTER, RULES, _distance

USGS = 'https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_hour.geojson'


def eligible(feature, now):
    try:
        p = feature['properties']
        lon, lat = feature['geometry']['coordinates'][:2]
        place = p['place'].casefold()
        if not (p['type'] == 'earthquake' and 0 <= now-p['time'] <= 900000
                and -180 <= lon <= 180 and -90 <= lat <= 90
                and any(s in place for s in ('dominican republic', 'república dominicana', 'republica dominicana'))
                and re.fullmatch('[A-Za-z0-9_-]{1,80}', feature['id'])):
            return False
        km = _distance(*CENTER, lat, lon)
        return any(km <= r and minimum <= p['mag'] <= 10 for r, minimum in RULES)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False


class Publisher:
    def __init__(self, url, reviewed):
        if not re.fullmatch(r'https://script\.google\.com/macros/s/AKfy[\w-]{20,150}/exec', url, re.ASCII):
            raise ValueError('Invalid deployment')
        self.url, self.reviewed = url, reviewed
        self.lock = threading.Lock()
        self.pending = None
        self.headers = {}
        self.ids = None
        self.gfz = set()
        self.state = dict(verified=False, scans=0, lastMs=None, errors=0, usgsErrors=0)

    def claim(self, token):
        with self.lock:
            if self.pending:
                expected, expiry, action = self.pending
                if time.monotonic() < expiry and secrets.compare_digest(token, expected):
                    self.pending = None
                    return action
        return 'denied'

    def send(self, session, action):
        if action not in ('probe','scan') or (action == 'scan' and not self.state['verified']):
            return False
        start = time.monotonic()
        token = secrets.token_hex(32)
        with self.lock:
            self.pending = (token.encode(), start+20, action)
        try:
            with session.post(self.url, data=token, headers={'Content-Type':'text/plain'},
                              allow_redirects=False, timeout=(3,25), stream=True) as response:
                link = response.headers.get('Location','')
                parsed = urlsplit(link)
                if (response.status_code not in (302,303) or parsed.scheme != 'https'
                        or parsed.netloc != 'script.googleusercontent.com'):
                    return False
            with self.lock:
                if self.pending is not None:
                    return False
            with session.get(link, timeout=(3,6), allow_redirects=False) as result:
                return result.status_code == 200 and result.text == ('verified' if action == 'probe' else 'checked')
        finally:
            with self.lock:
                self.pending = None
            self.state['lastMs'] = round((time.monotonic()-start)*1000)

    def poll(self, session):
        with session.get(USGS, headers=self.headers, stream=True, timeout=(3,5), allow_redirects=False) as resp:
            if resp.status_code == 304:
                return False, 15
            if resp.status_code != 200:
                self.state['usgsErrors'] += 1
                retry = resp.headers.get('Retry-After','60')
                seconds = int(retry) if retry.isdigit() else parsedate_to_datetime(retry).timestamp()-time.time()
                return False, max(60, seconds)
            data = bytearray()
            for chunk in resp.iter_content(8192):
                data.extend(chunk)
                if len(data)>524288:
                    raise ValueError('feed size')
            rows = json.loads(data)['features']
            if not isinstance(rows,list):
                raise ValueError('feed shape')
            now = time.time()*1000
            ids = {f['id'] for f in rows if eligible(f,now)}
            changed = self.ids is not None and bool(ids-self.ids)
            self.ids = ids
            self.headers = {a:resp.headers[b] for a,b in [('If-None-Match','ETag'),('If-Modified-Since','Last-Modified')] if b in resp.headers}
            return changed, 15

    def run(self, stop):
        due = probe = throttle = 0
        tries = 0
        queued = False
        with requests.Session() as session:
            session.trust_env = False
            while not stop.is_set():
                if not self.state['verified']:
                    if time.monotonic() >= probe:
                        try:
                            self.state['verified'] = self.send(session,'probe')
                        except Exception:
                            self.state['errors'] += 1
                        tries += 1
                        print("[publisher] probe verified=%s ms=%s" %
                              (self.state['verified'], self.state['lastMs']), flush=True)
                        probe = time.monotonic()+(30 if tries == 1 else 300)
                    if not self.state['verified']:
                        stop.wait(5)
                        continue
                try:
                    ids = {e['id'] for e in self.reviewed()}
                    queued |= bool(ids-self.gfz)
                    self.gfz = ids
                except Exception:
                    self.state['errors'] += 1
                if not queued and time.monotonic() >= due:
                    try:
                        queued, delay = self.poll(session)
                    except Exception:
                        self.state['usgsErrors'] += 1
                        delay = 60
                    due = time.monotonic()+delay
                if queued and time.monotonic() >= throttle and not stop.is_set():
                    try:
                        ok = self.send(session,'scan')
                    except Exception:
                        ok = False
                    self.state['scans' if ok else 'errors'] += 1
                    self.state['verified'] = ok
                    queued = False
                    throttle = time.monotonic()+15
                stop.wait(1)
