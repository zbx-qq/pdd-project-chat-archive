"""SKU thumbnail association and upload completion on offline fixtures only."""
import base64
import json
import struct
import tempfile
import time
import unittest
from unittest.mock import patch
import zlib
from pathlib import Path

from pdd_tool.merchant_spec_images import fill_spec_images, verify_spec_images
from pdd_tool.diagnostics import diagnostic_scope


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
        self.diagnostics = diagnostic_scope(self.temp.name)
        self.diagnostics.__enter__()
        a = Path(self.temp.name) / 'a.png'; a.write_bytes(png())
        b = Path(self.temp.name) / 'b.png'; b.write_bytes(png())
        self.prepared = {'dimensions': {'颜色': ['A', 'B'], '型号': ['M']},
                         'product': {'skus': [
                             {'specs': {'颜色': 'A', '型号': 'M'}, 'image_url': 'a'},
                             {'specs': {'颜色': 'B', '型号': 'M'}, 'image_url': 'b'}]},
                         'files': {'a': str(a), 'b': str(b)}}

    def tearDown(self):
        self.page.close()
        self.diagnostics.__exit__(None, None, None)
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

    def test_offscreen_toggle_is_scrolled_and_clicked_once(self):
        self.fixture()
        self.page.evaluate('''()=>{
          const box=document.querySelector('.goods-spec-check');
          box.querySelector('input').checked=false;
          box.addEventListener('click',event=>{if(event.target.tagName==='INPUT')window.toggleClicks=(window.toggleClicks||0)+1});
          const spacer=document.createElement('div');spacer.style.height='2400px';
          document.querySelector('.goods-spec-row').prepend(spacer);
          const tail=document.createElement('div');tail.style.height='1200px';document.body.append(tail);
          const footer=document.createElement('div');footer.style='position:fixed;bottom:0;left:0;width:100%;height:140px;background:white';document.body.append(footer);
          window.scrollTo(0,document.body.scrollHeight);
        }''')
        result = fill_spec_images(self.page, self.prepared, timeout_seconds=3)
        self.assertTrue(result['preview_verified'])
        self.assertEqual(self.page.evaluate('toggleClicks'), 1)
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

    def test_obstructed_toggle_returns_pending_instead_of_stopping_task(self):
        self.fixture()
        self.page.evaluate('''()=>{
          document.querySelector('input[type=checkbox]').checked=false;
          const overlay=document.createElement('div');overlay.style='position:fixed;inset:0;z-index:999';document.body.append(overlay);
        }''')
        reports = []
        started = time.monotonic()
        result = fill_spec_images(self.page, self.prepared, progress=reports.append, action_timeout_ms=200)
        self.assertLess(time.monotonic()-started, 3)
        self.assertEqual(result['error_code'], 'FILL_SPEC_IMAGE_TOGGLE_BLOCKED')
        self.assertEqual(result['toggle']['failed_action'], 'click_toggle')
        self.assertEqual(result['toggle']['attempt_count'], 3)
        self.assertEqual(len(result['toggle']['attempts']), 3)
        evidence = json.loads((Path(self.temp.name)/'spec-image-toggle-failure.json').read_text(encoding='utf-8'))
        self.assertEqual(evidence['failed_action'], 'click_toggle')
        self.assertFalse(result['preview_verified'])
        self.assertEqual(result['selected_file_count'], 0)
        self.assertEqual(reports[-1], result)
        self.assertEqual(self.page.evaluate('uploads'), {})
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

    def test_animated_toggle_uses_element_click_and_waits_one_second_before_upload(self):
        from playwright.sync_api import Locator
        self.fixture()
        self.page.evaluate('''()=>{
          document.querySelector('input[type=checkbox]').checked=false;
          const style=document.createElement('style');style.textContent='@keyframes move{from{transform:translateX(0)}to{transform:translateX(10px)}} .goods-spec-check label{display:inline-block;animation:move .2s infinite alternate linear}';document.head.append(style);
          window.clickedAt=null;window.uploadTimes=[];
          document.querySelector('input[type=checkbox]').addEventListener('click',()=>window.clickedAt=performance.now());
          document.addEventListener('change',event=>{if(event.target.type==='file')uploadTimes.push(performance.now())});
        }''')
        with patch.object(Locator,'scroll_into_view_if_needed',side_effect=AssertionError('No native stable-frame scroll')), \
             patch.object(Locator,'click',side_effect=AssertionError('No native stable-frame click')):
            result=fill_spec_images(self.page,self.prepared,timeout_seconds=3)
        self.assertTrue(result['preview_verified'])
        self.assertEqual(result['toggle']['attempt_count'],1)
        times=self.page.evaluate('({clickedAt,uploadTimes})')
        self.assertTrue(all(t-times['clickedAt']>=950 for t in times['uploadTimes']))
        self.assertEqual(self.page.evaluate('uploads'),{'A':'a.png','B':'b.png'})
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

    def test_toggle_retry_does_not_repeat_file_upload_or_other_fields(self):
        self.fixture()
        self.page.evaluate('''()=>{
          const box=document.querySelector('input[type=checkbox]');box.checked=false;window.toggleClicks=0;
          box.addEventListener('change',()=>{window.toggleClicks++;if(toggleClicks===1)box.checked=false});
        }''')
        result=fill_spec_images(self.page,self.prepared,timeout_seconds=3,action_timeout_ms=100)
        self.assertTrue(result['preview_verified'])
        self.assertEqual(result['toggle']['attempt_count'],2)
        self.assertEqual(result['toggle']['attempts'][0]['action'],'verify_toggle')
        self.assertNotIn('error_code',result['toggle'])
        self.assertEqual(self.page.evaluate('toggleClicks'),2)
        self.assertEqual(self.page.evaluate('uploads'),{'A':'a.png','B':'b.png'})
        self.assertEqual(self.page.evaluate('edits'),4) # two toggle changes, two file selections
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

    def test_checked_toggle_is_not_clicked_again_while_waiting_for_inputs(self):
        self.fixture()
        self.page.evaluate('''()=>{
          window.toggleClicks=0;document.querySelector('input[type=checkbox]').onclick=()=>window.toggleClicks++;
          const inputs=[...document.querySelectorAll('.option input[type=file]')].map(el=>[el.parentElement,el]);
          for(const [,el] of inputs)el.remove();
          setTimeout(()=>{for(const [parent,el] of inputs)parent.append(el)},400);
        }''')
        result=fill_spec_images(self.page,self.prepared,timeout_seconds=3,action_timeout_ms=100)
        self.assertTrue(result['preview_verified'])
        self.assertEqual(result['toggle']['attempt_count'],2)
        self.assertEqual(result['toggle']['attempts'][0]['action'],'wait_image_inputs')
        self.assertEqual(self.page.evaluate('toggleClicks'),0)
        self.assertEqual(self.page.evaluate('uploads'),{'A':'a.png','B':'b.png'})

    def test_toggle_scroll_timeout_records_exact_action_without_selecting_files(self):
        from playwright.sync_api import Locator,TimeoutError
        self.fixture()
        self.page.locator('input[type=checkbox]').evaluate('el=>el.checked=false')
        evaluate=Locator.evaluate
        def scroll_timeout(locator,expression,*args,**kwargs):
            if 'scrollIntoView' in expression:raise TimeoutError('fixture scroll timeout')
            return evaluate(locator,expression,*args,**kwargs)
        with patch.object(Locator,'evaluate',new=scroll_timeout):
            result=fill_spec_images(self.page,self.prepared,action_timeout_ms=100)
        self.assertEqual(result['error_code'],'FILL_SPEC_IMAGE_TIMEOUT')
        self.assertEqual(result['toggle']['failed_action'],'scroll_toggle')
        self.assertEqual(result['toggle']['attempt_count'],3)
        self.assertEqual(self.page.evaluate('uploads'),{})

    def test_preview_is_verified_after_upload_control_is_replaced(self):
        self.fixture()
        self.page.evaluate('''()=>{
          document.addEventListener('change',event=>{
            if(event.target.type==='file')event.target.remove();
          });
        }''')
        result = fill_spec_images(self.page, self.prepared, timeout_seconds=3)
        self.assertTrue(result['preview_verified'])
        self.assertEqual(result['preview_count'], 2)
        self.assertEqual(self.page.locator('input[type=file]').count(), 0)

    def test_css_background_preview_is_verified_after_file_input_is_replaced(self):
        self.fixture(preview=False)
        self.page.evaluate('''()=>{
          for(const row of document.querySelectorAll('.option')){
            row.querySelector('input[type=file]').onchange=event=>{
              const image=document.createElement('div');image.className='MaterialModalButton_v2_imageBox__fixture';
              image.style=`width:80px;height:80px;background-image:url("${URL.createObjectURL(event.target.files[0])}")`;
              event.target.replaceWith(image);
            };
          }
        }''')
        result=fill_spec_images(self.page,self.prepared,timeout_seconds=3)
        self.assertEqual(result['selected_file_count'],2)
        self.assertTrue(result['preview_verified'])
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

    def test_broken_css_background_is_not_a_verified_preview(self):
        self.fixture(preview=False)
        self.page.locator('#A input[type=file]').evaluate('el=>el.outerHTML=`<div class="MaterialModalButton_v2_imageBox__fixture" style="width:80px;height:80px;background-image:url(data:image/png;base64,broken)"></div>`')
        result=verify_spec_images(self.page,self.prepared,timeout_seconds=.3)
        self.assertFalse(result['preview_verified'])

    def test_file_selection_timeout_keeps_pending_and_does_not_retry(self):
        from playwright.sync_api import Locator, TimeoutError
        self.fixture()
        with patch.object(Locator, 'set_input_files', side_effect=TimeoutError('test upload timeout')) as upload:
            result = fill_spec_images(self.page, self.prepared)
        self.assertEqual(upload.call_count, 1)
        self.assertEqual(result['error_code'], 'FILL_SPEC_IMAGE_TIMEOUT')
        self.assertFalse(result['preview_verified'])
        self.assertEqual(result['selected_file_count'], 0)

    def test_connection_errors_are_not_swallowed_as_optional_image_failures(self):
        from playwright.sync_api import Locator, Error
        self.fixture()
        with patch.object(Locator, 'set_input_files', side_effect=Error('Target closed')):
            with self.assertRaises(Error):
                fill_spec_images(self.page, self.prepared)
