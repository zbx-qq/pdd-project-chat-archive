"""Delete synthetic local products only; never call merchant/browser adapters."""
import json
import re
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from pdd_tool.core import ToolError
from pdd_tool.web_service import WebService
from pdd_tool.web_server import create_server
from tests.test_web import product, FixtureCollector


class ProductDeleteTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.service=WebService(self.temp.name,start_worker=False)
        with self.service.store() as store:
            for goods_id in ['999001','999002']:store.save_product(product(goods_id),self.temp.name)

    def tearDown(self):
        self.service.close();self.temp.cleanup()

    def test_deletes_local_product_and_edit_but_preserves_history_cache_rights_and_draft_lock(self):
        edit=self.service.preview_edits(['999001'],{'stock':0})
        self.service.apply_edits(edit['preview_id'])
        with self.service.store() as store:
            store.authorize('999001','fixture shop','fixture authorization','fixture user')
            store.db.execute("INSERT INTO assets VALUES('999001','fixture-url','fixture-path','fixture-hash')")
            store.db.execute("INSERT INTO drafts(store_id,goods_id,payload_hash,payload_json,state,updated_at) VALUES('fixture-shop','999001','fixture-hash','{}','outcome_unknown','fixture-time')")
            store.db.commit()
        job=self.service._create_job('merchant_fill',[{'input':'999001','goods_id':'999001','state':'failed'}],{})
        with self.service.store() as store:
            store.db.execute("UPDATE web_jobs SET state='completed_with_errors' WHERE id=?",(job['job_id'],));store.db.commit()
        result=self.service.delete_products(['999001'],True)
        self.assertEqual(result,{'deleted':1,'goods_ids':['999001'],'remote_modified':False})
        self.assertEqual([p['goods_id'] for p in self.service.state()['products']],['999002'])
        self.assertEqual(self.service.state()['jobs'][0]['items'][0]['goods_id'],'999001')
        with self.service.store() as store:
            for table in ['assets','rights','drafts']:
                self.assertEqual(store.db.execute(f'SELECT COUNT(*) FROM {table} WHERE goods_id=?',('999001',)).fetchone()[0],1)
            self.assertEqual(store.db.execute('SELECT state FROM drafts').fetchone()[0],'outcome_unknown')
        with self.assertRaises(ToolError):self.service.product('999001')
        self.assertEqual(self.service.delete_products(['999001'],True)['deleted'],0)

    def test_active_product_blocks_whole_batch_but_unrelated_product_can_be_deleted(self):
        self.service._create_job('merchant_fill',[{'input':'999001','goods_id':'999001'}],{})
        with self.assertRaises(ToolError) as error:self.service.delete_products(['999001','999002'],True)
        self.assertEqual(error.exception.code,'PRODUCT_DELETE_BUSY')
        self.assertEqual(len(self.service.state()['products']),2)
        self.assertEqual(self.service.delete_products(['999002'],True)['deleted'],1)

    def test_collection_in_progress_prevents_delete_until_product_identity_is_known(self):
        self.service.collect(['https://mobile.yangkeduo.com/goods.html?goods_id=999003'])
        with self.assertRaises(ToolError) as error:self.service.delete_products(['999001'],True)
        self.assertEqual(error.exception.code,'PRODUCT_DELETE_BUSY')
        self.assertEqual(len(self.service.state()['products']),2)

    def test_only_affected_previews_are_invalidated_even_after_identical_recollection(self):
        first=self.service.preview_edits(['999001'],{'stock':0})
        other=self.service.preview_edits(['999002'],{'stock':0})
        self.service.delete_products(['999001'],True)
        with self.service.store() as store:store.save_product(product('999001'),self.temp.name)
        with self.assertRaises(ToolError) as error:self.service.apply_edits(first['preview_id'])
        self.assertEqual(error.exception.code,'PREVIEW_EXPIRED')
        self.assertEqual(self.service.apply_edits(other['preview_id'])['applied'],1)

    def test_confirmation_and_batch_limits_are_checked(self):
        for confirmed in [None,False,1,'true']:
            with self.subTest(confirmed=confirmed),self.assertRaises(ToolError):self.service.delete_products(['999001'],confirmed)
        with self.assertRaises(ToolError):self.service.delete_products([str(999000+i) for i in range(11)],True)
        self.assertEqual(len(self.service.state()['products']),2)


class DeleteH5Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.service=WebService(self.temp.name,collector_factory=FixtureCollector,start_worker=False)
        with self.service.store() as store:
            for goods_id in ['999001','999002','999003']:store.save_product(product(goods_id),self.temp.name)
        self.server=create_server(self.service,0)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.url=f'http://127.0.0.1:{self.server.server_port}'
        with urllib.request.urlopen(self.url) as response:html=response.read().decode()
        self.token=re.search(r'name="pdd-session" content="([^"]+)"',html)[1]

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.service.close();self.temp.cleanup()

    def test_delete_endpoint_requires_page_session_and_confirmation(self):
        data=json.dumps({'goods_ids':['999001'],'confirmed':True}).encode()
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(self.url+'/api/products/delete',data=data,headers={'Content-Type':'application/json'}))
        self.assertEqual(error.exception.code,403);error.exception.close()
        with urllib.request.urlopen(urllib.request.Request(self.url+'/api/products/delete',data=data,
               headers={'Content-Type':'application/json','X-PDD-Token':self.token,'Origin':self.url})) as response:
            self.assertEqual(json.load(response)['deleted'],1)

    def test_row_delete_cancel_and_confirm_then_batch_delete_update_actual_database(self):
        from playwright.sync_api import sync_playwright,expect
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page(viewport={'width':1440,'height':1050})
                page.add_init_script("window.confirm = () => { throw new Error('Native confirmation must not be used'); };")
                page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(self.url+'/') else route.abort())
                page.goto(self.url)
                expect(page.locator('#product-rows tr')).to_have_count(3)
                button=page.get_by_role('button',name='删除商品 999001',exact=True)
                requests=[]
                page.on('request',lambda request:requests.append(request) if request.url.endswith('/api/products/delete') else None)
                button.click()
                expect(page.locator('#delete-dialog')).to_be_visible()
                expect(page.locator('#delete-summary')).to_have_text('确定删除商品 999001？')
                page.locator('#cancel-delete').click()
                expect(page.locator('#delete-dialog')).not_to_be_visible()
                self.assertEqual(requests,[])
                self.assertEqual(len(self.service.state()['products']),3)
                button.click();page.keyboard.press('Escape')
                expect(page.locator('#delete-dialog')).not_to_be_visible()
                self.assertEqual(requests,[])
                button.click();page.locator('#confirm-delete').click()
                expect(page.locator('#product-rows tr')).to_have_count(2)
                expect(page.locator('#delete-dialog')).not_to_be_visible()
                with self.service.store() as store:self.assertIsNone(store.db.execute("SELECT 1 FROM products WHERE goods_id='999001'").fetchone())
                page.locator('#select-all').check()
                expect(page.locator('#selected-count')).to_have_text('已选 2 / 10 件')
                page.locator('#delete-products').click()
                expect(page.locator('#delete-summary')).to_have_text('确定删除选中的 2 件商品？')
                page.locator('#confirm-delete').click()
                expect(page.locator('#product-rows tr')).to_have_count(0)
                expect(page.locator('#selected-count')).to_have_text('已选 0 / 10 件')
                expect(page.locator('#product-empty')).to_be_visible()
                self.assertEqual(self.service.state()['counts']['products'],0)
                page.reload();expect(page.locator('#product-rows tr')).to_have_count(0)
            finally:browser.close()

    def test_failed_delete_keeps_confirmation_and_shows_backend_reason(self):
        from playwright.sync_api import sync_playwright,expect
        self.service._create_job('merchant_fill',[{'input':'999001','goods_id':'999001'}],{})
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page()
                page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(self.url+'/') else route.abort())
                page.goto(self.url)
                page.get_by_role('button',name='删除商品 999001',exact=True).click()
                page.locator('#confirm-delete').click()
                expect(page.locator('#delete-error')).to_contain_text('还在任务中')
                expect(page.locator('#delete-dialog')).to_be_visible()
                expect(page.locator('#confirm-delete')).to_be_enabled()
                expect(page.locator('#product-rows tr')).to_have_count(3)
                self.assertEqual(len(self.service.state()['products']),3)
                page.locator('#cancel-delete').click()
                expect(page.locator('#delete-dialog')).not_to_be_visible()
            finally:browser.close()

    def test_pending_delete_blocks_double_submit_and_dismissal(self):
        from playwright.sync_api import sync_playwright,expect
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page()
                page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(self.url+'/') else route.abort())
                pending=[]
                page.route('**/api/products/delete',lambda route:pending.append(route))
                page.goto(self.url)
                page.get_by_role('button',name='删除商品 999001',exact=True).click()
                page.locator('#confirm-delete').click()
                expect(page.locator('#confirm-delete')).to_be_disabled()
                expect(page.locator('#cancel-delete')).to_be_disabled()
                expect(page.locator('#close-delete')).to_be_disabled()
                page.keyboard.press('Escape')
                expect(page.locator('#delete-dialog')).to_be_visible()
                page.evaluate('confirmDeleteProducts()')
                self.assertEqual(len(pending),1)
                pending[0].continue_()
                expect(page.locator('#product-rows tr')).to_have_count(2)
                expect(page.locator('#delete-dialog')).not_to_be_visible()
            finally:browser.close()
