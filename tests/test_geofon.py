import unittest
from unittest.mock import Mock, patch, MagicMock
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/dr-radar-webpush"))
from geofon import Observer, parse, fetch


class GeoTests(unittest.TestCase):
    def setUp(self):
        self.wake = Mock()
        self.obs = Observer(self.wake)
        self.event = dict(id="gfz2025uoyy", latitude=18.5, longitude=-70,
                          magnitude=4.2, eventTime=time.time()*1000)

    def test_header(self):
        body = b"#EventID|Time|Latitude|Longitude|Depth/km|Magnitude|EventType\ngfz2025uoyy|2025-01-01T00:00:00.250|18|-70|5|4.1|earthquake"
        self.assertEqual(parse(body)[0]["eventTime"], 1735689600250)
        self.assertEqual(parse(body.replace(b"earthquake",b"explosion")), [])
        with self.assertRaises(ValueError):
            parse(b"<html>")

    def test_restart(self):
        self.obs.note("gfz",[self.event])
        self.obs.note("gfz",[self.event])
        self.wake.assert_not_called()

    def test_eligibility(self):
        self.obs.note("gfz",[])
        for update in [dict(eventTime=0),dict(eventTime=time.time()*1000+400000),
                       dict(magnitude=3),dict(latitude=26),dict(longitude=float("nan"))]:
            self.obs.note("gfz",[dict(self.event,**update)])
        self.wake.assert_not_called()
        self.obs.note("gfz",[self.event]*2)
        self.wake.assert_called_once_with()

    def test_lags(self):
        self.obs.note("gfz",[])
        with patch("time.monotonic",side_effect=[1,2,3,4]):
            for src in ("emsc","gfz","usgs","usgs"):
                self.obs.note(src,[dict(self.event,id=src)])
        stats = self.obs.health()
        self.assertEqual(stats["emsc"]["lastLeadSec"],-1)
        self.assertEqual(stats["usgs"],dict(pairs=1,gfzFirst=1,lastLeadSec=1))

    def test_ambiguous(self):
        self.obs.note("gfz",[])
        self.obs.note("emsc",[self.event,dict(self.event,id="other")])
        self.obs.note("gfz",[self.event])
        self.assertEqual(self.obs.health()["emsc"]["pairs"],0)

    def test_empty(self):
        session = MagicMock()
        session.get.return_value.__enter__.return_value.status_code = 204
        self.assertEqual(fetch(session,False),[])

    @patch("geofon.requests.Session")
    def test_rate_limit(self, session):
        r = session.return_value.__enter__.return_value.get.return_value.__enter__.return_value
        r.status_code, r.headers = 429, {"Retry-After":"180"}
        stop = Mock()
        stop.is_set.side_effect = [False,True]
        self.obs.run(stop)
        stop.wait.assert_called_once_with(180)
        self.assertEqual(self.obs.health()["error"],"429")
        self.wake.assert_not_called()
