"""Draft save state transitions on mocks and intercepted local UI fixtures."""
import copy
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import merchant_draft
from pdd_tool.core import Store, ToolError
from pdd_tool.merchant_draft_flow import (IMAGE_IDENTITIES, browser_store_key, draft_link,
    field_snapshot, preflight, query_draft_box, save_current_draft, verify_browser_draft)
from tests.test_merchant_adapter import virtual_fixture
from tests.test_merchant_spec_images import png


class DraftStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.prepared = {'goods_id': '999999', 'expected_store': '合成测试店铺',
                         'product': {'title': '合成测试商品'}, 'dimensions': {'颜色': ['A']}}
        self.store.authorize('999999', '合成测试店铺', 'synthetic-only', 'test')
        self.snapshot = {'title': '合成测试商品', 'attributes': {'材质': ['合成值']},
                         'main_images': ['https://images.example/main.png'], 'sku_readback_count': 2}
        self.page = MagicMock()
        self.listing = MagicMock()
        self.reopened = MagicMock()
        self.url = 'https://mms.pinduoduo.com/goods/goods_add/index?draft_id=synthetic1'
        self.reopened.url = self.url
        self.reopened.goto.return_value.status = 200
        self.page.context.new_page.side_effect = [self.listing, self.reopened]
        self.button = self.page.get_by_role.return_value
        self.button.count.return_value = 1
        self.button.is_enabled.return_value = True
        self.rows = MagicMock()
        self.rows.count.side_effect = [0, 1]
        empty = self.listing.locator.return_value.get_by_text.return_value
        empty.count.return_value = 1
        empty.is_visible.return_value = True

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def patches(self):
        stack = ExitStack()
        stack.enter_context(patch('pdd_tool.merchant_draft_flow.navigate_list'))
        stack.enter_context(patch('pdd_tool.merchant_draft_flow.draft_rows', return_value=self.rows))
        stack.enter_context(patch('pdd_tool.merchant_draft_flow.draft_link', return_value={
            'url': self.url, 'remote_id': 'synthetic1', 'remote_id_field': 'draft_id'}))
        stack.enter_context(patch('pdd_tool.merchant_draft_flow.preflight', return_value={
            'problems': [], 'snapshot': copy.deepcopy(self.snapshot)}))
        stack.enter_context(patch('pdd_tool.merchant_draft_flow.field_snapshot', return_value=copy.deepcopy(self.snapshot)))
        return stack

    def test_preflight_reads_without_saving_or_reserving(self):
        self.page.locator.return_value.count.return_value = 0
        with patch('pdd_tool.merchant_draft_flow.field_snapshot', return_value=self.snapshot):
            report = preflight(self.page, self.prepared, self.store)
        self.assertEqual(report['status'], 'ready_for_draft_save')
        self.page.get_by_role.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM drafts').fetchone()[0], 0)

    def test_pending_fields_block_preflight_without_any_save(self):
        self.page.locator.return_value.count.return_value = 0
        with patch('pdd_tool.merchant_draft_flow.field_snapshot', side_effect=ToolError('DRAFT_FIELDS_PENDING', '材质尚未选中')):
            report = preflight(self.page, self.prepared, self.store)
        self.assertEqual(report['status'], 'draft_precheck_blocked')
        self.assertEqual(report['problems'][0]['code'], 'DRAFT_FIELDS_PENDING')
        self.page.get_by_role.assert_not_called()

    def test_save_once_and_reopen_in_a_fresh_page_then_verify(self):
        with self.patches():
            report = save_current_draft(self.page, self.prepared, self.store)
        self.button.click.assert_called_once()
        self.assertEqual(self.page.get_by_role.call_args.kwargs, {'name': '保存草稿', 'exact': True})
        self.reopened.goto.assert_called_once_with(self.url, wait_until='domcontentloaded', timeout=30000)
        self.assertTrue(report['verified'])
        self.assertTrue(report['draft_saved'])
        self.assertFalse(report['publish_clicked'])
        row = self.store.db.execute('SELECT * FROM drafts').fetchone()
        self.assertEqual(row['state'], 'verified')
        self.assertEqual(row['store_id'], browser_store_key(self.prepared))

    def test_click_timeout_stays_unknown_and_never_retries(self):
        self.button.click.side_effect = RuntimeError('synthetic click timeout')
        with self.patches(), self.assertRaises(ToolError):
            save_current_draft(self.page, self.prepared, self.store)
        self.button.click.assert_called_once()
        self.assertEqual(self.store.db.execute('SELECT state FROM drafts').fetchone()[0], 'outcome_unknown')
        with self.assertRaises(ToolError) as error:
            save_current_draft(self.page, self.prepared, self.store)
        self.assertEqual(error.exception.code, 'DUPLICATE_DRAFT')
        self.button.click.assert_called_once()

    def test_missing_draft_box_result_is_not_success(self):
        self.rows.count.side_effect = None
        self.rows.count.return_value = 0
        with self.patches(), self.assertRaises(ToolError):
            save_current_draft(self.page, self.prepared, self.store, timeout_seconds=.01)
        self.button.click.assert_called_once()
        self.assertEqual(self.store.db.execute('SELECT state FROM drafts').fetchone()[0], 'outcome_unknown')
        self.reopened.goto.assert_not_called()

    def test_reopen_difference_is_verification_failed(self):
        changed = {**self.snapshot, 'main_images': ['https://images.example/changed.png']}
        with self.patches(), patch('pdd_tool.merchant_draft_flow.field_snapshot', return_value=changed):
            report = save_current_draft(self.page, self.prepared, self.store)
        self.assertFalse(report['verified'])
        self.assertIn('main_images', report['differences'])
        self.assertEqual(self.store.db.execute('SELECT state FROM drafts').fetchone()[0], 'verification_failed')

    def test_reopen_failure_preserves_saved_unverified_record(self):
        with self.patches(), patch('pdd_tool.merchant_draft_flow.field_snapshot', side_effect=ToolError('DRAFT_SPEC_MISMATCH', '库存不符')), self.assertRaises(ToolError):
            save_current_draft(self.page, self.prepared, self.store)
        row = self.store.db.execute('SELECT * FROM drafts').fetchone()
        self.assertEqual(row['state'], 'saved_unverified')
        self.assertEqual(row['remote_url'], self.url)
        self.button.click.assert_called_once()

    def test_existing_same_title_prevents_save(self):
        self.rows.count.side_effect = None
        self.rows.count.return_value = 1
        with self.patches(), self.assertRaises(ToolError) as error:
            save_current_draft(self.page, self.prepared, self.store)
        self.assertEqual(error.exception.code, 'DRAFT_TITLE_ALREADY_EXISTS')
        self.button.click.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM drafts').fetchone()[0], 0)

    def test_revision_or_cancel_guard_runs_before_reservation_and_click(self):
        guard = MagicMock(side_effect=ToolError('MERCHANT_PREVIEW_STALE', '修改稿发生变化'))
        with self.patches(), self.assertRaises(ToolError):
            save_current_draft(self.page, self.prepared, self.store, before_click=guard)
        guard.assert_called_once()
        self.button.click.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM drafts').fetchone()[0], 0)

    def test_verify_existing_record_reuses_saved_values_and_never_clicks_save(self):
        self.prepared['product'].update(main_images=['main'], detail_images=['detail'])
        self.snapshot['dimensions'] = self.prepared['dimensions']
        with self.patches():
            report = save_current_draft(self.page, self.prepared, self.store)
        self.button.click.reset_mock()
        context = MagicMock(); context.new_page.return_value = self.reopened
        self.prepared['product']['title'] = '后来又改过的标题'
        with patch('pdd_tool.merchant_draft_flow.field_snapshot', return_value=self.snapshot) as snapshot:
            verified = verify_browser_draft(context, self.store, report['local_draft_id'])
        self.assertTrue(verified['verified'])
        self.assertEqual(snapshot.call_args.args[1]['product']['title'], '合成测试商品')
        self.button.click.assert_not_called()
        self.reopened.get_by_role.assert_not_called()

    def test_default_cli_cannot_call_save_mode(self):
        with patch.object(merchant_draft, 'prepare_product', return_value=self.prepared), \
             patch.object(merchant_draft, 'connected_browser'), \
             patch.object(merchant_draft, 'find_filled_form', return_value=self.page), \
             patch.object(merchant_draft, 'preflight', return_value={'status': 'ready_for_draft_save', 'problems': []}), \
             patch.object(merchant_draft, 'save_current_draft') as save:
            result = merchant_draft.main(['--data', self.temp.name])
        self.assertEqual(result, 0)
        save.assert_not_called()

    def test_failed_precheck_replaces_stale_ready_result_without_calling_save(self):
        path = Path(self.temp.name) / 'merchant-draft' / 'result.json'
        path.parent.mkdir()
        path.write_text('{"status":"ready_for_draft_save"}', encoding='utf-8')
        with patch.object(merchant_draft, 'prepare_product', return_value=self.prepared), \
             patch.object(merchant_draft, 'connected_browser'), \
             patch.object(merchant_draft, 'find_filled_form', side_effect=ToolError('ATTRIBUTE_FORM_AMBIGUOUS', '页面已经关闭')), \
             patch.object(merchant_draft, 'save_current_draft') as save:
            result = merchant_draft.main(['--data', self.temp.name])
        self.assertEqual(result, 1)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['status'], 'draft_precheck_failed')
        save.assert_not_called()


class DraftBoxUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.route('**/*', lambda route: route.fulfill(content_type='text/html', body='<!doctype html><body></body>'))
        self.page.goto('https://mms.pinduoduo.com/goods/goods_list')
        self.prepared = {'goods_id': '999999', 'expected_store': '合成测试店铺', 'product': {'title': '合成测试商品'}}
        self.page.set_content('''<span>合成测试店铺</span>
          <div data-testid="beast-core-tab-itemLabel-wrapper" data-tracking-click-viewid="draftbox"
            class="TAB_active_test" onclick="window.tabClicks=(window.tabClicks||0)+1">草稿箱(1)</div>
          <div class="draft-container"><form onsubmit="return false"><div><div label="商品名称">商品名称</div>
          <input></div><button onclick="window.queries=(window.queries||0)+1">查询</button></form>
          <table><tbody><tr><td>合成测试商品</td><td><a href="/goods/goods_add/index?draft_id=test321">编辑</a></td></tr></tbody></table></div>
          <button onclick="window.saved=true">保存草稿</button><button onclick="window.published=true">提交并上架</button>''')

    def tearDown(self):
        self.page.close()

    def test_scoped_query_and_observed_link_never_use_source_id(self):
        query_draft_box(self.page, self.prepared)
        link = draft_link(self.page, self.prepared)
        self.assertEqual(link['remote_id'], 'test321')
        self.assertEqual(link['url'], 'https://mms.pinduoduo.com/goods/goods_add/index?draft_id=test321')
        self.assertNotIn('999999', link['url'])
        self.assertEqual(self.page.locator('form input').input_value(), '合成测试商品')
        self.assertEqual(self.page.evaluate('window.queries'), 1)
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published||window.tabClicks)'))

    def test_no_link_or_multiple_matching_rows_do_not_produce_a_guessed_url(self):
        self.page.locator('a').evaluate('el=>el.removeAttribute("href")')
        with self.assertRaises(ToolError) as error:
            draft_link(self.page, self.prepared)
        self.assertEqual(error.exception.code, 'DRAFT_REOPEN_LINK_MISSING')
        self.page.locator('tbody').evaluate('el=>el.append(el.firstElementChild.cloneNode(true))')
        with self.assertRaises(ToolError) as error:
            draft_link(self.page, self.prepared)
        self.assertEqual(error.exception.code, 'DRAFT_ROW_UNCONFIRMED')

    def test_external_edit_link_is_rejected(self):
        self.page.locator('a').evaluate('el=>el.href="https://example.test/goods/goods_add/index?draft_id=321"')
        with self.assertRaises(ToolError) as error:
            draft_link(self.page, self.prepared)
        self.assertEqual(error.exception.code, 'DRAFT_REOPEN_URL_UNVERIFIED')

    def test_root_background_image_is_included_in_identity(self):
        self.page.set_content('<div id="image" style="background-image:url(https://images.example/a.jpg)"></div>')
        self.assertEqual(self.page.locator('#image').evaluate(IMAGE_IDENTITIES), ['https://images.example/a.jpg'])

    def full_form(self):
        def item(label, body):
            return f'<div class="Form_item_test"><label class="Form_itemLabelContent_test">{label}</label>{body}</div>'

        options = ''.join(f'<div><input placeholder="请输入规格名称" value="{v}"><input type="file"><img src="https://images.example/{v}.png"></div>' for v in ['A', 'B'])
        specs = '<div class="goods-spec-row"><input placeholder="规格类型1" value="款式">' + options + '</div>'
        models = ''.join(f'<input placeholder="请输入规格名称" value="M{i}">' for i in range(1, 5))
        specs += '<div class="goods-spec-row"><input placeholder="规格类型2" value="型号">' + models + '</div>'
        tags = ''.join(f'<span data-testid="beast-core-tagGroup-tag">M{i}</span>' for i in range(1, 5))
        attrs = item('适用型号', '<span class="ST_selectValueMultiple_test">' + tags + '</span><input data-testid="beast-core-select-htmlInput">')
        attrs += item('品牌', '<input data-testid="beast-core-select-htmlInput" value="合成壳品牌">')
        attrs = '<div class="property-item">' + attrs + '</div>'
        source = virtual_fixture()
        table = source[source.index('<table>'):source.rindex('</body>')].replace(
            '<thead>', '<thead data-testid="beast-core-table-middle-thead">')
        html = ('<span>合成测试店铺</span><div>3C数码配件 &gt; 手机配件 &gt; 手机保护套/壳</div>'
                '<div id="goods_create"><input placeholder="商品标题组成：测试" value="合成测试商品">'
                + item('商品轮播图', '<div class="MaterialModalButton_v2_imageBox__test" style="height:64px;width:64px;background-image:url(https://images.example/main.png)"></div>')
                + '<div id="detail_pic"><img data-tracking-click-viewid="el_preview_business_details" src="https://images.example/detail.png"></div>'
                + attrs + specs + table
                + item('商品参考价', '<input type="text" value="10.99">')
                + item('承诺发货时间', '<label><input type="radio" name="dispatch" checked>48小时发货及揽收</label>')
                + '<div id="service.is_default_template_id"><label><input type="radio" name="shipping" checked>合成运费模板</label></div></div>')
        self.page.unroute('**/*')
        self.page.route('**/*', lambda route: route.fulfill(content_type='image/png', body=png()))
        self.page.set_content(html)
        records = self.page.evaluate('records')
        self.prepared.update(dimensions={'款式': ['A', 'B'], '型号': [f'M{i}' for i in range(1, 5)]},
            main_urls=['main'], detail_urls=['detail'])
        self.prepared['product']['skus'] = [
            {'specs': {'款式': r['style'], '型号': r['model']}, 'stock': 5,
             'group_price_cents': 899, 'single_price_cents': 999,
             'image_url': f'https://images.example/{r["style"]}.png'} for r in records]
        self.page.evaluate('''()=>{window.inputs=0;document.addEventListener('input',()=>window.inputs++)}''')

    def test_complete_snapshot_checks_actual_fields_and_does_not_write_inputs(self):
        self.full_form()
        snapshot = field_snapshot(self.page, self.prepared)
        self.assertEqual(snapshot['sku_readback_count'], 8)
        self.assertEqual(snapshot['main_images'], ['https://images.example/main.png'])
        self.assertEqual(snapshot['detail_images'], ['https://images.example/detail.png'])
        self.assertEqual(snapshot['sku_images']['A'], 'https://images.example/A.png')
        self.assertEqual(snapshot['attributes']['适用型号'], ['M1', 'M2', 'M3', 'M4'])
        self.assertEqual(snapshot['additional_attributes']['品牌'], ['合成壳品牌'])
        self.assertEqual(snapshot['reference_price_cents'], 1099)
        self.assertEqual(self.page.evaluate('inputs'), 0)
        self.assertFalse(self.page.evaluate('saved||published'))

    def test_attribute_search_text_cannot_pass_as_a_selected_value(self):
        self.full_form()
        self.page.locator('[data-testid="beast-core-select-htmlInput"]').first.focus()
        with self.assertRaises(ToolError) as error:
            field_snapshot(self.page, self.prepared)
        self.assertEqual(error.exception.code, 'DRAFT_FIELDS_PENDING')
        self.assertFalse(self.page.evaluate('saved||published'))
