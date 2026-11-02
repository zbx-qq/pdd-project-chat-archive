"""Direct draft sender tests. Synthetic data only; no real Chrome or shop calls."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tools.save_shop_draft_http import build_payload, main, save_native_once, save_once, validate_source


def source_product():
    return {'goods_id': '999001', 'title': '合成测试商品', 'category_id': '3045',
            'main_images': ['https://img.pddpic.com/test-main.jpg'],
            'detail_images': ['https://img.pddpic.com/test-detail.jpg'], 'attributes': [],
            'skus': [{'specs': {'颜色': name}, 'group_price_cents': price,
                      'single_price_cents': price + 100, 'stock': stock,
                      'image_url': 'https://img.pddpic.com/test-sku.jpg',
                      'source_spec_ids': {'颜色': {'key_id': 1215, 'value_id': index + 10}}}
                     for index, (name, price, stock) in enumerate([('黑色', 500, 20), ('白色', 700, 30)])]}


def complete_payload():
    return {'goods_commit_id': 123, 'goods_id': 456, 'cat_id': 3045, 'goods_type': 1,
            'goods_name': '合成测试商品', 'skus': [
                {'multi_price': 500, 'price': 600, 'quantity_delta': 20, 'spec': [{'spec_name': '黑色'}]},
                {'multi_price': 700, 'price': 800, 'quantity_delta': 30, 'spec': [{'spec_name': '白色'}]}],
            'gallery': [{'type': 1, 'url': 'https://img.pddpic.com/test-main.jpg'},
                        {'type': 2, 'url': 'https://img.pddpic.com/test-detail.jpg'}]}


class DraftHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.page = MagicMock()
        self.page.url = 'https://mms.pinduoduo.com/goods/goods_add/index?id=123&goods_id=456&type=add'
        self.page.locator.return_value.inner_text.return_value = '合成测试店铺'
        self.context = MagicMock()
        runtime_patch = patch('tools.save_shop_draft_http.acquire_native_runtime')
        runtime_patch.start()
        self.addCleanup(runtime_patch.stop)
        images_patch = patch('tools.save_shop_draft_http.prepare_shop_images', return_value={})
        self.images = images_patch.start()
        self.addCleanup(images_patch.stop)
        response = self.context.request.post.return_value
        response.status = 200
        response.json.return_value = {'success': True, 'result': {}}

    def test_one_http_save_no_readback_no_clicks_and_duplicate_is_blocked(self):
        result = save_once(self.context, self.page, complete_payload(), '合成测试店铺', self.path)
        self.assertEqual(result['status'], 'server_acknowledged')
        self.assertFalse(result['readback_performed'])
        self.context.request.post.assert_called_once()
        self.context.request.get.assert_not_called()
        self.page.click.assert_not_called()
        with self.assertRaises(FileExistsError):
            save_once(self.context, self.page, complete_payload(), '合成测试店铺', self.path)
        self.context.request.post.assert_called_once()

    def test_timeout_does_not_retry_or_report_success(self):
        self.context.request.post.side_effect = TimeoutError()
        with self.assertRaises(RuntimeError):
            save_once(self.context, self.page, complete_payload(), '合成测试店铺', self.path)
        self.context.request.post.assert_called_once()
        self.assertEqual(json.loads((self.path / '123.json').read_text(encoding='utf-8'))['stage'], 'outcome_unknown')

    def test_missing_prices_do_not_become_uniform_guesses(self):
        p = source_product()
        p['skus'][1]['single_price_cents'] = None
        with self.assertRaises(ValueError):
            validate_source(p)

    def test_empty_draft_is_blocked_before_post(self):
        payload = complete_payload()
        payload['goods_name'] = ''
        with self.assertRaises(ValueError):
            save_once(self.context, self.page, payload, '合成测试店铺', self.path)
        self.context.request.post.assert_not_called()

    def test_save_payload_cannot_dispatch_without_merchant_uploads(self):
        with self.assertRaisesRegex(ValueError, '必须先上传商家图片'):
            build_payload(self.context, self.page, source_product(), dispatch=MagicMock())
        self.page.route.assert_not_called()

    def test_failed_image_upload_never_dispatches_draft_and_can_resume(self):
        self.images.side_effect = ValueError('商家图片上传没有返回有效地址')
        with patch('tools.save_shop_draft_http.build_payload') as build:
            with self.assertRaisesRegex(ValueError, '商家图片上传没有返回有效地址'):
                save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path)
            build.assert_not_called()
        record = json.loads((self.path / '123.json').read_text(encoding='utf-8'))
        self.assertEqual(record['stage'], 'preparation_failed')
        self.assertEqual(record['save_requests_sent'], 0)

    def test_native_transport_allows_exactly_one_write_and_no_readback(self):
        def fake_build(context, page, product, dispatch=None):
            route = MagicMock()
            response = route.fetch.return_value
            response.status = 200
            response.json.return_value = {'success': True}
            dispatch(route, complete_payload())
            dispatch(route, complete_payload())
            route.fetch.assert_called_once_with(timeout=30000, max_redirects=0, max_retries=0)
            route.fulfill.assert_called_once_with(response=response)
            route.abort.assert_called_once()
            return complete_payload(), {'pending_attributes': []}
        with patch('tools.save_shop_draft_http.build_payload', side_effect=fake_build):
            result = save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path)
        self.assertEqual(result['stage'], 'server_acknowledged')
        self.assertEqual(result['save_requests_sent'], 1)
        self.assertFalse(result['readback_performed'])
        self.context.request.get.assert_not_called()
        self.context.request.post.assert_not_called()

    def test_native_success_recorded_before_page_delivery_and_survives_callback_error(self):
        def fake_build(context, page, product, dispatch=None):
            route = MagicMock()
            route.fetch.return_value.status = 200
            route.fetch.return_value.json.return_value = {'success': True}

            def failed_delivery(**kwargs):
                saved = json.loads((self.path / '123.json').read_text(encoding='utf-8'))
                self.assertEqual(saved['stage'], 'server_acknowledged')
                raise RuntimeError('page closed')

            route.fulfill.side_effect = failed_delivery
            dispatch(route, complete_payload())
            route.fetch.assert_called_once()
            raise TimeoutError('native callback did not finish')

        with patch('tools.save_shop_draft_http.build_payload', side_effect=fake_build):
            result = save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path)
        self.assertEqual(result['stage'], 'server_acknowledged')
        self.assertTrue(result['page_delivery_error'])
        self.assertTrue(result['page_completion_error'])
        self.context.request.get.assert_not_called()

    def test_native_rejection_survives_page_delivery_and_callback_errors(self):
        def fake_build(context, page, product, dispatch=None):
            route = MagicMock()
            route.fetch.return_value.status = 200
            route.fetch.return_value.json.return_value = {
                'success': False, 'error_code': 2000000, 'error_msg': '网络繁忙'}
            route.fulfill.side_effect = RuntimeError('page closed')
            dispatch(route, complete_payload())
            route.fetch.assert_called_once()
            raise TimeoutError('native callback did not finish')

        with patch('tools.save_shop_draft_http.build_payload', side_effect=fake_build):
            with self.assertRaisesRegex(RuntimeError, '平台拒绝保存，业务码 2000000'):
                save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path)
        record = json.loads((self.path / '123.json').read_text(encoding='utf-8'))
        self.assertEqual(record['stage'], 'server_rejected')
        self.assertEqual(record['error_code'], 2000000)

    def test_unknown_attempt_never_resubmitted_even_with_retry_flag(self):
        original = json.dumps({'stage': 'outcome_unknown', 'save_requests_sent': 1})
        (self.path / '123.json').write_text(original, encoding='utf-8')
        with patch('tools.save_shop_draft_http.build_payload') as build:
            with self.assertRaisesRegex(RuntimeError, '本次在准备前停止，没有发送保存请求'):
                save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path,
                                 retry_rejected=True)
            build.assert_not_called()
        self.assertEqual((self.path / '123.json').read_text(encoding='utf-8'), original)

    def test_explicit_unknown_retry_archives_old_record_and_sends_once(self):
        original = json.dumps({'stage': 'outcome_unknown', 'save_requests_sent': 1,
                               'source_goods_id': '999001', 'store': '合成测试店铺'})
        (self.path / '123.json').write_text(original, encoding='utf-8')

        def fake_build(context, page, product, dispatch=None):
            route = MagicMock()
            route.fetch.return_value.status = 200
            route.fetch.return_value.json.return_value = {'success': True}
            dispatch(route, complete_payload())
            dispatch(route, complete_payload())
            route.fetch.assert_called_once()
            return complete_payload(), {}

        with patch('tools.save_shop_draft_http.build_payload', side_effect=fake_build) as build:
            result = save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path,
                                      retry_unknown='123')
            build.assert_called_once()
        self.assertEqual(result['stage'], 'server_acknowledged')
        self.assertTrue(result['explicit_unknown_retry'])
        self.assertEqual((self.path / result['previous_attempt_file']).read_text(encoding='utf-8'), original)
        self.assertEqual(result['save_requests_sent'], 1)
        self.context.request.get.assert_not_called()

    def test_explicit_retry_cannot_target_another_editor(self):
        with patch('tools.save_shop_draft_http.build_payload') as build:
            with self.assertRaisesRegex(ValueError, '编号与当前编辑页不符'):
                save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path,
                                 retry_unknown='456')
            build.assert_not_called()
        self.assertFalse((self.path / '123.json').exists())

    def test_explicit_retry_cannot_change_source_product(self):
        original = json.dumps({'stage': 'outcome_unknown', 'save_requests_sent': 1,
                               'source_goods_id': 'different'})
        (self.path / '123.json').write_text(original, encoding='utf-8')
        with patch('tools.save_shop_draft_http.build_payload') as build:
            with self.assertRaisesRegex(ValueError, '来源商品与本次不同'):
                save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path,
                                 retry_unknown='123')
            build.assert_not_called()
        self.assertEqual((self.path / '123.json').read_text(encoding='utf-8'), original)

    def test_preparation_failure_without_send_can_be_retried(self):
        (self.path / '123.json').write_text(
            json.dumps({'stage': 'preparation_failed', 'save_requests_sent': 0}), encoding='utf-8')

        def fake_build(context, page, product, dispatch=None):
            route = MagicMock()
            route.fetch.return_value.status = 200
            route.fetch.return_value.json.return_value = {'success': True}
            dispatch(route, complete_payload())
            return complete_payload(), {}

        with patch('tools.save_shop_draft_http.build_payload', side_effect=fake_build):
            result = save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path)
        self.assertEqual(result['stage'], 'server_acknowledged')
        self.assertEqual(len(list(self.path.glob('123.preparation_failed-*.json'))), 1)

    def test_transport_failure_records_error_type_without_retry(self):
        def fake_build(context, page, product, dispatch=None):
            route = MagicMock()
            route.fetch.side_effect = TimeoutError('synthetic timeout')
            dispatch(route, complete_payload())

        with patch('tools.save_shop_draft_http.build_payload', side_effect=fake_build):
            with self.assertRaisesRegex(RuntimeError, '未取得保存响应'):
                save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path)
        record = json.loads((self.path / '123.json').read_text(encoding='utf-8'))
        self.assertEqual(record['stage'], 'outcome_unknown')
        self.assertEqual(record['save_requests_sent'], 1)
        self.assertEqual(record['transport_error_type'], 'TimeoutError')

    def test_main_checks_unknown_attempt_before_reading_source(self):
        (self.path / '123.json').write_text(
            json.dumps({'stage': 'outcome_unknown', 'save_requests_sent': 1}), encoding='utf-8')
        browser = MagicMock()
        browser.contexts = [self.context]
        self.context.pages = [self.page]
        with patch('sys.argv', ['save_shop_draft_http.py', '--store', '合成测试店铺',
                                '--journal-dir', str(self.path)]), \
                patch('tools.save_shop_draft_http.connected_browser') as connect, \
                patch('tools.save_shop_draft_http.build_payload') as build:
            connect.return_value.__enter__.return_value = browser
            with self.assertRaisesRegex(RuntimeError, '草稿 123'):
                main()
            self.page.evaluate.assert_not_called()
            build.assert_not_called()

    def test_missing_business_result_remains_unknown(self):
        def fake_build(context, page, product, dispatch=None):
            route = MagicMock()
            route.fetch.return_value.status = 200
            route.fetch.return_value.json.return_value = {'error_code': 123}
            dispatch(route, complete_payload())
            return complete_payload(), {}

        with patch('tools.save_shop_draft_http.build_payload', side_effect=fake_build):
            with self.assertRaisesRegex(RuntimeError, '缺少明确的业务结果'):
                save_native_once(self.context, self.page, source_product(), '合成测试店铺', self.path)
        self.assertEqual(json.loads((self.path / '123.json').read_text(encoding='utf-8'))['stage'],
                         'outcome_unknown')

    def test_native_prepare_preserves_skus_and_blocks_native_save(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                unexpected_network = []
                page.context.route('**/*', lambda route: (unexpected_network.append(route.request.url), route.abort()))
                page.route('https://mms.pinduoduo.com/goods/goods_add/index*',
                           lambda route: route.fulfill(content_type='text/html', body='<body>合成测试店铺</body>'))
                page.goto('https://mms.pinduoduo.com/goods/goods_add/index?id=123&goods_id=456&type=add')
                values = {'basic': {'goods_id': 456, 'goods_commit_id': 123, 'cat_id': 3045, 'propertys': []},
                          'service': {'is_shop': 0}, 'spec': {}, 'newSpec': {}, 'sku': {}}
                page.evaluate('''values => {
                  window.__pddHttpDraftForm = {formApi: {values}, props: {beastFormApi: {}, providerValues: {}}};
                  const serializer = {
                    generateAllValues: v => v,
                    saveGoods: ({formApi}) => {
                      window.assembled = formApi.values;
                      const v = formApi.values;
                      const payload = {...v.basic, goods_type: 1,
                        skus: v.sku.tableList.map(s=>({multi_price:s.multi_price, price:s.price,
                          quantity_delta:s.quantity_delta, thumb_url:s.thumb_url,
                          thumb_url_file_id:s.thumb_url_file_id,
                          spec:s.spec.map(x=>({spec_name:x.v_value}))})),
                        gallery: [...v.basic.carousel_gallery.map(x=>({...x,type:1})),
                                  ...v.basic.detail_gallery.map(x=>({...x,type:2}))]};
                      return fetch('https://mms.pinduoduo.com/glide/mms/goodsCommit/action/edit',
                        {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
                    }
                  };
                  window.__pddHttpRequire = () => serializer;
                  window.__pddHttpRequire.e = async () => {};
                }''', values)
                with patch('tools.save_shop_draft_http.acquire_native_runtime'):
                    payload, summary = build_payload(page.context, page, source_product())
                self.assertEqual(len(payload['skus']), 2)
                self.assertEqual([s['multi_price'] for s in payload['skus']], [500, 700])
                self.assertEqual([s['quantity_delta'] for s in payload['skus']], [20, 30])
                self.assertEqual(summary['sku_count'], 2)
                self.assertEqual(unexpected_network, [])
                self.assertFalse(page.evaluate("'goods_name' in window.__pddHttpDraftForm.formApi.values.basic"))
                product = source_product()
                urls = [*product['main_images'], *product['detail_images'], product['skus'][0]['image_url']]
                product['_merchant_images'] = {
                    url: {'url': f'https://img.pddpic.com/merchant-upload/{i}.jpeg', 'file_id': i + 100}
                    for i, url in enumerate(urls)}
                sent = []

                def dispatch(route, body):
                    sent.append(body)
                    route.fulfill(status=200, content_type='application/json', body='{"success":true}')

                mapped, summary = build_payload(page.context, page, product, dispatch=dispatch)
                self.assertEqual(len(sent), 1)
                self.assertEqual([g['url'] for g in mapped['gallery']],
                                 [product['_merchant_images'][url]['url'] for url in urls[:2]])
                self.assertEqual([g['file_id'] for g in mapped['gallery']], [100, 101])
                self.assertEqual([s['thumb_url_file_id'] for s in mapped['skus']], [102, 102])
                self.assertEqual([s['multi_price'] for s in mapped['skus']], [500, 700])
                self.assertFalse(page.evaluate("'goods_name' in window.__pddHttpDraftForm.formApi.values.basic"))
            finally:
                browser.close()
