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

import gfz_web as w
from web_seismic_dedup import dispatch_feed, skip_direct
import early_seismic
import json

XML = b"""<q:quakeml xmlns:q="http://quakeml.org/xmlns/quakeml/1.2"><eventParameters>
<event publicID="smi:org/event/gfz2025uoyy"><type>earthquake</type>
<description><text>Dominican Republic Region</text></description>
<preferredOriginID>o1</preferredOriginID><preferredMagnitudeID>m1</preferredMagnitudeID>
<origin publicID="o1"><evaluationMode>manual</evaluationMode>
<creationInfo><agencyID>GFZ</agencyID></creationInfo>
<time><value>2025-01-01T00:00:00Z</value></time><latitude><value>18.5</value></latitude>
<longitude><value>-70</value></longitude></origin>
<magnitude publicID="m1"><originID>o1</originID><mag><value>4.5</value></mag></magnitude>
</event></eventParameters></q:quakeml>"""


class Reviewed(unittest.TestCase):
    def setUp(self):
        self.now = 1735689600000
        self.e = dict(id="gfz2025uoyy",eventTime=self.now,latitude=18.5,longitude=-70,magnitude=4.5)
        self.meta = {}
        self.send = Mock(return_value=(1,0))

    def push(self):
        return w.dispatch([self.e],self.meta.get,self.meta.__setitem__,self.send,self.now)

    def test_manual(self):
        self.assertEqual(w.reviewed(XML,self.e), self.e)

    def test_reject(self):
        for before,after in [(b"GFZ",b"OTHER"),(b"manual",b"automatic"),(b"Dominican Republic",b"other"),
                             (b"earthquake",b"explosion"),(b"4.5",b"3.3"),(b"gfz2025",b"gfz2026"),
                             (b"18.5",b"17.3"),(b"00:00:00",b"00:00:03")]:
            self.assertIsNone(w.reviewed(XML.replace(before,after),self.e))

    def test_baseline_no_push(self):
        session = MagicMock()
        r = session.get.return_value.__enter__.return_value
        r.status_code = 200
        r.iter_content.return_value = [XML]
        o = Observer(Mock())
        o.check(session,[self.e],True)
        self.assertEqual(o.health()["probe"],"reviewed")
        self.assertFalse(o.ready)
        o.wake.assert_not_called()

    def test_first_and_restart(self):
        self.assertEqual(self.push(),1)
        self.assertEqual(self.push(),0)
        self.send.assert_called_once()
        self.assertIn("GEOFON", self.send.call_args.args[0]["body"])
        self.assertTrue(skip_direct(dict(self.e,id="e1"),self.meta.get,self.now))
        official = dict(id="earthquake-usgs-u1",earthquake=dict(self.e,source="USGS"))
        dispatch_feed([official],set(),lambda a:a["id"],self.send,self.meta.get,self.meta.__setitem__,self.now)
        self.send.assert_called_once()
        self.assertTrue(skip_direct(dict(self.e,id="e1"),self.meta.get,self.now))

    def test_emsc_first(self):
        self.meta[early_seismic.STATE_KEY] = json.dumps(dict(version=1,events=[dict(self.e,id="e1",sent=True)]))
        self.assertEqual(self.push(),0)

    def test_aged_out(self):
        self.now += w.AGE+1
        self.assertEqual(self.push(),0)

    def test_not_delivered(self):
        self.send.return_value=(0,0)
        self.assertEqual(self.push(),0)
        self.assertEqual(self.meta,{})

    def test_confirmed_gfz_without_event_type(self):
        agency = b"<creationInfo><agencyID>GFZ</agencyID></creationInfo>"
        raw = XML.replace(b"<type>earthquake</type>",agency).replace(b"<mag>",agency+b"<mag>")
        self.assertIsNone(w.reviewed(raw,self.e))
        raw = raw.replace(b"</origin>",b"<evaluationStatus>confirmed</evaluationStatus></origin>")
        self.assertEqual(w.reviewed(raw,self.e),self.e)
        self.assertIsNone(w.reviewed(raw.replace(b"manual",b"automatic"),self.e))
        self.assertIsNone(w.reviewed(raw.replace(b"confirmed",b"rejected"),self.e))
        self.assertIsNone(w.reviewed(raw.replace(b"<description>",b"<type>explosion</type><description>"),self.e))

class SharedFeed(unittest.TestCase):
    def test_mobile(self):
        from web_seismic_dedup import identity, exact
        from early_seismic import matches_usgs
        o = Observer(Mock())
        t = int(time.time()*1000)
        e = dict(id="gfz2026abcd", eventTime=t, latitude=18.5, longitude=-70, magnitude=4.5, depthKm=12)
        o.mobile[e["id"]] = (e,t)
        self.assertEqual(o.reviewed_snapshot(), [e])
        alert = dict(id="earthquake-gfz-"+e["id"],earthquake=dict(e,source="GEOFON",sourceEventId=e["id"]))
        self.assertTrue(matches_usgs(e,alert))
        self.assertFalse(matches_usgs(dict(e,eventTime=t-100000),alert))
        self.assertTrue(exact(identity(alert),dict(ids={"gfz":e["id"]})))
        o.note("emsc",[dict(e,id="other")])
        self.assertEqual(o.reviewed_snapshot(),[])
        o.seen["emsc"].clear()
        o.mobile[e["id"]] = (e,t-95000)
        self.assertEqual(o.reviewed_snapshot(),[])
        o.mobile[e["id"]] = (e,t)
        o.web=False
        self.assertEqual(o.reviewed_snapshot(),[])

    def test_depth(self):
        raw = XML.replace(b"</origin>",b"<depth><value>12500</value></depth></origin>")
        e = dict(id="gfz2025uoyy",eventTime=1735689600000,latitude=18.5,longitude=-70,magnitude=4.5)
        self.assertEqual(w.reviewed(raw,e)["depthKm"],12.5)
