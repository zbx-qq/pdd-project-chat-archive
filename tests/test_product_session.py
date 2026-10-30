"""Synthetic product state only; never contact PDD or write test products to data/."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pdd_tool.core import Store, ToolError, edit_product
from pdd_tool.drafts import validate_product
from pdd_tool.product_session import (READ_PRODUCT_STATE, collect_url,
                                      normalize_product_state, wait_for_manual_login)


def state_fixture():
    return {"need_login": False, "goods": {
        "goods_id": "999999", "goods_name": "仅用于本地测试的商品",
        "gallery": [{"url": "https://images.example/main.png"}],
        "detail_gallery": ["https://images.example/detail.png"],
        "category_id": "test-category",
        "skus": [{"sku_id": "test-sku", "group_price": 100, "normal_price": 200,
                  "quantity": 0, "thumb_url": "https://images.example/sku.png",
                  "specs": [{"spec_key": "型号", "spec_value": "Test Model", "spec_id": "test-spec"}]}]}}


class ProductStateTests(unittest.TestCase):
    def test_known_platform_service_card_is_excluded_and_audited(self):
        state = state_fixture()
        card = 'https://promotion.pddpic.com/promo/ddp/houtiannei/3fbe446c-5647-4c19-8865-a1f5980e7f4e.png?imageMogr2=test'
        state['goods']['gallery'] = [f'https://images.example/main-{i}.png' for i in range(10)] + [card]
        before = copy.deepcopy(state)
        product = normalize_product_state(state, '999999')
        self.assertEqual(len(product['main_images']), 10)
        self.assertEqual(product['excluded_main_images'], [{'url': card, 'reason': 'platform_delivery_promotion_card'}])
        self.assertEqual(state, before)
        self.assertEqual(product['detail_images'], ['https://images.example/detail.png'])

    def test_other_promotion_host_images_and_eleven_real_photos_are_retained(self):
        state = state_fixture()
        images = [f'https://images.example/main-{i}.png' for i in range(10)] + ['https://promotion.pddpic.com/other-real-product.png']
        state['goods']['gallery'] = images
        product = normalize_product_state(state, '999999')
        self.assertEqual(product['main_images'], images)
        self.assertNotIn('excluded_main_images', product)

    def test_real_fields_keep_sku_list_zero_stock_and_both_prices(self):
        product = normalize_product_state(state_fixture(), "999999")
        self.assertEqual(product['skus'][0]['stock'], 0)
        self.assertEqual(product['skus'][0]['group_price_cents'], 100)
        self.assertEqual(product['skus'][0]['single_price_cents'], 200)
        self.assertEqual(product['skus'][0]['specs'], {'型号': 'Test Model'})
        self.assertEqual(product['missing'], ['attributes'])
        self.assertFalse(product['live_mapping_validated'])

    def test_missing_values_never_become_defaults_or_sales_as_inventory(self):
        state = state_fixture()
        state['goods']['skus'][0] = {'sku_id': 'one', 'sales': 999, 'specs': []}
        product = normalize_product_state(state, '999999')
        self.assertIsNone(product['skus'][0]['stock'])
        self.assertIsNone(product['skus'][0]['price_cents'])
        self.assertIsNone(product['skus'][0]['single_price_cents'])
        self.assertIsNone(product['skus'][0]['specs'])

    def test_login_id_mismatch_unknown_schema_and_title_fail(self):
        for state, code in [({'need_login': True}, 'PRODUCT_LOGIN_REQUIRED'),
                            ({'goods': None}, 'PRODUCT_STATE_UNSUPPORTED'),
                            (None, 'PRODUCT_STATE_UNSUPPORTED')]:
            with self.subTest(code=code), self.assertRaises(ToolError) as error:
                normalize_product_state(state, '999999')
            self.assertEqual(error.exception.code, code)
        with self.assertRaises(ToolError) as error:
            normalize_product_state(state_fixture(), '111111')
        self.assertEqual(error.exception.code, 'PRODUCT_ID_MISMATCH')
        state = state_fixture(); state['goods']['goods_name'] = ''
        with self.assertRaises(ToolError):normalize_product_state(state, '999999')

    def test_duplicate_or_malformed_skus_do_not_pass(self):
        state = state_fixture(); state['goods']['skus'] *= 2
        with self.assertRaises(ToolError) as error:normalize_product_state(state, '999999')
        self.assertEqual(error.exception.code, 'PRODUCT_SKU_DUPLICATE')
        for value in [True, '1.25', -1, 'unknown']:
            state = state_fixture();state['goods']['skus'][0]['quantity'] = value
            with self.subTest(value=value), self.assertRaises(ToolError):normalize_product_state(state, '999999')

    def test_non_https_images_are_rejected(self):
        state = state_fixture();state['goods']['gallery'] = ['http://images.example/a.png']
        with self.assertRaises(ToolError):normalize_product_state(state, '999999')

    def test_candidate_data_cannot_be_submitted_as_verified_product(self):
        with self.assertRaises(ToolError) as error:validate_product(normalize_product_state(state_fixture(),'999999'))
        self.assertEqual(error.exception.code,'PRODUCT_MAPPING_UNVERIFIED')

    def test_edit_keeps_price_alias_consistent_and_does_not_inherit_new_model_prices(self):
        original=normalize_product_state(state_fixture(),'999999')
        edited=edit_product(original,template='{original}',limit=30,values={},models=['New Model'],model_dimension='型号',price='3.00')
        self.assertEqual(edited['skus'][0]['price_cents'],edited['skus'][0]['group_price_cents'])
        self.assertIsNone(edited['skus'][1]['single_price_cents'])
        self.assertEqual(original['skus'][0]['group_price_cents'],100)


class ProjectSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.page = MagicMock(); self.page.url = 'https://mobile.yangkeduo.com/goods.html?goods_id=999999'
        self.page.evaluate.return_value = state_fixture()
        self.context = MagicMock(); self.context.new_page.return_value = self.page

    def tearDown(self):
        self.store.close(); self.temp.cleanup()

    def test_collector_uses_project_profile_without_config_or_credentials(self):
        with patch('pdd_tool.product_session.session') as session, \
             patch('pdd_tool.product_session.navigate'), patch('pdd_tool.product_session.check_block'), \
             patch('pdd_tool.product_session.evidence', return_value=Path(self.temp.name)):
            session.return_value.__enter__.return_value = self.context
            product = collect_url(self.store, self.page.url, 'external', channel='msedge')
            session.assert_called_once_with(self.store, {'browser_channel':'msedge'})
        self.assertEqual(self.store.product('999999')['skus'], product['skus'])
        self.assertEqual(self.store.db.execute('SELECT status FROM links').fetchone()[0], 'partial')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM assets').fetchone()[0], 0)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM drafts').fetchone()[0], 0)

    def test_unsupported_page_keeps_failure_without_inserting_product(self):
        self.page.evaluate.return_value = {'goods':None}
        with patch('pdd_tool.product_session.session') as session, \
             patch('pdd_tool.product_session.navigate'), patch('pdd_tool.product_session.check_block'), \
             patch('pdd_tool.product_session.evidence', return_value=Path(self.temp.name)):
            session.return_value.__enter__.return_value = self.context
            with self.assertRaises(ToolError):collect_url(self.store, self.page.url, 'external')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM products').fetchone()[0], 0)
        self.assertEqual(self.store.db.execute('SELECT status FROM links').fetchone()[0], 'blocked')

    def test_manual_login_wait_only_observes_then_navigates_once(self):
        target = self.page.url
        self.page.url = 'https://mobile.yangkeduo.com/login.html'
        self.page.wait_for_timeout.side_effect = lambda _: setattr(self.page, 'url', target)
        with patch('pdd_tool.product_session.navigate') as navigate, patch('pdd_tool.product_session.check_block'):
            wait_for_manual_login(self.page, target, self.store, 1, lambda _: None)
        navigate.assert_called_once_with(self.page, target, self.store, attempts=1)
        self.page.click.assert_not_called();self.page.fill.assert_not_called()

    def test_login_timeout_does_not_read_cookies_or_retry_requests(self):
        self.page.url='https://mobile.yangkeduo.com/login.html'
        with patch('pdd_tool.product_session.navigate') as navigate:
            with self.assertRaises(ToolError) as error:wait_for_manual_login(self.page, self.page.url, self.store, 0, lambda _:None)
        self.assertEqual(error.exception.code,'PRODUCT_LOGIN_TIMEOUT')
        navigate.assert_not_called();self.page.evaluate.assert_not_called()


class ProductStateAllowlistTests(unittest.TestCase):
    def test_browser_reads_only_product_fields_not_login_secrets(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(headless=True)
            try:
                page=browser.new_page();page.route('**/*',lambda route:route.abort());page.set_content('<body>本地测试</body>')
                goods=copy.deepcopy(state_fixture()['goods']);goods['access_token']='synthetic-not-a-real-secret'
                page.evaluate('(goods)=>window.rawData={access_token:"synthetic",store:{initDataObj:{goods}}}',goods)
                result=page.evaluate(READ_PRODUCT_STATE)
                self.assertNotIn('access_token',result)
                self.assertNotIn('access_token',result['goods'])
                self.assertEqual(result['goods']['skus'][0]['quantity'],0)
            finally:browser.close()


class RenderedCamelProductTests(unittest.TestCase):
    @staticmethod
    def fixture():
        return {'schema':'pdd_camel_goods_yuan_v1', 'page_state_source':'react_mobx_rendered_product',
                'need_login':False, 'goods':{
                    'goodsID':999999, 'goodsName':'本地合成商品', 'catID':123,
                    'topGallery':[{'url':'https://images.example/main.png'}],
                    'detailGallery':[{'url':'https://images.example/detail.png'}]*2,
                    'skus':[{'skuId':12345, 'goodsId':999999, 'groupPrice':'3.97',
                             'normalPrice':'12.99', 'quantity':0,
                             'thumbUrl':'https://images.example/sku.png',
                             'specs':[{'spec_key':'型号', 'spec_value':'Model A',
                                       'spec_key_id':100, 'spec_value_id':200}]}]}}

    def test_yuan_prices_zero_stock_spec_ids_and_deduplicated_images(self):
        product = normalize_product_state(self.fixture(), '999999')
        self.assertEqual(product['skus'][0]['group_price_cents'],397)
        self.assertEqual(product['skus'][0]['single_price_cents'],1299)
        self.assertEqual(product['skus'][0]['stock'],0)
        self.assertEqual(product['skus'][0]['source_spec_ids']['型号']['value_id'],200)
        self.assertEqual(len(product['detail_images']),1)
        self.assertFalse(product['live_mapping_validated'])

    def test_ambiguous_price_units_and_cross_product_skus_are_rejected(self):
        for amount in [3.97,397,True,'3.971','NaN','-1']:
            state=self.fixture();state['goods']['skus'][0]['groupPrice']=amount
            with self.subTest(amount=amount),self.assertRaises(ToolError):
                normalize_product_state(state,'999999')
        state=self.fixture();state['goods']['skus'][0]['goodsId']=111111
        with self.assertRaises(ToolError):normalize_product_state(state,'999999')

    def test_mobx_array_like_react_store_is_read_without_account_data(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(headless=True)
            try:
                page=browser.new_page();page.route('**/*',lambda route:route.abort())
                page.set_content('<div id="main">本地测试</div>')
                page.evaluate('''goods => {
                    const observableArray = items => {
                      const result = {length:items.length,[Symbol.toStringTag]:'Array'};
                      items.forEach((value,i)=>Object.defineProperty(result,i,{get:()=>value}));
                      return result;
                    };
                    for(const sku of goods.skus) sku.specs=observableArray(sku.specs);
                    for(const key of ['skus','topGallery','detailGallery']) goods[key]=observableArray(goods[key]);
                    goods.access_token='synthetic-secret-never-return';
                    window.rawData=null;
                    const root={memoizedProps:{store:{initDataObj:{goods},account:{secret:'synthetic-account'}}}};
                    document.querySelector('#main')._reactRootContainer={current:root};
                }''',self.fixture()['goods'])
                result=page.evaluate(READ_PRODUCT_STATE)
                self.assertEqual(result['schema'],'pdd_camel_goods_yuan_v1')
                self.assertEqual(len(result['goods']['skus']),1)
                self.assertNotIn('access_token',result['goods'])
                self.assertNotIn('account',result)
                self.assertEqual(normalize_product_state(result,'999999')['skus'][0]['stock'],0)
            finally:browser.close()


if __name__ == '__main__':unittest.main()
