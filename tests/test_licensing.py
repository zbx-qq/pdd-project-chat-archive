"""Offline activation, backend expiry, queued/running work and local H5 fixtures."""
import json
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime,timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from playwright.sync_api import sync_playwright,expect

from pdd_tool.core import ToolError,dumps
from pdd_tool.licensing import LicenseManager,encode,decode,issuer_key
from pdd_tool.web_server import create_server
from pdd_tool.web_service import WebService
from tests.test_web import product,FixtureCollector
from tests.test_web_merchant import FixtureMerchant


class LicenseFixture:
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.timestamp=time.time();self.clock=lambda:self.timestamp
        private=issuer_key(self.root/'seller')
        public=private.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
        self.seller=LicenseManager(public,self.root/'seller.json',private_key=private,clock=self.clock)
        self.buyer=LicenseManager(public,self.root/'buyer.json',clock=self.clock)

    def tearDown(self):self.temp.cleanup()

    def code(self,seconds=60):
        return self.seller.issue(datetime.fromtimestamp(self.timestamp+seconds,timezone.utc).isoformat())['code']


class LicenseTests(LicenseFixture,unittest.TestCase):
    def test_legacy_named_codes_still_activate_without_showing_name(self):
        payload=self.seller.verify(self.code())
        payload.pop('_expiry');payload['customer']='旧客户名称'
        data=json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
        legacy='PDD1.'+encode(data)+'.'+encode(self.seller.private_key.sign(data))
        status=self.buyer.activate(legacy)
        self.assertTrue(status['active']);self.assertNotIn('customer',status)
        renewal=self.seller.issue(datetime.fromtimestamp(self.timestamp+120,timezone.utc).isoformat())
        self.assertEqual(set(renewal),{'code','expires_at'})
        # Older distributed verifiers required a nonempty customer field.
        self.assertTrue(json.loads(decode(renewal['code'].split('.')[1]))['customer'].strip())
        self.assertTrue(self.buyer.activate(renewal['code'])['active'])

    def test_valid_code_persists_and_expiry_boundary_stops_then_renewal_recovers(self):
        self.assertFalse(self.buyer.status()['active'])
        self.buyer.activate(self.code())
        restarted=LicenseManager(self.buyer.public_bytes,self.buyer.activation_file,clock=self.clock)
        self.assertTrue(restarted.status()['active'])
        self.timestamp=datetime.fromisoformat(restarted.status()['expires_at']).timestamp()
        self.assertFalse(restarted.status()['active'])
        with self.assertRaises(ToolError) as error:restarted.require()
        self.assertEqual(error.exception.code,'LICENSE_EXPIRED')
        restarted.activate(self.code(120));self.assertTrue(restarted.status()['active'])

    def test_modified_expiry_or_signature_and_wrong_issuer_are_rejected(self):
        code=self.code();parts=code.split('.')
        payload=json.loads(decode(parts[1]));payload['expires_at']='2099-01-01T00:00:00+00:00'
        forged='PDD1.'+encode(dumps(payload).encode())+'.'+parts[2]
        for bad in [forged,code[:-5]+'AAAAA','anything',None,'x'*5000]:
            with self.subTest(bad=str(bad)[:15]),self.assertRaises(ToolError):self.buyer.activate(bad)
        other=Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
        with self.assertRaises(ToolError):LicenseManager(other,self.root/'other.json').activate(code)
        self.assertFalse(self.buyer.activation_file.exists())

    def test_expired_replacement_does_not_destroy_current_valid_activation(self):
        old=self.code(1);self.timestamp+=2
        self.buyer.activate(self.code(100))
        saved=self.buyer.activation_file.read_bytes()
        with self.assertRaises(ToolError):self.buyer.activate(old)
        self.assertEqual(saved,self.buyer.activation_file.read_bytes());self.assertTrue(self.buyer.status()['active'])

    def test_customer_cannot_issue_and_seller_requires_future_timezone_aware_expiry(self):
        with self.assertRaises(ToolError):self.buyer.issue('2099-01-01T00:00:00+00:00')
        for expiry in ['2099-01-01T00:00','2000-01-01T00:00:00+00:00','bad',None]:
            with self.subTest(expiry=expiry),self.assertRaises(ToolError):self.seller.issue(expiry)

    def test_bad_activation_file_fails_closed_and_issuer_key_is_stable(self):
        self.buyer.activation_file.write_text('bad',encoding='utf-8')
        restarted=LicenseManager(self.buyer.public_bytes,self.buyer.activation_file,clock=self.clock)
        self.assertFalse(restarted.status()['active'])
        public=issuer_key(self.root/'seller').public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
        self.assertEqual(public,self.buyer.public_bytes)


class ServiceFixture(LicenseFixture):
    def setUp(self):
        super().setUp()
        config=self.root/'config.json';config.write_text(dumps({'merchant':{'expected_store_name':'合成测试店铺'},'image_hosts':['img.pddpic.com']}),encoding='utf-8')
        FixtureMerchant.calls=[];FixtureMerchant.hook=None;FixtureCollector.calls=[]
        self.service=WebService(self.root/'data',config,license_manager=self.buyer,collector_factory=FixtureCollector,merchant_factory=FixtureMerchant,start_worker=False)
        with self.service.store() as store:
            p=product('999001');p['category_id']='3045';store.save_product(p,self.root)
            store.authorize('999001','合成测试店铺','synthetic','fixture')

    def tearDown(self):
        self.service.close();super().tearDown()


class LicensedServiceTests(ServiceFixture,unittest.TestCase):
    def test_page_wrapper_blocks_input_and_script_at_expiry(self):
        from pdd_tool.chrome_windows import ChromeWindow
        self.buyer.activate(self.code(1))
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                context=browser.new_context();raw=context.new_page()
                raw.set_content('<input id="title"><script>window.saved=false</script>')
                owner=ChromeWindow(browser,context,operation_guard=self.buyer.require)
                page=owner.wrap(raw)
                field=page.locator('#title');field.fill('before expiry')
                self.timestamp+=2
                with self.assertRaises(ToolError):field.fill('after expiry')
                with self.assertRaises(ToolError):page.evaluate('window.saved=true')
                with self.assertRaises(ToolError):owner.new_page()
                self.assertEqual(raw.locator('#title').input_value(),'before expiry')
                self.assertFalse(raw.evaluate('window.saved'))
                page.close();self.assertTrue(raw.is_closed())
            finally:browser.close()

    def test_unlicensed_direct_operations_never_create_job_or_change_product(self):
        for call in [lambda:self.service.collect(['https://mobile.yangkeduo.com/goods.html?goods_id=999003']),
                     lambda:self.service.preview_edits(['999001'],{'stock':1}),
                     lambda:self.service.delete_products(['999001'],True),
                     lambda:self.service.preview_merchant(['999001'],'fill')]:
            with self.assertRaises(ToolError) as error:call()
            self.assertEqual(error.exception.code,'LICENSE_REQUIRED')
        self.assertFalse(self.service.state()['jobs']);self.assertEqual(len(self.service.state()['products']),1)

    def test_queued_collection_expires_before_execution_and_never_connects(self):
        self.buyer.activate(self.code(1))
        queued=self.service.collect(['https://mobile.yangkeduo.com/goods.html?goods_id=999003'])
        self.timestamp+=2;self.service.run_job(queued['job_id'])
        self.assertFalse(FixtureCollector.calls)
        self.assertEqual(self.service.state()['jobs'][0]['state'],'cancelled')

    def test_running_fill_stops_at_expiry_without_retry_or_save(self):
        self.buyer.activate(self.code(1))
        preview=self.service.preview_merchant(['999001'],'fill')
        queued=self.service.commit_merchant(preview['preview_id'],True)
        def expire(adapter,mode,plan,progress,guard):
            self.timestamp+=2
            progress({'current_stage':'skus'})
            raise AssertionError('must stop before further action')
        FixtureMerchant.hook=expire
        self.service.run_job(queued['job_id'])
        item=self.service.state()['jobs'][0]['items'][0]
        self.assertEqual(item['code'],'LICENSE_EXPIRED');self.assertEqual(item['attempt_count'],1)
        self.assertEqual([m for m,p in FixtureMerchant.calls],['fill'])
        self.assertFalse(self.service.state()['drafts'])

    def test_preview_created_while_valid_cannot_commit_after_expiry(self):
        self.buyer.activate(self.code(1))
        preview=self.service.preview_edits(['999001'],{'stock':5})
        merchant=self.service.preview_merchant(['999001'],'save')
        self.timestamp+=2
        with self.assertRaises(ToolError):self.service.apply_edits(preview['preview_id'])
        with self.assertRaises(ToolError):self.service.commit_merchant(merchant['preview_id'],True)
        self.assertFalse(self.service.state()['jobs'])
        self.assertFalse(self.service.state()['products'][0]['edited'])


class LicenseHTTPTests(ServiceFixture,unittest.TestCase):
    def setUp(self):
        super().setUp();self.server=create_server(self.service,0)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.url=f'http://127.0.0.1:{self.server.server_port}'
        with urllib.request.urlopen(self.url) as response:html=response.read().decode()
        self.token=re.search(r'name="pdd-session" content="([^"]+)"',html)[1]

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();super().tearDown()

    def post(self,path,body):
        with urllib.request.urlopen(urllib.request.Request(self.url+path,data=json.dumps(body).encode(),
                headers={'X-PDD-Token':self.token,'Content-Type':'application/json'})) as response:return json.load(response)

    def test_seller_ui_issues_using_only_expiry(self):
        self.service.license_manager=self.seller
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page();page.route('https://**/*',lambda route:route.abort())
                errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
                page.goto(self.url);page.locator('#license-nav').click()
                expect(page.locator('#license-client')).to_have_count(0)
                expect(page.locator('#license-heading')).to_have_text('卖方管理版')
                with page.expect_request(lambda request:request.url.endswith('/api/license/issue')) as sent:
                    page.locator('#license-issue-button').click()
                self.assertEqual(set(sent.value.post_data_json),{'expires_at'})
                expect(page.locator('#issued-license-code')).not_to_have_value('')
                self.assertTrue(self.buyer.activate(page.locator('#issued-license-code').input_value())['active'])
                self.assertFalse(errors)
            finally:browser.close()

    def test_backend_blocks_before_activation_and_after_expiry_but_accepts_renewal(self):
        for active in [False,True]:
            if active:self.post('/api/license/activate',{'code':self.code(1)});self.timestamp+=2
            with self.assertRaises(urllib.error.HTTPError) as error:self.post('/api/edits/reset',{'goods_ids':['999001']})
            self.assertEqual(error.exception.code,403);error.exception.close()
        self.assertTrue(self.post('/api/license/activate',{'code':self.code(100)})['active'])
        self.post('/api/edits/reset',{'goods_ids':['999001']})
        self.post('/api/license/shop',{'store_name':'新测试店铺'})
        self.assertEqual(self.service.capabilities()['store_name'],'新测试店铺')

    def test_customer_cannot_generate_or_download_customer_package(self):
        with self.assertRaises(urllib.error.HTTPError) as error:self.post('/api/license/issue',{'expires_at':'2099-01-01T00:00:00+00:00'})
        self.assertEqual(json.load(error.exception)['error'],'LICENSE_ISSUER_REQUIRED');error.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(self.url+'/api/license/download',headers={'X-PDD-Token':self.token}))
        self.assertEqual(error.exception.code,400);error.exception.close()

    def test_seller_generates_and_downloads_but_never_exposes_signing_key(self):
        self.seller.package=self.root/'fixture.exe';self.seller.package.write_bytes(b'synthetic-exe')
        self.service.license_manager=self.seller
        result=self.post('/api/license/issue',{'expires_at':'2099-01-01T00:00:00+00:00'})
        self.assertTrue(self.buyer.activate(result['code'])['active'])
        with urllib.request.urlopen(urllib.request.Request(self.url+'/api/license/download',headers={'X-PDD-Token':self.token})) as response:
            self.assertEqual(response.read(),b'synthetic-exe')
        self.assertNotIn('private',json.dumps(self.service.state()))

    def test_h5_activation_expiry_and_renewal_without_real_chrome(self):
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page(viewport={'width':1440,'height':1000})
                page.route('https://**/*',lambda route:route.abort())
                errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
                page.goto(self.url)
                expect(page.locator('#license-dialog')).to_be_visible()
                expect(page.locator('#start-collect')).to_be_disabled()
                expect(page.locator('#license-issuer')).to_be_hidden()
                page.locator('#license-code').fill(self.code(1));page.locator('#license-activate-button').click()
                expect(page.locator('#start-collect')).to_be_enabled()
                self.timestamp+=2
                expect(page.locator('#license-dialog')).to_be_visible(timeout=5000)
                expect(page.locator('#license-message')).to_contain_text('已到期')
                expect(page.locator('#start-collect')).to_be_disabled()
                page.locator('#license-code').fill(self.code(100));page.locator('#license-activate-button').click()
                expect(page.locator('#start-collect')).to_be_enabled()
                self.assertFalse(errors)
            finally:browser.close()
