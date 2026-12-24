import sys, unittest, json, time
from unittest.mock import MagicMock, patch
from test_radar_poll import ROOT
with patch.object(sys,'path',[str(ROOT)]+sys.path):
    from publisher_wake import Publisher, eligible

class Wake(unittest.TestCase):
    def setUp(self):
        self.p = Publisher('https://script.google.com/macros/s/AKfy'+'a'*40+'/exec',lambda:[])
        self.s = MagicMock()
        self.r = self.s.get.return_value.__enter__.return_value
        self.r.status_code = 200
        self.r.headers = {'ETag':'test'}
        self.post = self.s.post.return_value.__enter__.return_value
        self.post.status_code = 302
        self.post.headers = {'Location':'https://script.googleusercontent.com/macros/echo?x'}
        self.event = dict(id='us123',geometry=dict(coordinates=[-70,19]),properties=dict(
            type='earthquake',time=int(time.time()*1000),mag=4.1,place='Dominican Republic'))

    def test_handshake(self):
        def callback(url, data, **kwargs):
            self.assertFalse(kwargs['allow_redirects'])
            self.assertEqual(self.p.claim(b'wrong'),'denied')
            mode = self.p.claim(data.encode())
            self.assertEqual(self.p.claim(data.encode()),'denied')
            self.r.text = {'probe':'verified','scan':'checked'}[mode]
            return self.s.post.return_value
        self.s.post.side_effect = callback
        self.assertFalse(self.p.send(self.s,'scan'))
        self.s.post.assert_not_called()
        self.p.state['verified'] = self.p.send(self.s,'probe')
        self.assertTrue(self.p.send(self.s,'scan'))

    def test_unclaimed(self):
        self.r.text='verified'
        self.assertFalse(self.p.send(self.s,'probe'))
        self.s.get.assert_not_called()
        self.assertIsNone(self.p.pending)

    def test_expired(self):
        self.p.pending = (b'x'*64,time.monotonic()-1,'scan')
        self.assertEqual(self.p.claim(b'x'*64),'denied')

    def test_redirect(self):
        self.post.headers['Location']='https://script.googleusercontent.com.example.org/'
        self.assertFalse(self.p.send(self.s,'probe'))
        self.s.get.assert_not_called()
        with self.assertRaises(ValueError):
            Publisher('https://example.org',lambda:[])

    def test_baseline(self):
        for uid,changed in [('us123',False),('us123',False),('us124',True),('us124',False)]:
            self.r.iter_content.return_value=[json.dumps(dict(features=[dict(self.event,id=uid)])).encode()]
            self.assertEqual(self.p.poll(self.s),(changed,15))
        self.assertEqual(self.p.headers,{'If-None-Match':'test'})
        self.r.status_code=304
        self.assertEqual(self.p.poll(self.s),(False,15))
        self.r.status_code=429
        self.r.headers={'Retry-After':'120'}
        self.assertEqual(self.p.poll(self.s),(False,120))

    def test_filters(self):
        now = time.time()*1000
        self.assertTrue(eligible(self.event,now))
        for key,value in [('place','elsewhere'),('type','other'),('time',now-900001),('mag',3.9)]:
            self.assertFalse(eligible(dict(self.event,properties=dict(self.event['properties'],**{key:value})),now))
        self.assertFalse(eligible({},now))

    def test_coalesce(self):
        self.p.reviewed=lambda:[{'id':'gfz1'}]
        stop=MagicMock()
        stop.is_set.side_effect=[False,False,False,True]
        with patch.object(self.p,'send',return_value=True) as send,patch.object(self.p,'poll',return_value=(False,15)):
            self.p.run(stop)
            self.assertEqual([c.args[1] for c in send.call_args_list],['probe','scan'])
