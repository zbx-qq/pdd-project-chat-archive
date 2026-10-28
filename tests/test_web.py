"""H5 integration tests: isolated SQLite, fixture collectors, loopback HTTP only."""
import copy
import json
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from pdd_tool.core import Store, ToolError, dumps
from pdd_tool.web_service import WebService, apply_rules
from pdd_tool.web_server import create_server


def product(goods_id='999001'):
    return {'goods_id':goods_id,'title':'本地合成测试商品 '+goods_id,
            'main_images':['https://img.pddpic.com/test-main.png'],
            'detail_images':['https://img.pddpic.com/test-detail.png'],
            'sku_images':['https://img.pddpic.com/test-sku.png'],
            'category_id':'test','attributes':None,'live_mapping_validated':False,
            'skus':[{'source_sku_id':'test-'+goods_id,'specs':{'颜色':'黑色','型号':'Model A'},
                     'price_cents':397,'group_price_cents':397,'single_price_cents':1299,
                     'stock':2,'image_url':'https://img.pddpic.com/test-sku.png',
                     'source_spec_ids':{'型号':{'key_id':1,'value_id':2}}}]}


class FixtureCollector:
    calls=[]
    def __init__(self,store):self.store=store
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def collect(self,url,source):
        from pdd_tool.core import parse_link
        self.calls.append(url)
        link=self.store.add_link(url,source)
        result=product(link['goods_id'] or '999001')
        self.store.resolve(link['id'],result['goods_id'],'partial','synthetic fixture')
        self.store.save_product(result,self.store.root)
        return result


class WebServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        FixtureCollector.calls=[]
        self.service=WebService(self.temp.name,collector_factory=FixtureCollector,start_worker=False)
        with self.service.store() as store:
            store.save_product(product('999001'),self.temp.name)
            store.save_product(product('999002'),self.temp.name)

    def tearDown(self):
        self.service.close();self.temp.cleanup()

    def test_batch_collect_invalid_and_duplicate_links_have_separate_results(self):
        result=self.service.collect('https://mobile.yangkeduo.com/goods.html?goods_id=999003\nhttps://mobile.yangkeduo.com/goods.html?goods_id=999003&tracking=omitted\nnot-a-link\nhttps://mobile.yangkeduo.com/goods2.html?goods_id=999004')
        self.service.run_job(result['job_id'])
        job=self.service.state()['jobs'][0]
        self.assertEqual([i['state'] for i in job['items']],['collected','skipped','failed','collected'])
        self.assertEqual(len(FixtureCollector.calls),2)
        self.assertEqual(len(self.service.state()['products']),4)
        self.assertNotIn('tracking',job['items'][0]['input'])

    def test_security_challenge_stops_the_rest_of_the_batch(self):
        class BlockedCollector(FixtureCollector):
            def collect(self,url,source):
                self.calls.append(url)
                raise ToolError('SECURITY_CHALLENGE','需要人工安全验证。')
        self.service.collector_factory=BlockedCollector
        job=self.service.collect(['https://mobile.yangkeduo.com/goods.html?goods_id=999003',
                                  'https://mobile.yangkeduo.com/goods.html?goods_id=999004'])
        self.service.run_job(job['job_id'])
        self.assertLessEqual(len(FixtureCollector.calls),2)
        self.assertEqual([i['state'] for i in self.service.state()['jobs'][0]['items']],['blocked','blocked'])

    def test_batch_edit_preview_then_apply_preserves_original_and_accepts_zero(self):
        preview=self.service.preview_edits(['999001','999002'],{'group_price':'19.90','single_price':'23.50','stock':0})
        with self.service.store() as store:
            self.assertFalse(store.db.execute('SELECT edited_json FROM products WHERE goods_id="999001"').fetchone()[0])
        self.assertEqual(self.service.apply_edits(preview['preview_id'])['applied'],2)
        with self.service.store() as store:
            for goods_id in ['999001','999002']:
                original=store.product(goods_id);edited=store.product(goods_id,True)
                self.assertEqual(original['skus'][0]['stock'],2)
                self.assertEqual(edited['skus'][0]['stock'],0)
                self.assertEqual(edited['skus'][0]['group_price_cents'],1990)
                self.assertEqual(edited['skus'][0]['single_price_cents'],2350)
                self.assertEqual(original['title'],edited['title'])
        with self.assertRaises(ToolError):self.service.apply_edits(preview['preview_id'])

    def test_stale_preview_rolls_back_the_entire_batch(self):
        preview=self.service.preview_edits(['999001','999002'],{'stock':8})
        with self.service.store() as store:
            changed=product('999002');changed['title']='来源已变化'
            store.save_product(changed,self.temp.name)
        with self.assertRaises(ToolError) as error:self.service.apply_edits(preview['preview_id'])
        self.assertEqual(error.exception.code,'EDIT_STALE')
        with self.service.store() as store:
            self.assertTrue(all(r[0] is None for r in store.db.execute('SELECT edited_json FROM products')))

    def test_price_only_does_not_truncate_title_and_new_model_does_not_inherit_ids(self):
        original=product();original['title']='长标题'*30
        edited=apply_rules(original,{'single_price':'8.88','models':['Model B']})
        self.assertEqual(edited['title'],original['title'])
        self.assertIsNone(edited['skus'][1]['stock'])
        self.assertIsNone(edited['skus'][1]['image_url'])
        self.assertIsNone(edited['skus'][1]['source_spec_ids']['型号']['value_id'])
        self.assertEqual(edited['skus'][1]['single_price_cents'],888)
        self.assertEqual(original['skus'][0]['source_spec_ids']['型号']['value_id'],2)

    def test_unavailable_draft_is_explicit_not_a_fake_success(self):
        result=self.service.preview_drafts(['999001','999002'],'','')
        self.assertFalse(result['items']);self.assertEqual(len(result['errors']),2)
        self.assertFalse(self.service.capabilities()['draft_ready'])
        with self.assertRaises(ToolError):self.service.commit_drafts(result['preview_id'],True)
        self.assertFalse(self.service.state()['drafts'])
        self.assertFalse(self.service.state()['jobs'])

    def test_cancel_before_start_does_not_connect(self):
        result=self.service.collect('https://mobile.yangkeduo.com/goods.html?goods_id=999003')
        self.service.cancel(result['job_id']);self.service.run_job(result['job_id'])
        self.assertFalse(FixtureCollector.calls)
        self.assertEqual(self.service.state()['jobs'][0]['state'],'cancelled')

    def test_restart_does_not_replay_queued_jobs(self):
        self.service.collect('https://mobile.yangkeduo.com/goods.html?goods_id=999003')
        self.service.close()
        replacement=WebService(self.temp.name,collector_factory=FixtureCollector,start_worker=False)
        self.assertEqual(replacement.state()['jobs'][0]['state'],'interrupted')
        self.assertTrue(replacement.queue.empty());replacement.close()


class H5HTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.service=WebService(self.temp.name,collector_factory=FixtureCollector,start_worker=False)
        with self.service.store() as store:
            store.save_product(product(),self.temp.name)
        self.server=create_server(self.service,0)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.url=f'http://127.0.0.1:{self.server.server_port}'
        with urllib.request.urlopen(self.url) as response:html=response.read().decode()
        self.token=re.search(r'name="pdd-session" content="([^"]+)"',html)[1]

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.service.close();self.temp.cleanup()

    def test_api_requires_local_host_origin_and_page_session(self):
        for headers in [{},{'X-PDD-Token':self.token,'Origin':'https://untrusted.example'},
                        {'X-PDD-Token':self.token,'Host':'untrusted.example'}]:
            with self.subTest(headers=list(headers)),self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(self.url+'/api/state',headers=headers))
            self.assertEqual(error.exception.code,403)
            error.exception.close()
        with urllib.request.urlopen(urllib.request.Request(self.url+'/api/state',headers={'X-PDD-Token':self.token})) as response:
            self.assertEqual(json.load(response)['counts']['products'],1)

    def test_h5_buttons_apply_actual_edit_through_http(self):
        from playwright.sync_api import sync_playwright, expect
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(headless=True)
            try:
                page=browser.new_page(viewport={'width':1440,'height':1100})
                page.route('https://**/*',lambda route:route.abort())
                errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
                page.goto(self.url)
                page.locator('[data-select="999001"]').check()
                page.get_by_role('button',name='批量修改',exact=True).click()
                page.locator('#group-price').fill('19.90');page.locator('#stock').fill('0')
                page.get_by_role('button',name='预览修改',exact=True).click()
                page.locator('#apply-edit').wait_for(state='visible')
                expect(page.locator('#apply-edit')).to_be_enabled()
                page.locator('#apply-edit').click()
                expect(page.locator('#edit-dialog')).not_to_be_visible()
                with self.service.store() as store:
                    self.assertEqual(store.product('999001',True)['skus'][0]['stock'],0)
                    self.assertEqual(store.product('999001',True)['skus'][0]['group_price_cents'],1990)
                page.locator('#save-drafts').click()
                page.locator('.error-box').wait_for()
                self.assertTrue(page.locator('#confirm-drafts').is_disabled())
                self.assertIn('尚未接通',page.locator('#draft-content').inner_text())
                page.locator('[data-close="draft-dialog"]').click()
                page.set_viewport_size({'width':390,'height':844})
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'),391)
                self.assertFalse(errors)
            finally:browser.close()


if __name__=='__main__':unittest.main()
