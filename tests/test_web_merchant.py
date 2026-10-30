"""H5 merchant integration with temporary products and a fixture adapter only."""
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from pdd_tool.core import ToolError, dumps, digest
from pdd_tool.web_service import WebService
from pdd_tool.web_server import create_server
from tests.test_web import product, package_product


class FixtureMerchant:
    calls = []
    hook = None

    def __init__(self, store, name, hosts):
        self.store, self.name = store, name

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def perform(self, mode, plan, *, progress, guard):
        guard()
        self.calls.append((mode, copy.deepcopy(plan)))
        if type(self).hook:
            return type(self).hook(self, mode, plan, progress, guard)
        progress({'current_stage': 'skus', 'current_skus': {'filled_count': 1, 'readback_count': 1, 'expected_count': 1}})
        if mode == 'fill':
            return {'fill': {'pending': [], 'completed': {'skus': {'readback_count': 1}}}, 'draft_saved': False, 'publish_clicked': False}
        return {'verified': True, 'draft_saved': True, 'publish_clicked': False}


class WebMerchantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = Path(self.temp.name) / 'config.json'
        self.config.write_text(dumps({'merchant': {'expected_store_name': '合成测试店铺'}, 'image_hosts': ['img.pddpic.com']}), encoding='utf-8')
        FixtureMerchant.calls = []; FixtureMerchant.hook = None
        self.service = WebService(self.temp.name, self.config, merchant_factory=FixtureMerchant, start_worker=False)
        with self.service.store() as store:
            for goods_id in ['999001', '999002']:
                p = product(goods_id); p['category_id'] = '3045'
                store.save_product(p, self.temp.name)
                store.authorize(goods_id, '合成测试店铺', 'synthetic-only', 'test')

    def tearDown(self):
        self.service.close(); self.temp.cleanup()

    def queue(self, mode='fill', ids=None):
        preview = self.service.preview_merchant(ids or ['999001', '999002'], mode)
        self.assertFalse(preview['errors'])
        return self.service.commit_merchant(preview['preview_id'], True)

    def job(self, job_id):
        return next(j for j in self.service.state()['jobs'] if j['id'] == job_id)

    def test_timeout_message_names_the_stage_and_retains_partial_counts(self):
        from playwright.sync_api import TimeoutError

        def hook(adapter, mode, plan, progress, guard):
            progress({'fill': {'current_stage': 'skus', 'current_skus': {
                'filled_count': 20, 'readback_count': 0, 'expected_count': 64}}})
            raise TimeoutError('synthetic timeout')

        FixtureMerchant.hook = hook
        queued = self.queue(ids=['999001'])
        self.service.run_job(queued['job_id'])
        item = self.job(queued['job_id'])['items'][0]
        self.assertEqual(item['state'], 'failed')
        self.assertIn('填写并核对价格库存', item['message'])
        self.assertIn('填写20', item['message'])
        self.assertIn('0/64', item['message'])
        self.assertIn('等待超时', item['message'])
        self.assertEqual(item['result']['fill']['current_skus']['filled_count'], 20)

    def test_package_edit_prices_are_passed_to_the_merchant_plan_per_sku(self):
        p=package_product();p['category_id']='3045'
        with self.service.store() as store:
            store.save_product(p,self.temp.name)
        preview=self.service.preview_edits(['999001'],{'spec_prices':[
            {'goods_id':'999001','dimension':'款式','value':'单壳','group_price':'5'},
            {'goods_id':'999001','dimension':'款式','value':'单壳+挂绳A','group_price':'7'}]})
        self.service.apply_edits(preview['preview_id'])
        queued=self.queue(ids=['999001']);self.service.run_job(queued['job_id'])
        self.assertEqual(len(FixtureMerchant.calls),1)
        mode,plan=FixtureMerchant.calls[0]
        self.assertEqual(mode,'fill')
        self.assertEqual(len(plan['product']['skus']),4)
        for sku in plan['product']['skus']:
            expected=(500,1180) if sku['specs']['款式']=='单壳' else (700,1480)
            self.assertEqual((sku['group_price_cents'],sku['single_price_cents']),expected)
        with self.service.store() as store:self.assertEqual(store.product('999001')['skus'][0]['group_price_cents'],1080)

    def test_modified_values_go_to_fill_and_source_is_unchanged(self):
        edit = self.service.preview_edits(['999001', '999002'], {'title_enabled': True, 'prefix': '修改后',
                'group_price': '18.80', 'single_price': '21.90', 'stock': 0, 'rename': {'黑色': '曜石黑'}})
        self.service.apply_edits(edit['preview_id'])
        queued = self.queue()
        self.service.run_job(queued['job_id'])
        self.assertEqual(len(FixtureMerchant.calls), 2)
        for mode, plan in FixtureMerchant.calls:
            self.assertEqual(mode, 'fill')
            self.assertTrue(plan['product']['title'].startswith('修改后'))
            sku = plan['product']['skus'][0]
            self.assertEqual((sku['group_price_cents'], sku['single_price_cents'], sku['stock']), (1880, 2190, 0))
            self.assertEqual(sku['specs']['颜色'], '曜石黑')
        self.assertTrue(all(i['state'] == 'filled' for i in self.job(queued['job_id'])['items']))
        with self.service.store() as store:
            self.assertEqual(store.product('999001')['skus'][0]['stock'], 2)
            self.assertEqual(store.db.execute('SELECT count(*) FROM drafts').fetchone()[0], 0)

    def test_preview_is_bound_to_source_edits_rights_and_mode(self):
        preview = self.service.preview_merchant(['999001', '999002'], 'fill')
        edit = self.service.preview_edits(['999002'], {'stock': 9}); self.service.apply_edits(edit['preview_id'])
        with self.assertRaises(ToolError) as error:
            self.service.commit_merchant(preview['preview_id'], True)
        self.assertEqual(error.exception.code, 'MERCHANT_PREVIEW_STALE')
        self.assertFalse(self.service.state()['jobs'])
        new = self.service.preview_merchant(['999001'], 'fill')
        with self.assertRaises(ToolError):
            self.service.commit_drafts(new['preview_id'], True)

    def test_preview_cannot_be_queued_twice_and_does_not_run_without_click(self):
        preview = self.service.preview_merchant(['999001'], 'save')
        self.assertFalse(FixtureMerchant.calls)
        queued = self.service.commit_merchant(preview['preview_id'], True)
        self.assertFalse(FixtureMerchant.calls)
        with self.assertRaises(ToolError):
            self.service.commit_merchant(preview['preview_id'], True)
        self.service.run_job(queued['job_id'])
        self.assertEqual([mode for mode, plan in FixtureMerchant.calls], ['save'])

    def test_queued_edit_change_stops_before_any_merchant_operation(self):
        queued = self.queue()
        edit = self.service.preview_edits(['999001'], {'stock': 3}); self.service.apply_edits(edit['preview_id'])
        self.service.run_job(queued['job_id'])
        # Filling may continue to an unrelated valid item, but never uses a stale plan.
        self.assertEqual([plan['goods_id'] for mode, plan in FixtureMerchant.calls], ['999002'])
        self.assertEqual(self.job(queued['job_id'])['items'][0]['code'], 'MERCHANT_PREVIEW_STALE')

    def test_change_while_filling_is_caught_again_before_save(self):
        def hook(adapter, mode, plan, progress, guard):
            row = adapter.store.db.execute('SELECT source_json FROM products WHERE goods_id=?', (plan['goods_id'],)).fetchone()
            p = json.loads(row[0]); p['title'] = '排队后变化'
            adapter.store.save_product(p, self.temp.name)
            guard()
            raise AssertionError('must not reach save')
        FixtureMerchant.hook = hook
        queued = self.queue('save'); self.service.run_job(queued['job_id'])
        self.assertLessEqual(len(FixtureMerchant.calls), 2)
        self.assertEqual(self.job(queued['job_id'])['items'][0]['code'], 'MERCHANT_PREVIEW_STALE')
        self.assertIn(self.job(queued['job_id'])['items'][1]['state'], ['blocked','failed'])

    def test_unknown_save_stops_batch_and_preserves_progress(self):
        def hook(adapter, mode, plan, progress, guard):
            progress({'save_click_dispatched': True, 'status': 'submitting'})
            raise ToolError('DRAFT_RESULT_UNKNOWN', '合成保存结果不明')
        FixtureMerchant.hook = hook
        queued = self.queue('save'); self.service.run_job(queued['job_id'])
        job = self.job(queued['job_id'])
        self.assertLessEqual(len(FixtureMerchant.calls), 2)
        self.assertTrue(job['items'][0]['result']['save_click_dispatched'])
        self.assertIn(job['items'][1]['state'], ['blocked','failed'])
        with self.assertRaises(ToolError): self.service.retry(queued['job_id'])

    def test_pending_form_is_shown_as_needs_review_not_verified(self):
        FixtureMerchant.hook = lambda *args: {'fill': {'pending': ['材质未选中']}, 'draft_saved': False}
        queued = self.queue(); self.service.run_job(queued['job_id'])
        job = self.job(queued['job_id'])
        self.assertEqual(job['state'], 'completed_with_errors')
        self.assertEqual(job['items'][0]['state'], 'needs_review')
        self.assertIn('材质未选中', job['items'][0]['result']['fill']['pending'])

    def test_cancel_and_security_stop_do_not_process_the_next_item(self):
        queued = self.queue(); self.service.cancel(queued['job_id']); self.service.run_job(queued['job_id'])
        self.assertFalse(FixtureMerchant.calls)
        def blocked(*args): raise ToolError('SECURITY_CHALLENGE', '合成验证提示')
        FixtureMerchant.hook = blocked
        queued = self.queue(); self.service.run_job(queued['job_id'])
        self.assertLessEqual(len(FixtureMerchant.calls), 2)
        self.assertTrue(all(i['state'] == 'blocked' for i in self.job(queued['job_id'])['items']))

    def test_authorization_is_explicit_and_keeps_existing_records(self):
        with self.service.store() as store:
            store.db.execute('DELETE FROM rights WHERE goods_id="999002"'); store.db.commit()
        preview = self.service.preview_merchant(['999001', '999002'], 'fill')
        self.assertEqual([e['goods_id'] for e in preview['errors']], ['999002'])
        preview = self.service.preview_merchant(['999001', '999002'], 'fill', True)
        self.assertFalse(preview['errors'])
        with self.service.store() as store:
            self.assertEqual(store.require_rights('999001')['note'], 'synthetic-only')
            self.assertEqual(store.require_rights('999002')['store_name'], '合成测试店铺')

    def test_removed_modes_reject_previews_and_old_preview_submission(self):
        for mode in ['check','verify']:
            with self.subTest(mode=mode):
                with self.assertRaises(ToolError) as error:
                    self.service.preview_merchant(['999001'],mode)
                self.assertEqual(error.exception.code,'MERCHANT_MODE_INVALID')
                preview=self.service.preview_merchant(['999001'],'fill')
                with self.service.store() as store:
                    row=store.db.execute('SELECT payload_json FROM web_previews WHERE id=?',(preview['preview_id'],)).fetchone()
                    payload=json.loads(row[0]);payload['mode']=mode
                    store.db.execute('UPDATE web_previews SET payload_json=? WHERE id=?',(dumps(payload),preview['preview_id']));store.db.commit()
                with self.assertRaises(ToolError) as error:
                    self.service.commit_merchant(preview['preview_id'],True)
                self.assertEqual(error.exception.code,'MERCHANT_MODE_INVALID')
        self.assertFalse(self.service.state()['jobs'])
        self.assertFalse(FixtureMerchant.calls)

    def test_old_removed_jobs_cannot_reach_browser(self):
        for mode in ['check','verify']:
            queued=self.service._create_job('merchant_check' if mode=='check' else 'verify',
                [{'input':'999001','goods_id':'999001'}],{'mode':mode,'plans':[]})
            self.service.run_job(queued['job_id'])
            item=self.job(queued['job_id'])['items'][0]
            self.assertEqual(item['state'],'blocked')
            self.assertEqual(item['code'],'MERCHANT_MODE_INVALID')
        self.assertFalse(FixtureMerchant.calls)

    def test_save_still_runs_with_automatic_readback(self):
        queued=self.queue('save',['999001']);self.service.run_job(queued['job_id'])
        item=self.job(queued['job_id'])['items'][0]
        self.assertEqual(item['state'],'verified')
        self.assertTrue(item['result']['verified'])
        self.assertEqual([mode for mode,plan in FixtureMerchant.calls],['save'])

    def test_h5_buttons_queue_fill_without_any_save(self):
        from playwright.sync_api import sync_playwright, expect
        server = create_server(self.service, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={'width': 1440, 'height': 1000})
                    page.route('https://**/*', lambda route: route.abort())
                    errors = []; page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(f'http://127.0.0.1:{server.server_port}')
                    expect(page.locator('#check-products, #verify')).to_have_count(0)
                    expect(page.get_by_role('button',name='检查已填页面',exact=True)).to_have_count(0)
                    expect(page.get_by_role('button',name='重新核验草稿',exact=True)).to_have_count(0)
                    page.locator('[data-select="999001"]').check()
                    page.locator('#fill-products').click()
                    expect(page.locator('#workflow-title')).to_have_text('批量填写 · 不保存')
                    expect(page.locator('#confirm-drafts')).to_be_enabled()
                    page.locator('[data-plan]').click()
                    expect(page.locator('.plan-content')).to_contain_text('合成测试店铺')
                    page.locator('#confirm-drafts').click()
                    expect(page.locator('#draft-dialog')).not_to_be_visible()
                    job = self.service.state()['jobs'][0]
                    self.assertEqual(job['kind'], 'merchant_fill')
                    self.service.run_job(job['id'])
                    page.reload()
                    expect(page.locator('#job-list')).to_contain_text('已填写未保存')
                    expect(page.locator('[data-select="999001"]').locator('xpath=ancestor::tr')).to_contain_text('已填写未保存')
                    page.set_viewport_size({'width': 390, 'height': 844})
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 391)
                    self.assertFalse(errors)
                    self.assertEqual([mode for mode, plan in FixtureMerchant.calls], ['fill'])
                finally: browser.close()
        finally:
            server.shutdown(); server.server_close(); thread.join()
