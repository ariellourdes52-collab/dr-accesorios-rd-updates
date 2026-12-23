"""Offline timing and isolation checks. Never initialize Flask or send pushes."""
import ast
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / 'services' / 'dr-radar-webpush'


def read_module(path, names):
    tree = ast.parse(path.read_text())
    tree.body = [node for node in tree.body if getattr(node, 'name', '') in names
                 or (isinstance(node, ast.ImportFrom) and node.module == '__future__')]
    scope = dict(RADAR_URL='main', SEISMIC_URL='seismic', time=time)
    exec(compile(tree, str(path), 'exec'), scope)
    return scope


def load(path=ROOT/'app.py'):
    return read_module(path, {'_CycleEMSC','active_alerts','fetch_json','alert_key',
                              'first_text','parse_date_ms','is_current'})


def response(key, status=200):
    obj = Mock(status_code=status, content=b'{}')
    obj.json.return_value = {'alerts': [{'id': 'shared'}, {'id':key}, {'id':'off','active':False}]}
    return obj


class PollTests(unittest.TestCase):
    def setUp(self):
        self.s = load()
        self.main = self.s['_session'] = Mock()
        self.other = Mock()
        self.main.get.return_value = response('main')
        self.other.get.return_value = response('seismic')
        self.cache = self.s['_CycleEMSC'](self.main)

    def alerts(self):
        with ThreadPoolExecutor(1) as pool:
            return self.s['active_alerts'](pool,self.other)

    def test_order(self):
        self.assertEqual([(a['id'],a['_origin']) for a in self.alerts()],
                         [('shared','main'),('main','main'),('seismic','seismic')])

    def test_partial(self):
        self.main.get.side_effect = TimeoutError()
        self.assertEqual([a['id'] for a in self.alerts()],['shared','seismic'])
        self.other.get.side_effect = TimeoutError()
        with self.assertRaises(RuntimeError):
            self.alerts()
        self.main.get.side_effect = None
        self.assertEqual([a['id'] for a in self.alerts()],['shared','main'])

    def test_reuse_and_expiry(self):
        with patch.object(time,'monotonic',return_value=10) as clock:
            for _ in range(3):
                self.cache.get('catalog',params={'start':1})
            self.assertEqual(self.main.get.call_count,1)
            self.cache.get('catalog',params={'start':2})
            clock.return_value=11
            self.cache.get('catalog',params={'start':2})
            self.assertEqual(self.main.get.call_count,3)

    def test_retry(self):
        self.main.get.side_effect=[TimeoutError(),response('error',500),response('ok',204)]
        with self.assertRaises(TimeoutError):
            self.cache.get('x')
        self.assertEqual(self.cache.get('x').status_code,500)
        self.assertEqual(self.cache.get('x').status_code,204)
        self.assertEqual(self.cache.get('x').status_code,204)
        self.assertEqual(self.main.get.call_count,3)

    def test_parallel(self):
        from threading import Barrier
        barrier = Barrier(2)
        def get(url,**kw):
            barrier.wait(timeout=2)
            return response(url)
        self.other.get.side_effect=self.main.get.side_effect=get
        self.assertEqual(len(self.alerts()),3)
