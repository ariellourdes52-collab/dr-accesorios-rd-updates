import sys,os,json,unittest
from unittest.mock import patch, Mock
from types import ModuleType,SimpleNamespace
from functools import partial
from test_radar_poll import ROOT,read_module
from test_radar_early_seismic import emsc,usgs,NOW,Response
import early_fcm,dr_android_early_fcm as dr
with patch.dict(sys.modules,{'jwt':ModuleType('jwt')}):
    import nodopin_fcm_bridge as np
import time

class Cycle(unittest.TestCase):
    def run_case(self,official=False,fail=False):
        s=read_module(ROOT/'app.py',{'_monitor_cycles','_CycleEMSC','alert_key','first_text'})
        db={}
        times=[]
        calls=[]
        sent=[]
        stop=Mock()
        stop.is_set.side_effect=lambda:len(times)>=4
        stop.wait.side_effect=times.append
        def get(*a,**kw):
            calls.append(len(times))
            if fail and calls==[0,1]:
                raise TimeoutError()
            return Response([emsc()] if times else [])
        def send(channel,*a):
            sent.append((len(times),channel))
            return 1,0
        def feed(*a):
            if not official or not times:return []
            return [dict(usgs(),id='earthquake-usgs-u123',active=True,_origin='seismic',expiresAt='2099-01-01T00:00:00Z')]
        s.update(_stop=stop,os=os,time=SimpleNamespace(time=lambda:NOW/1000+sum(times),monotonic=lambda:sum(times)),json=json,
            RADAR_POLL_SECONDS=15,POLL_SECONDS=30,EMSC_PRELIMINARY_ENABLED=True,WEBPUSH_AGENDA_ENABLED=False,
            active_alerts=feed,get_meta=db.get,set_meta=db.__setitem__,_session=SimpleNamespace(get=get),
            send_alert=partial(send,'web-feed'),send_payload=partial(send,'web'),blogger_posts=Mock(return_value=[]),agenda_feed=Mock(return_value=[]))
        cfg={k:'true' for k in ('NODOPIN_RAILWAY_FCM_ENABLED','NODOPIN_EMSC_PRELIMINARY_FCM_ENABLED','NODOPIN_RAILWAY_FCM_SERVICE_ACCOUNT','DR_ANDROID_EMSC_SERVICE_ACCOUNT')}
        cfg['DR_ANDROID_EMSC_FCM_MODE']='live'
        with patch.dict(os.environ,cfg,clear=True), patch.dict(sys.modules,{'nodopin_fcm_bridge':np}),patch.object(np,'relay_once',partial(np.relay_once,sender=partial(send,'np-feed'),now_ms=NOW)),patch.object(early_fcm,'relay_preliminary',partial(early_fcm.relay_preliminary,sender=partial(send,'np'))),patch.object(dr,'relay_once',partial(dr.relay_once,sender=partial(send,'dr'))),patch.object(time,'time',side_effect=lambda:NOW/1000+sum(times)),patch('requests.sessions.Session.request',side_effect=AssertionError('no network')):
            s['_monitor_cycles'](None,None)
        self.assertEqual(times,[15]*4)
        self.assertEqual(s['blogger_posts'].call_count,2)
        self.assertEqual(s['agenda_feed'].call_count,2)
        self.assertEqual(calls,[0,1,1,2,3] if fail else [0,1,2,3])
        return sent
    def test_emsc(self):
        self.assertEqual(self.run_case(),[(1,'web'),(1,'np'),(1,'dr')])
    def test_usgs(self):
        self.assertEqual(self.run_case(True),[(1,'np-feed'),(1,'web-feed')])
    def test_retry(self):
        self.assertEqual(self.run_case(fail=True),[(1,'np'),(1,'dr'),(2,'web')])
