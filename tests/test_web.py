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


def package_product(goods_id='999001'):
    p=product(goods_id)
    template=p['skus'][0]
    p['skus']=[]
    for style,group,single in [('单壳',1080,1180),('单壳+挂绳A',1380,1480)]:
        for model in ['Model A','Model B']:
            sku=copy.deepcopy(template)
            sku.update(specs={'款式':style,'型号':model},price_cents=group,
                       group_price_cents=group,single_price_cents=single)
            p['skus'].append(sku)
    return p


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

    def test_collect_and_retry_keep_legacy_link_labels_without_source_choice(self):
        from pdd_tool.web_service import clean_link
        urls=[clean_link('https://mobile.yangkeduo.com/goods.html?goods_id='+goods_id) for goods_id in ['999003','999004']]
        with self.service.store() as store:
            for url,source in zip(urls,['own','external']):store.add_link(url,source)
        queued=self.service.collect(urls)
        self.service.run_job(queued['job_id'])
        self.assertTrue(all(i['state']=='collected' for i in self.service.state()['jobs'][0]['items']))
        with self.service.store() as store:
            self.assertEqual([store.db.execute('SELECT source FROM links WHERE original_url=?',(url,)).fetchone()[0] for url in urls],['own','external'])
            store.db.execute("UPDATE web_items SET state='failed' WHERE job_id=?",(queued['job_id'],));store.db.commit()
        retried=self.service.retry(queued['job_id']);self.service.run_job(retried['job_id'])
        job=next(j for j in self.service.state()['jobs'] if j['id']==retried['job_id'])
        self.assertTrue(all(i['state']=='collected' for i in job['items']))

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

    def test_package_prices_are_scoped_to_goods_and_leave_other_values_unchanged(self):
        original=package_product()
        with self.service.store() as store:
            store.save_product(original,self.temp.name)
            original=store.product('999001')
        rules={'spec_prices':[
            {'goods_id':'999001','dimension':'款式','value':'单壳','group_price':'5'},
            {'goods_id':'999001','dimension':'款式','value':'单壳+挂绳A','group_price':'7'}]}
        preview=self.service.preview_edits(['999001','999002'],rules)
        self.assertFalse(preview['errors'])
        change=preview['items'][0]['spec_price_changes']
        self.assertEqual([c['sku_count'] for c in change],[2,2])
        self.assertEqual(change[0]['before_group_price'],[1080,1080])
        self.assertEqual(change[0]['after_group_price'],[500,500])
        self.assertEqual(change[1]['after_single_price'],[1480,1480])
        with self.service.store() as store:
            self.assertEqual(store.product('999001'),original)
            self.assertFalse(store.db.execute("select edited_json from products where goods_id='999001'").fetchone()[0])
        self.service.apply_edits(preview['preview_id'])
        with self.service.store() as store:
            for sku in store.product('999001',True)['skus']:
                group,single=(500,1180) if sku['specs']['款式']=='单壳' else (700,1480)
                self.assertEqual((sku['group_price_cents'],sku['price_cents'],sku['single_price_cents'],sku['stock']),(group,group,single,2))
            self.assertEqual(store.product('999001'),original)
            self.assertEqual(store.product('999002',True)['skus'][0]['group_price_cents'],397)

    def test_package_prices_support_rename_and_new_models_without_inventing_stock(self):
        result=apply_rules(package_product(),{'rename':{'单壳':'基础款'},'models':['Model C'],'spec_prices':[
            {'goods_id':'999001','dimension':'款式','value':'单壳','group_price':'5','single_price':'6'},
            {'goods_id':'999001','dimension':'款式','value':'单壳+挂绳A','group_price':'7'}]})
        self.assertEqual(len(result['skus']),6)
        for sku in result['skus']:
            if sku['specs']['款式']=='基础款':
                self.assertEqual((sku['group_price_cents'],sku['single_price_cents']),(500,600))
            else:self.assertEqual(sku['group_price_cents'],700)
            if sku.get('is_new'):self.assertIsNone(sku['stock'])

    def test_single_package_single_price_edit_keeps_other_packages_and_group_prices(self):
        original=package_product()
        edited=apply_rules(original,{'spec_prices':[
            {'goods_id':'999001','dimension':'款式','value':'单壳+挂绳A','single_price':'16'}]})
        for before,after in zip(original['skus'],edited['skus']):
            self.assertEqual(before['group_price_cents'],after['group_price_cents'])
            self.assertEqual(after['single_price_cents'],1600 if after['specs']['款式']=='单壳+挂绳A' else before['single_price_cents'])

    def test_package_price_rules_reject_missing_groups_invalid_prices_and_conflicts(self):
        first={'goods_id':'999001','dimension':'款式','value':'单壳','group_price':'5'}
        cases=[({'spec_prices':[{**first,'value':'不存在'}]},'EDIT_SPEC_PRICE_NOT_FOUND'),
               ({'spec_prices':[{**first,'group_price':'0'}]},'INVALID_PRICE'),
               ({'spec_prices':[{**first,'single_price':'1.001'}]},'INVALID_PRICE'),
               ({'spec_prices':[first,first]},'EDIT_SPEC_PRICE_CONFLICT'),
               ({'spec_prices':[first],'group_price':'3'},'EDIT_PRICE_MODE_CONFLICT'),
               ({'spec_prices':[first,{'goods_id':'999001','dimension':'型号','value':'Model A','group_price':'6'}]},'EDIT_SPEC_PRICE_CONFLICT')]
        for rules,code in cases:
            with self.subTest(code=code),self.assertRaises(ToolError) as error:apply_rules(package_product(),rules)
            self.assertEqual(error.exception.code,code)
        with self.assertRaises(ToolError) as error:self.service.preview_edits(['999002'],{'spec_prices':[first]})
        self.assertEqual(error.exception.code,'EDIT_SPEC_PRICE_SCOPE')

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
    def test_h5_collects_without_source_choice(self):
        from playwright.sync_api import sync_playwright,expect
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page()
                page.route('https://**/*',lambda route:route.abort())
                errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
                page.goto(self.url)
                expect(page.locator('#source')).to_have_count(0)
                page.locator('#links').fill('https://mobile.yangkeduo.com/goods.html?goods_id=999003')
                with page.expect_request(lambda request:request.url.endswith('/api/collect')) as request:
                    page.locator('#start-collect').click()
                self.assertEqual(set(request.value.post_data_json),{'urls'})
                expect(page.locator('#job-list')).to_contain_text('批量采集')
                job=self.service.state()['jobs'][0];self.service.run_job(job['id'])
                self.assertEqual(self.service.state()['jobs'][0]['items'][0]['state'],'collected')
                self.assertFalse(errors)
            finally:browser.close()

    def test_removed_verify_endpoint_and_check_mode_do_not_queue_jobs(self):
        for path,body,status in [('/api/verify',{'goods_ids':['999001']},404),
                                 ('/api/merchant/preview',{'goods_ids':['999001'],'mode':'check'},400)]:
            with self.subTest(path=path),self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(self.url+path,data=json.dumps(body).encode(),
                    headers={'X-PDD-Token':self.token,'Content-Type':'application/json'}))
            self.assertEqual(error.exception.code,status)
            error.exception.close()
        self.assertFalse(self.service.state()['jobs'])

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

    def test_h5_edits_two_package_prices_and_keeps_single_prices_and_source(self):
        from playwright.sync_api import sync_playwright,expect
        original=package_product()
        with self.service.store() as store:
            store.save_product(original,self.temp.name)
            original=store.product('999001')
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page(viewport={'width':1440,'height':1100})
                page.route('https://**/*',lambda route:route.abort())
                errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
                page.goto(self.url)
                page.locator('[data-select="999001"]').check()
                page.locator('#batch-edit').click()
                expect(page.locator('#spec-price-mode')).to_be_checked()
                expect(page.locator('#spec-price-fields')).to_be_visible()
                basic=page.locator('tr[data-price-value="单壳"] [data-spec-price="group_price"]')
                strap=page.locator('tr[data-price-value="单壳+挂绳A"] [data-spec-price="group_price"]')
                basic.fill('5');strap.fill('7')
                # Switching the grouping does not discard the pending package edits.
                dimension=page.locator('[data-price-dimension-select="999001"]')
                dimension.select_option('型号');dimension.select_option('款式')
                expect(basic).to_have_value('5');expect(strap).to_have_value('7')
                page.get_by_role('button',name='预览修改',exact=True).click()
                expect(page.locator('#apply-edit')).to_be_enabled()
                expect(page.locator('#edit-preview')).to_contain_text('¥10.80 → ¥5.00')
                expect(page.locator('#edit-preview')).to_contain_text('¥13.80 → ¥7.00')
                with self.service.store() as store:self.assertFalse(store.db.execute("select edited_json from products where goods_id='999001'").fetchone()[0])
                page.locator('#apply-edit').click()
                expect(page.locator('#edit-dialog')).not_to_be_visible()
                with self.service.store() as store:
                    self.assertEqual(store.product('999001'),original)
                    for sku in store.product('999001',True)['skus']:
                        group,single=(500,1180) if sku['specs']['款式']=='单壳' else (700,1480)
                        self.assertEqual((sku['group_price_cents'],sku['single_price_cents']),(group,single))
                page.locator('[data-detail="999001"]').first.click()
                expect(page.locator('#detail-content')).to_contain_text('正在查看修改稿')
                expect(page.locator('.sku-table')).to_contain_text('¥7.00')
                page.locator('[data-close="detail-dialog"]').click()
                page.set_viewport_size({'width':390,'height':844})
                page.locator('#batch-edit').click()
                expect(page.locator('#spec-price-mode')).to_be_checked()
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'),391)
                self.assertFalse(errors)
            finally:browser.close()

    def test_h5_discards_a_delayed_preview_after_the_price_is_changed(self):
        from playwright.sync_api import sync_playwright,expect
        with self.service.store() as store:store.save_product(package_product(),self.temp.name)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page()
                page.route('https://**/*',lambda route:route.abort())
                pending=[]
                page.route('**/api/edits/preview',lambda route:pending.append(route))
                page.goto(self.url)
                page.locator('[data-select="999001"]').check();page.locator('#batch-edit').click()
                field=page.locator('tr[data-price-value="单壳"] [data-spec-price="group_price"]')
                field.fill('5');page.get_by_role('button',name='预览修改',exact=True).click()
                page.wait_for_timeout(100)
                self.assertEqual(len(pending),1)
                field.fill('6')
                response=pending[0].fetch()
                pending[0].fulfill(response=response)
                page.wait_for_timeout(200)
                expect(page.locator('#apply-edit')).to_be_disabled()
                expect(page.locator('#edit-preview')).to_be_hidden()
                with self.service.store() as store:self.assertFalse(store.db.execute("select edited_json from products where goods_id='999001'").fetchone()[0])
            finally:browser.close()


if __name__=='__main__':unittest.main()
