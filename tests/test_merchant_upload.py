"""Image interactions on synthetic local pages. Every network request aborted."""
import tempfile
import unittest
from pathlib import Path

from pdd_tool.core import ToolError
from pdd_tool.merchant_upload import choose_local_files, confirm_image_picker, exposed_point, image_dialog, wait_upload_ready


class MerchantUploadTests(unittest.TestCase):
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

    def tearDown(self):
        self.page.close()

    def test_hidden_menu_is_opened_before_real_local_upload_click(self):
        self.page.set_content('''<style>.menu{display:none}#area:hover .menu{display:block}</style>
          <div id="area"><div class="uploadBtnText">上传图片</div><section class="menu">
          <button type="button" onclick="window.initialized=true;if(event.target.tagName!=='INPUT')this.querySelector('input').click()">本地上传
          <input type="file" style="display:none" multiple data-tracking-click-viewid="carousel_img_localfile_upload"
            onchange="window.receivedAfterClick=!!window.initialized"></button></section></div>''')
        self.assertFalse(self.page.get_by_role('button', name='本地上传').is_visible())
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'local-test.png'
            path.write_bytes(b'synthetic-file-only')
            changes = []
            result = choose_local_files(self.page, self.page.locator('#area'), self.page.locator('input'),
                                        'carousel_img_localfile_upload', [str(path)], notify=changes.append)
        self.assertTrue(result['filechooser_used'])
        self.assertEqual(result['selected_file_count'], 1)
        self.assertTrue(self.page.evaluate('receivedAfterClick'))
        self.assertEqual(changes[0]['chooser_stage'], 'opening_upload_menu')

    def test_tile_opening_image_space_uses_modal_upload_without_waiting_for_root_menu(self):
        self.page.set_content('''<div id="area">
          <div class="uploadImgEnter" style="width:96px;height:96px"
            onclick="document.querySelector('#picker').hidden=false">上传图片</div>
          <div hidden><button type="button" onclick="window.rootClicked=true">本地上传
            <input id="original" type="file" multiple style="display:none"
              data-tracking-click-viewid="carousel_img_localfile_upload"></button></div></div>
          <div id="picker" data-testid="beast-core-modal-inner" hidden>
            图片空间
            <button type="button" onclick="if(event.target.tagName!=='INPUT'){window.modalClicks=(window.modalClicks||0)+1;this.querySelector('input').click()}">
              本地上传<input type="file" multiple style="display:none"></button>
          </div><button type="button" onclick="window.saved=true">保存草稿</button>''')
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'requested.png';path.write_bytes(b'fixture')
            result=choose_local_files(self.page,self.page.locator('#area'),self.page.locator('#original'),
                                      'carousel_img_localfile_upload',[str(path)])
        self.assertEqual(result['selected_file_count'],1)
        self.assertEqual(self.page.evaluate('modalClicks'),1)
        self.assertFalse(self.page.evaluate('!!(window.rootClicked||window.saved)'))

    def test_loading_mask_and_disappearing_text_do_not_block_parent_hover(self):
        self.page.set_content('''<style>
          .init-loading{position:fixed;inset:0;background:white;z-index:1000}
          header{position:fixed;top:0;height:130px;width:100%;z-index:100;background:white}
          .menu{display:none}.MaterialModalButton_v2_materialContainer__test:hover .menu{display:block}
          .uploadBtnText{pointer-events:none}
          </style><header>fixed header</header><div class="init-loading">loading</div>
          <div style="height:400px"></div><div id="area">
          <div class="MaterialModalButton_v2_materialContainer__test" style="height:100px;width:240px"
            onmouseenter="this.querySelector('.uploadBtnText')?.remove()">
          <div class="uploadBtnText">上传图片</div><section class="menu">
          <button type="button" onclick="if(event.target.tagName!=='INPUT'){window.uploads=(window.uploads||0)+1;this.querySelector('input').click()}">本地上传
          <input type="file" style="display:none" data-tracking-click-viewid="carousel_img_localfile_upload"></button>
          </section></div></div><div style="height:1000px"></div>
          <button type="button" onclick="window.saved=true">保存草稿</button>
          <button type="button" onclick="window.published=true">提交并上架</button>
          <script>setTimeout(()=>document.querySelector('.init-loading').remove(),700)</script>''')
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'local-test.png'
            path.write_bytes(b'synthetic-file-only')
            result = choose_local_files(self.page, self.page.locator('#area'), self.page.locator('input'),
                                        'carousel_img_localfile_upload', [str(path)])
        self.assertTrue(result['filechooser_used'])
        self.assertEqual(self.page.evaluate('window.uploads'), 1)
        self.assertEqual(self.page.locator('.uploadBtnText').count(), 0)
        self.assertFalse(self.page.evaluate('!!(window.saved || window.published)'))

    def test_loading_timeout_leaves_mask_and_buttons_untouched(self):
        self.page.set_content('''<div class="init-loading">loading</div>
          <button type="button" onclick="window.clicked=true">本地上传</button>''')
        with self.assertRaises(ToolError) as error:
            wait_upload_ready(self.page, timeout_seconds=0.2)
        self.assertEqual(error.exception.code, 'FILL_FORM_LOADING')
        self.assertEqual(self.page.locator('.init-loading:visible').count(), 1)
        self.assertFalse(self.page.evaluate('!!window.clicked'))

    def test_upload_tile_inside_wide_container_is_the_actual_trigger(self):
        # Matches the supplied DOM: the row-sized parent has no menu handler.
        # Hovering/clicking its center succeeds as a mouse action but does nothing.
        self.page.set_content('''<div id="area"><div
          class="MaterialModalButton_v2_materialContainer__test" style="width:1000px;height:160px">
          <section><div class="uploadImgEnter" style="width:96px;height:96px;display:flex"
            onmouseenter="window.tileEntered=true;this.style.display='none';this.nextElementSibling.style.display='block'">
          <div class="uploadBtnText" style="pointer-events:none">上传图片</div></div>
          <section class="uploadImgEnter uploadImgEnterNew" style="display:none;width:96px;height:96px">
          <button type="button">图片空间上传</button>
          <button type="button" onclick="if(event.target.tagName!=='INPUT')this.querySelector('input').click()">本地上传
          <input type="file" style="display:none" data-tracking-click-viewid="carousel_img_localfile_upload"></button>
          </section></section></div></div>''')
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'local-test.png'
            path.write_bytes(b'synthetic-file-only')
            result = choose_local_files(self.page, self.page.locator('#area'), self.page.locator('input'),
                                        'carousel_img_localfile_upload', [str(path)])
        self.assertTrue(result['filechooser_used'])
        self.assertTrue(self.page.evaluate('window.tileEntered'))
        self.assertEqual(result['selected_file_count'], 1)

    def test_covered_tile_is_not_a_valid_mouse_target(self):
        self.page.set_content('''<div id="tile" style="width:96px;height:96px">上传图片</div>
          <div style="position:fixed;inset:0;z-index:10">遮罩</div>''')
        self.assertIsNone(exposed_point(self.page.locator('#tile')))

    def test_click_only_upload_tile_opens_native_file_chooser_once(self):
        self.page.set_content('''<div id="area">
          <div class="uploadImgEnter" style="width:96px;height:96px"
            onclick="window.tileClicks=(window.tileClicks||0)+1;this.style.display='none';this.nextElementSibling.style.display='block'">上传图片</div>
          <section class="uploadImgEnter uploadImgEnterNew" style="display:none">
          <button type="button" onclick="if(event.target.tagName!=='INPUT')this.querySelector('input').click()">本地上传
          <input type="file" style="display:none" data-tracking-click-viewid="carousel_img_localfile_upload"></button>
          </section></div>''')
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'local-test.png'
            path.write_bytes(b'synthetic-file-only')
            result = choose_local_files(self.page, self.page.locator('#area'), self.page.locator('input'),
                                        'carousel_img_localfile_upload', [str(path)])
        self.assertTrue(result['filechooser_used'])
        self.assertEqual(self.page.evaluate('window.tileClicks'), 1)

    def picker(self, name='current.png', selected=True, selected_count=1, extra=''):
        self.page.set_content(f'''<script>window.saved=false;window.published=false;window.confirmed=false;</script>
          <button type="button" onclick="saved=true">保存草稿</button>
          <button type="button" onclick="published=true">提交并上架</button>
          <div data-testid="beast-core-modal-inner"><h2>图片空间</h2><span id="selected">已选择{selected_count}张</span>
          <div><label><input id="wanted" type="checkbox" {'checked' if selected else ''}
            onchange="document.getElementById('selected').textContent='已选择1张'"><span>{name}</span></label></div>
          {extra}<button type="button" onclick="confirmed=true;this.parentElement.remove()">确认</button></div>''')

    def test_confirm_is_scoped_to_picker_and_this_runs_selected_file(self):
        self.picker()
        result = confirm_image_picker(self.page, ['current.png'], {})
        self.assertTrue(result['confirmation_clicked'])
        self.assertTrue(self.page.evaluate('confirmed'))
        self.assertFalse(self.page.evaluate('saved || published'))

    def test_matching_counter_with_other_selected_material_is_rejected(self):
        self.picker(selected=False, selected_count=1, extra='<label><input type="checkbox" checked>old.png</label>')
        with self.assertRaises(ToolError) as error:
            confirm_image_picker(self.page, ['current.png'], {})
        self.assertEqual(error.exception.code, 'FILL_IMAGE_SELECTION_EXTRA')
        self.assertFalse(self.page.evaluate('confirmed || saved || published'))
        self.assertFalse(self.page.locator('#wanted').is_checked())

    def test_only_requested_file_is_checked_before_confirm(self):
        self.picker(selected=False, selected_count=0)
        state = {}
        first = confirm_image_picker(self.page, ['current.png'], state)
        self.assertIn('waiting', first)
        self.assertTrue(self.page.locator('#wanted').is_checked())
        self.assertFalse(self.page.evaluate('confirmed'))
        second = confirm_image_picker(self.page, ['current.png'], state)
        self.assertTrue(second['confirmation_clicked'])
        self.assertFalse(self.page.evaluate('saved || published'))

    def test_missing_filename_does_not_confirm_existing_shop_assets(self):
        self.picker(name='old.png')
        result = confirm_image_picker(self.page, ['current.png'], {})
        self.assertIn('waiting', result)
        self.assertFalse(self.page.evaluate('confirmed || saved || published'))

    def test_crop_and_advanced_editors_are_not_accepted_as_image_picker(self):
        for heading, content, code in [('图片裁剪', '裁剪图片', 'FILL_IMAGE_CROP_REQUIRED'),
                                       ('商详装修', '上传图片 拖拽组件 保存并退出', 'FILL_DETAIL_EDITOR_UNVERIFIED')]:
            with self.subTest(heading=heading):
                self.page.set_content(f'<div data-testid="beast-core-modal-inner"><h2>{heading}</h2>{content}</div>')
                with self.assertRaises(ToolError) as error:
                    image_dialog(self.page)
                self.assertEqual(error.exception.code, code)
