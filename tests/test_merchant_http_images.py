"""Synthetic merchant-image transport tests; never connect to a real account."""
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from pdd_tool.merchant_http_images import prepare_shop_images, validate_merchant_image
from tests.test_http_draft_save import source_product


class MerchantHttpImagesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.page = MagicMock()
        self.page.url = 'https://mms.pinduoduo.com/goods/goods_add/index?id=123&goods_id=456'
        self.cache = self.root / 'images.json'
        self.product = source_product()
        self.page.evaluate.side_effect = lambda script, params: {
            'url': 'https://img.pddpic.com/merchant/' + params['name'], 'file_id': '10001'}
        self.read = patch('pdd_tool.merchant_http_images.load_image_bytes')
        self.load = self.read.start()
        self.addCleanup(self.read.stop)

    def upload(self):
        return prepare_shop_images(self.page, self.product, '合成店铺', self.root / 'missing.sqlite3',
                                   self.cache, set(), progress=lambda message: None)

    def test_same_image_bytes_upload_once_for_main_detail_and_all_skus(self):
        self.load.return_value = (b'\xff\xd8\xffsame-photo', '.jpg')
        mapping = self.upload()
        self.assertEqual(len(mapping), 3)
        self.page.evaluate.assert_called_once()
        self.assertTrue(all(image['file_id'] == '10001' for image in mapping.values()))
        params = self.page.evaluate.call_args.args[1]
        self.assertEqual(base64.b64decode(params['base64']), b'\xff\xd8\xffsame-photo')
        self.assertEqual(params['mime'], 'image/jpeg')
        # A later invocation reuses only images from this exact shop/draft scope.
        self.upload()
        self.page.evaluate.assert_called_once()

    def test_partial_upload_failure_keeps_completed_image_but_no_failed_cache_entry(self):
        self.load.side_effect = lambda url, *args: (url.encode(), '.jpg')
        self.page.evaluate.side_effect = [
            {'url': 'https://img.pddpic.com/merchant/first.jpg', 'file_id': 1},
            RuntimeError('upload failed'),
        ]
        with self.assertRaisesRegex(RuntimeError, 'upload failed'):
            self.upload()
        cache = json.loads(self.cache.read_text(encoding='utf-8'))
        self.assertEqual(len(cache['images']), 1)
        expected = hashlib.sha256(self.product['main_images'][0].encode()).hexdigest()
        self.assertIn(expected, cache['images'])

    def test_cache_cannot_be_used_for_other_shop(self):
        self.cache.write_text(json.dumps({'scope': {'store': '其他店铺', 'goods_commit_id': '123'},
                                          'images': {}}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '店铺或草稿编号不符'):
            self.upload()
        self.page.evaluate.assert_not_called()

    def test_empty_upload_response_is_not_cached(self):
        self.load.return_value = (b'image', '.jpg')
        self.page.evaluate.side_effect = None
        self.page.evaluate.return_value = {'url': ''}
        with self.assertRaises(ValueError):
            self.upload()
        self.assertFalse(self.cache.exists())

    def test_native_urls_and_file_ids_have_no_custom_whitelist(self):
        for url in ['http://t00img.yangkeduo.com/a.jpeg', '//native-cdn.test/a.jpeg',
                    'https://native-cdn.test/a.jpeg']:
            for file_id in [None, 'native-file-id', 123]:
                with self.subTest(url=url, file_id=file_id):
                    validate_merchant_image({'url': url, 'file_id': file_id})

    def test_native_upload_adapter_sends_bytes_and_returns_asset_without_credential(self):
        from playwright.sync_api import sync_playwright
        script = (Path(__file__).resolve().parents[1] / 'tools' / 'http_draft_upload_image.js').read_text(encoding='utf-8')
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('<body>synthetic upload</body>')
                page.evaluate('''() => {
                  window.calls = [];
                  window.nativeUrl = 'https://img.pddpic.com/merchant/uploaded.jpeg';
                  window.nativeFileId = 7654321;
                  window.nativeFileDomain = 'https://file.pinduoduo.com';
                  window.nativeEndpoint = 'file.pinduoduo.com';
                  window.__pddHttpRequire = key => {
                    if (key === 'zDJg') return {getOtherDomain: async () => nativeFileDomain};
                    if (key !== 'gb/g') throw Error('unexpected module');
                    return {post: async (url, data, options) => {
                      calls.push({url, options});
                      if (url === '/galerie/business/get_signature') {
                        if (data.bucket_tag !== 'mms-goods-image') throw Error('wrong bucket');
                        return {signature: 'synthetic-credential'};
                      }
                      if (url.endsWith('/get_endpoint')) return {endpoint: nativeEndpoint};
                      if (url.endsWith('/v3/store_image')) {
                        if (!(data instanceof FormData) || data.get('upload_sign') !== 'synthetic-credential') throw Error('bad upload');
                        window.uploadedText = await data.get('image').text();
                        return {url:nativeUrl};
                      }
                      if (url === '/garner/mms/file/create') {
                        if (data.url !== nativeUrl) throw Error('wrong image');
                        return nativeFileId;
                      }
                      throw Error('unexpected endpoint');
                    }};
                  };
                }''')
                result = page.evaluate(script, {'base64': base64.b64encode(b'example image bytes').decode(),
                                                'name': 'example.jpg', 'mime': 'image/jpeg'})
                self.assertEqual(result, {'url': 'https://img.pddpic.com/merchant/uploaded.jpeg', 'file_id': 7654321})
                self.assertEqual(page.evaluate('uploadedText'), 'example image bytes')
                self.assertEqual(len(page.evaluate('calls')), 4)
                self.assertNotIn('signature', result)
                for url in ['http://t00img.yangkeduo.com/merchant/uploaded.jpeg',
                            '//merchant-native-cdn.test/image.jpeg',
                            'https://merchant-native-cdn.test/image.jpeg']:
                    page.evaluate('''url => {
                      window.nativeUrl = url;
                      window.nativeFileId = 'native-file-id';
                      window.nativeFileDomain = 'https://native-upload.test';
                      window.nativeEndpoint = 'native-upload.test';
                    }''', url)
                    result = page.evaluate(script, {'base64': base64.b64encode(b'image').decode(),
                                                    'name': 'example.jpg', 'mime': 'image/jpeg'})
                    self.assertEqual(result, {'url': url, 'file_id': 'native-file-id'})
            finally:
                browser.close()
