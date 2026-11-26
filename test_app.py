import unittest, tempfile, os, threading, urllib.request, urllib.error, urllib.parse, base64
from contextlib import closing
from unittest.mock import patch
from pathlib import Path

import collect_host
from inventory import Monitor
from test_inventory import snapshot
import app
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.env=patch.dict(os.environ,{'DB_PATH':self.tmp.name+'/db','DEMO_MODE':'1','ADMIN_PASSWORD':'a'*32,'CSRF_SECRET':'b'*32});self.env.start()
  self.server=app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler); self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.url='http://127.0.0.1:'+str(self.server.server_port);self.auth='Basic '+base64.b64encode(('admin:'+'a'*32).encode()).decode()
 def tearDown(self):
  self.server.shutdown();self.server.server_close();self.thread.join();self.env.stop();self.tmp.cleanup()
 def req(self,path='/',auth=True,data=None):
  headers={'Authorization':self.auth} if auth else {};return urllib.request.urlopen(urllib.request.Request(self.url+path,headers=headers,data=data))
 def test_auth(self):
  with self.assertRaises(urllib.error.HTTPError) as e:self.req(auth=False)
  self.assertEqual(e.exception.code,401)
 def test_dashboard(self):
  with self.req() as response:
   page = response.read()
   self.assertIn(b'EXAMPLE DATA ONLY', page)
   self.assertIn(b'<img src="/brand.svg"', page)
   self.assertIn(b'rel="icon" type="image/svg+xml" href="/brand.svg"', page)
   self.assertIn("img-src 'self'", response.headers['Content-Security-Policy'])
  with self.req('/brand.svg') as response:
   self.assertEqual(response.headers.get_content_type(), 'image/svg+xml')
   self.assertEqual(response.read(), Path(app.__file__).with_name('brand.svg').read_bytes())
 def test_live_http_auth_and_read_only(self):
  path = Path(self.tmp.name, 'snapshot.json')
  collect_host.publish(path, snapshot())
  monitor = Monitor(path, os.environ['DB_PATH'])
  monitor.refresh()
  with patch.object(app.Handler, 'monitor', monitor), patch.dict(os.environ, {'DEMO_MODE': '0', 'DOKPLOY_URL': '', 'DOKPLOY_API_KEY': ''}):
   response = self.req()
   with response:
    self.assertEqual(response.headers['Cache-Control'], 'no-store')
    self.assertIn(b'vlyntro-dev', response.read())
   for route, auth, data, status in [('/', False, None, 401), ('/style.css', False, None, 401), ('/brand.svg', False, None, 401), ('/lifecycle', True, b'x=y', 404)]:
    with self.assertRaises(urllib.error.HTTPError) as result:
     self.req(route, auth, data)
    self.assertEqual(result.exception.code, status)
    result.exception.close()
 def test_flatten(self):
  p=[{'name':'p','environments':[{'name':'dev','applications':[{'applicationId':'a','name':'test','env':'SECRET'}]}]}];self.assertEqual(app.flatten(p)[0]['id'],'applications:a');self.assertNotIn('SECRET',str(app.flatten(p)))
 def test_save(self):
  token=object.__new__(app.Handler).csrf();d=urllib.parse.urlencode({'id':'applications:sample','state':'Demo','expires':'2027-01-01','csrf':token}).encode();self.assertIn(b'2027-01-01',self.req('/lifecycle',data=d).read());
  with closing(app.db()) as connection:self.assertEqual(connection.execute('select count(*) from audit').fetchone()[0],1)
 def test_csrf(self):
  with self.assertRaises(urllib.error.HTTPError) as e:self.req('/lifecycle',data=b'csrf=wrong')
  self.assertEqual(e.exception.code,403)
 def test_no_writes_to_provider(self):
  with self.assertRaises(ValueError):app.fetch('application.delete')
 def test_escape(self):self.assertEqual(app.esc('<script>'),'&lt;script&gt;')
if __name__=='__main__':unittest.main()
