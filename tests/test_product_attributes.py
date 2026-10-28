"""Parameter extraction/merging on synthetic data and network-blocked pages."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import MagicMock, patch

from pdd_tool.core import Store, dumps
from pdd_tool.product_attributes import merge_attributes, normalize_attributes
from pdd_tool.product_session import READ_PRODUCT_STATE, normalize_product_state
from pdd_tool.attribute_refresh import refresh_attributes
from tests.test_product_session import state_fixture


class AttributeNormalizationTests(unittest.TestCase):
    def test_scalar_list_and_ids_keep_distinct_values(self):
        attrs = normalize_attributes([{'source': 'goods.goodsProperty', 'items': [
            {'property_name': '品牌', 'property_value': '合成自有品牌', 'ref_pid': 1},
            {'name': '适用型号', 'values': [{'name': 'Model Pro'}, {'name': 'Model Pro Max'}]},
            {'name': '风格', 'value': {'access_token': 'synthetic-secret'}}]}])
        self.assertEqual(attrs[0]['id'], 1)
        self.assertEqual(attrs[1]['values'], ['Model Pro', 'Model Pro Max'])
        self.assertEqual(len(attrs), 2)
        self.assertNotIn('synthetic-secret', json.dumps(attrs))

    def test_absent_or_conflicting_parameters_are_explicit(self):
        self.assertIsNone(normalize_attributes([]))
        attrs = normalize_attributes([{'items': [{'name': '材质', 'value': '甲'}, {'name': '材质', 'value': '乙'}]}])
        self.assertTrue(attrs[0]['conflicting'])

    def test_normalized_capture_does_not_discard_attributes(self):
        state = state_fixture()
        state['attribute_candidates'] = [{'source': 'goods.properties', 'items': [{'name': '材质', 'value': '合成材质'}]}]
        product = normalize_product_state(state, '999999')
        self.assertEqual(product['attributes'][0]['value'], '合成材质')
        self.assertNotIn('attributes', product['missing'])
        self.assertEqual(product['attribute_capture']['status'], 'captured')

    def test_merge_preserves_edits_assets_and_rights(self):
        with tempfile.TemporaryDirectory() as temp, closing(Store(temp)) as store:
            product = normalize_product_state(state_fixture(), '999999')
            store.save_product(product, 'synthetic-evidence')
            store.authorize('999999', '测试店铺', 'synthetic', 'test')
            store.db.execute('INSERT INTO assets VALUES(?,?,?,?)', ('999999', 'https://images.example/a.png', 'synthetic.png', 'hash'))
            edited = copy.deepcopy(product)
            edited['title'] = '人工修改的标题'
            edited['skus'][0]['stock'] = 12
            store.db.execute('UPDATE products SET edited_json=? WHERE goods_id=?', (dumps(edited), '999999'))
            store.db.commit()
            attrs = normalize_attributes([{'items': [{'name': '品牌', 'value': '合成品牌'}]}])
            self.assertTrue(merge_attributes(store, '999999', attrs, {'status': 'captured'}))
            current = store.product('999999')
            current_edit = store.product('999999', edited=True)
            self.assertEqual(current['skus'], product['skus'])
            self.assertEqual(current['main_images'], product['main_images'])
            self.assertEqual(current_edit['title'], '人工修改的标题')
            self.assertEqual(current_edit['skus'][0]['stock'], 12)
            self.assertEqual(current_edit['attributes'], attrs)
            self.assertEqual(store.db.execute('SELECT count(*) FROM assets').fetchone()[0], 1)
            self.assertEqual(store.db.execute('SELECT count(*) FROM rights').fetchone()[0], 1)
            self.assertFalse(merge_attributes(store, '999999', [], {}))
            self.assertEqual(store.product('999999')['attributes'], attrs)

    def test_refresh_reads_parameters_but_does_not_replace_captured_prices(self):
        with tempfile.TemporaryDirectory() as temp:
            original = normalize_product_state(state_fixture(), '999999')
            with closing(Store(temp)) as store:
                store.save_product(original, 'synthetic')
            fresh = state_fixture()
            fresh['goods']['skus'][0]['group_price'] = 88888
            fresh['attribute_candidates'] = [{'items': [{'name': '包装方式', 'value': '合成包装'}]}]
            page = MagicMock()
            page.evaluate.return_value = fresh
            with patch('pdd_tool.attribute_refresh.select_product_page', return_value=page), patch('pdd_tool.attribute_refresh.check_block'):
                report = refresh_attributes(MagicMock(), temp, '999999')
            self.assertEqual(report['status'], 'captured')
            with closing(Store(temp)) as store:
                current = store.product('999999')
                self.assertEqual(current['skus'], original['skus'])
                self.assertEqual(current['attributes'][0]['name'], '包装方式')
            page.goto.assert_not_called()
            page.close.assert_not_called()


class AttributeBrowserCaptureTests(unittest.TestCase):
    def test_structured_and_dom_parameters_are_allowlisted_without_tokens(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.route('**/*', lambda route: route.abort())
                page.set_content('<section class="goods-params"><dl><dt>包装方式</dt><dd>合成盒装</dd></dl></section>')
                goods = state_fixture()['goods']
                goods['goodsProperty'] = [{'name': '品牌', 'values': [{'name': '合成品牌', 'access_token': 'synthetic-secret'}], 'password': 'synthetic-secret'}]
                page.evaluate('(goods)=>window.rawData={store:{initDataObj:{goods}}}', goods)
                state = page.evaluate(READ_PRODUCT_STATE)
                product = normalize_product_state(state, '999999')
                values = {a['name']: a['value'] for a in product['attributes']}
                self.assertEqual(values, {'品牌': '合成品牌', '包装方式': '合成盒装'})
                self.assertNotIn('synthetic-secret', json.dumps(state))
                self.assertNotIn('password', json.dumps(state))
            finally:
                browser.close()
