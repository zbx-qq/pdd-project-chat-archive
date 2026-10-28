"""SKU thumbnail association and upload completion on offline fixtures only."""
import base64
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from pdd_tool.merchant_spec_images import fill_spec_images, verify_spec_images


def png():
    def chunk(kind, content):
        return struct.pack('>I', len(content)) + kind + content + struct.pack('>I', zlib.crc32(kind + content))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 32, 32, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\x00' + b'\xff\x00\x00' * 32) * 32)) + chunk(b'IEND', b''))


class SpecImageTests(unittest.TestCase):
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
        self.page.route('**/*', lambda route: route.abort())
        self.temp = tempfile.TemporaryDirectory()
        a = Path(self.temp.name) / 'a.png'; a.write_bytes(png())
        b = Path(self.temp.name) / 'b.png'; b.write_bytes(png())
        self.prepared = {'dimensions': {'颜色': ['A', 'B'], '型号': ['M']},
                         'product': {'skus': [
                             {'specs': {'颜色': 'A', '型号': 'M'}, 'image_url': 'a'},
                             {'specs': {'颜色': 'B', '型号': 'M'}, 'image_url': 'b'}]},
                         'files': {'a': str(a), 'b': str(b)}}

    def tearDown(self):
        self.page.close()
        self.temp.cleanup()

    def fixture(self, *, preview=True, placeholder=False):
        # Reverse DOM order to catch index-based image/SKU association bugs.
        self.page.set_content('''<div class="goods-spec-row">
          <input placeholder="规格类型1" value="颜色">
          <div class="goods-spec-check"><label>添加图片<input type="checkbox" checked></label></div>
          <div class="option" id="B"><input placeholder="请输入规格名称" value="B"><input type="file"></div>
          <div class="option" id="A"><input placeholder="请输入规格名称" value="A"><input type="file"></div></div>
          <button onclick="window.saved=true">保存草稿</button><button onclick="window.published=true">提交并上架</button>''')
        self.page.evaluate('''({preview,placeholder})=>{window.uploads={};window.edits=0;
          document.addEventListener('change',()=>window.edits++);
          for(const row of document.querySelectorAll('.option')){
            if(placeholder){const img=new Image();img.src=placeholder;row.append(img)}
            row.querySelector('input[type=file]').onchange=event=>{
              window.uploads[row.id]=event.target.files[0].name;
              if(preview){setTimeout(()=>{const img=new Image();img.src=URL.createObjectURL(event.target.files[0]);row.append(img)},100)}
            }
          }}''', {'preview': preview, 'placeholder': 'data:image/png;base64,' + base64.b64encode(png()).decode() if placeholder else ''})

    def test_uploads_match_named_option_and_wait_for_loaded_previews(self):
        self.fixture()
        result = fill_spec_images(self.page, self.prepared, timeout_seconds=3)
        self.assertTrue(result['preview_verified'])
        self.assertEqual(result['preview_count'], 2)
        self.assertEqual(self.page.evaluate('uploads'), {'A': 'a.png', 'B': 'b.png'})
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

    def test_selected_file_and_existing_placeholder_do_not_mean_upload_success(self):
        self.fixture(preview=False, placeholder=True)
        result = fill_spec_images(self.page, self.prepared, timeout_seconds=.3)
        self.assertEqual(result['selected_file_count'], 2)
        self.assertEqual(result['preview_count'], 0)
        self.assertFalse(result['preview_verified'])

    def test_same_total_count_does_not_hide_an_option_without_image(self):
        self.fixture(preview=False)
        self.page.evaluate('''src=>{for(let i=0;i<2;i++){const img=new Image();img.src=src;
          document.querySelector('#A').append(img)}}''', 'data:image/png;base64,' + base64.b64encode(png()).decode())
        result = verify_spec_images(self.page, self.prepared, timeout_seconds=.3)
        self.assertFalse(result['preview_verified'])
        self.assertEqual(result['preview_count'], 0)
        self.assertEqual(self.page.evaluate('edits'), 0)

    def test_broken_image_and_failure_message_are_reported_without_retry_upload(self):
        self.fixture(preview=False)
        self.page.locator('#A').evaluate('el=>{el.append(document.createTextNode("上传失败")); const img=new Image();img.src="data:image/png;base64,broken";el.append(img)}')
        result = verify_spec_images(self.page, self.prepared, timeout_seconds=.3)
        self.assertFalse(result['preview_verified'])
        self.assertTrue(result['items'][0]['upload_failed'])
        self.assertEqual(self.page.evaluate('edits'), 0)
