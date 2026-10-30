"""Synthetic data and local browser pages only; no merchant-site operations."""
import copy
import hashlib
import json
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

from pdd_tool.core import Store, ToolError
from pdd_tool.merchant_fill import add_spec_type, build_specs, fill_product, fill_sku_table, fill_spec_value, prepare_product, select_spec_type, upload_images
from tests.test_merchant_adapter import virtual_fixture
from tests.test_workflow import synthetic_product


class FillPlanTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = Store(self.root)
        self.product = synthetic_product()
        self.product['category_id'] = '3045'
        for sku in self.product['skus']:
            sku['group_price_cents'] = sku['price_cents']
            sku['single_price_cents'] = sku['price_cents'] + 100
        self.store.save_product(self.product, 'synthetic-test-only')
        self.store.authorize('999999', '测试店铺', 'synthetic-test-only', 'test')
        # Header-only synthetic files exercise hashes and type checks, not an
        # image decoder or any real collected product's image contents.
        data = b'\x89PNG\r\n\x1a\nsynthetic-test-only'
        path = self.root / 'synthetic.png'
        path.write_bytes(data)
        urls = {url for group in ('main_images', 'detail_images', 'sku_images') for url in self.product[group]}
        for url in urls:
            self.store.db.execute('INSERT INTO assets VALUES(?,?,?,?)', ('999999', url, str(path), hashlib.sha256(data).hexdigest()))
        self.store.db.commit()

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def test_readonly_plan_preserves_both_prices_zero_stock_and_source(self):
        before = self.store.product('999999')
        plan = prepare_product(self.root, '999999', '测试店铺')
        self.assertEqual(list(plan['dimensions']), ['颜色', '型号'])
        self.assertEqual(plan['product']['skus'][0]['stock'], 0)
        self.assertEqual(plan['product']['skus'][0]['single_price_cents'], 1334)
        self.assertEqual(self.store.product('999999'), before)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM drafts').fetchone()[0], 0)

    def test_mismatched_store_stops_before_browser(self):
        with self.assertRaises(ToolError) as error:
            prepare_product(self.root, '999999', '其他店铺')
        self.assertEqual(error.exception.code, 'FILL_RIGHTS_MISSING')

    def test_old_capture_removes_only_known_service_card_from_fill_plan(self):
        product = copy.deepcopy(self.product)
        original = product['main_images'][0]
        card = 'https://promotion.pddpic.com/promo/ddp/houtiannei/3fbe446c-5647-4c19-8865-a1f5980e7f4e.png?transform=small'
        images = [original + f'?image={i}' for i in range(10)]
        product['main_images'] = images + [card]
        self.store.save_product(product, 'synthetic-test-only')
        plan = prepare_product(self.root, '999999', '测试店铺', require_assets=False)
        self.assertEqual(plan['main_urls'], images)
        self.assertEqual(plan['product']['main_images'], images)
        self.assertEqual(plan['product']['excluded_main_images'][0]['url'], card)
        self.assertNotIn(card, plan['missing_asset_urls'])
        self.assertEqual(self.store.product('999999')['main_images'], images + [card])

    def test_image_precheck_reports_the_specific_failed_requirement(self):
        cases = [([], self.product['detail_images'], '没有采集到商品主图'),
                 ([f'https://images.example/{i}.png' for i in range(11)], self.product['detail_images'], '当前有11张商品主图'),
                 (self.product['main_images'], [], '没有采集到商品详情图')]
        for main, detail, message in cases:
            with self.subTest(message=message):
                product = copy.deepcopy(self.product)
                product['main_images'], product['detail_images'] = main, detail
                self.store.save_product(product, 'synthetic-test-only')
                with self.assertRaises(ToolError) as error:
                    prepare_product(self.root, '999999', '测试店铺', require_assets=False)
                self.assertEqual(error.exception.code, 'FILL_IMAGES_MISSING')
                self.assertIn(message, str(error.exception))

    def test_h5_preparation_uses_edits_but_cli_default_preserves_source(self):
        edited = copy.deepcopy(self.product)
        edited['title'] = '修改后的合成标题'
        for sku in edited['skus']:
            sku['stock'] = 0
            sku['group_price_cents'] = 1880
            sku['single_price_cents'] = 2190
        self.store.db.execute('UPDATE products SET edited_json=? WHERE goods_id=?', (json.dumps(edited), '999999'))
        self.store.db.commit()
        current = prepare_product(self.root, '999999', '测试店铺', edited=True)
        original = prepare_product(self.root, '999999', '测试店铺')
        self.assertEqual(current['product']['title'], '修改后的合成标题')
        self.assertEqual(current['product']['skus'][0]['single_price_cents'], 2190)
        self.assertEqual(original['product']['title'], self.product['title'])

    def test_local_preview_reports_missing_files_without_treating_them_as_uploaded(self):
        (self.root / 'synthetic.png').unlink()
        preview = prepare_product(self.root, '999999', '测试店铺', edited=True, require_assets=False)
        self.assertTrue(preview['missing_asset_urls'])
        self.assertEqual(preview['files'], {})
        with self.assertRaises(ToolError):
            prepare_product(self.root, '999999', '测试店铺', edited=True)

    def test_missing_combination_is_not_synthesized(self):
        product = copy.deepcopy(self.product)
        product['skus'].append({**product['skus'][0], 'specs': {'型号': 'Model B', '颜色': '黑色'}})
        self.store.save_product(product, 'synthetic-test-only')
        with self.assertRaises(ToolError) as error:
            prepare_product(self.root, '999999', '测试店铺')
        self.assertEqual(error.exception.code, 'FILL_SKU_MATRIX')

    def test_changed_asset_is_rejected(self):
        (self.root / 'synthetic.png').write_bytes(b'changed')
        with self.assertRaises(ToolError) as error:
            prepare_product(self.root, '999999', '测试店铺')
        self.assertEqual(error.exception.code, 'FILL_ASSET_CHANGED')

    def test_source_dimension_cannot_turn_into_a_save_button_click(self):
        product = copy.deepcopy(self.product)
        for sku in product['skus']:
            sku['specs']['保存草稿'] = sku['specs'].pop('型号')
        self.store.save_product(product, 'synthetic-test-only')
        with self.assertRaises(ToolError) as error:
            prepare_product(self.root, '999999', '测试店铺')
        self.assertEqual(error.exception.code, 'FILL_SPEC_NAME_INVALID')

    def test_main_images_finish_before_title_and_progress_is_saved_before_upload(self):
        page = MagicMock()
        page.url = 'https://mms.pinduoduo.com/test-not-navigated'
        empty = MagicMock()
        empty.count.return_value = 0
        title = MagicMock()
        title.count.return_value = 1
        title.scroll_into_view_if_needed.side_effect = AssertionError('Completed forms must stay at their current position')
        state = {'title': ''}
        title.input_value.side_effect = lambda: state['title']
        events = []

        def fill(value):
            events.append('title')
            state['title'] = value

        title.fill.side_effect = fill
        page.locator.side_effect = lambda selector: title if selector.startswith('input[placeholder^=') else empty
        page.get_by_text.return_value.count.return_value = 1
        page.get_by_text.return_value.nth.return_value.is_visible.return_value = True
        prepared = {'goods_id': 'test', 'expected_store': '测试店铺', 'product': {'title': '合成标题'}, 'dimensions': {'型号': ['A']}}
        stages = []

        def upload(page_arg, prepared_arg, kind, progress=None):
            self.assertEqual(stages[-1], 'main_images' if kind == 'main' else 'detail_images')
            events.append(kind)
            return {'preview_count': 1}

        with patch('pdd_tool.merchant_fill.upload_images', side_effect=upload), \
             patch('pdd_tool.merchant_fill.verify_filled_images', return_value={'main': 1, 'detail': 1}), \
             patch('pdd_tool.merchant_fill.build_specs'), \
             patch('pdd_tool.merchant_fill.fill_spec_images', return_value={'status': 'pending', 'reason': '添加图片超时', 'error_code': 'FILL_SPEC_IMAGE_TIMEOUT', 'preview_verified': False}), \
             patch('pdd_tool.merchant_fill.fill_sku_table', return_value={'filled_count': 1, 'readback_count': 1}) as prices:
            result = fill_product(page, prepared, progress=lambda report: stages.append(report.get('current_stage')))
        self.assertEqual(events, ['main', 'title', 'detail'])
        self.assertEqual(result['current_stage'], 'stopped_for_review')
        self.assertEqual(result['status'], 'known_fields_filled_without_saving')
        title.scroll_into_view_if_needed.assert_not_called()
        self.assertFalse(result['draft_saved'])
        prices.assert_called_once()
        self.assertEqual(result['completed']['skus']['readback_count'], 1)
        self.assertEqual(result['completed']['sku_images']['error_code'], 'FILL_SPEC_IMAGE_TIMEOUT')
        self.assertIn('添加图片超时', result['pending'])
        page.get_by_role.assert_not_called()

    def test_image_probe_limits_only_the_plan_and_does_not_reach_specs_or_prices(self):
        page = MagicMock()
        page.url = 'https://mms.pinduoduo.com/test-not-navigated'
        empty = MagicMock()
        empty.count.return_value = 0
        title = MagicMock()
        title.count.return_value = 1
        value = {'title': ''}
        title.input_value.side_effect = lambda: value['title']
        title.fill.side_effect = lambda text: value.update(title=text)
        page.locator.side_effect = lambda selector: title if selector.startswith('input[placeholder^=') else empty
        page.get_by_text.return_value.count.return_value = 1
        page.get_by_text.return_value.nth.return_value.is_visible.return_value = True
        prepared = {'goods_id': 'test', 'expected_store': '测试店铺', 'product': {'title': '合成标题'},
                    'main_urls': ['main-a', 'main-b'], 'detail_urls': ['detail-a', 'detail-b']}
        batches = []

        def upload(page_arg, plan, kind, progress=None):
            batches.append((kind, list(plan['main_urls' if kind == 'main' else 'detail_urls'])))
            return {'preview_count': 1}

        with patch('pdd_tool.merchant_fill.upload_images', side_effect=upload), \
             patch('pdd_tool.merchant_fill.verify_filled_images', return_value={'main': 1, 'detail': 1}), \
             patch('pdd_tool.merchant_fill.build_specs') as specs, \
             patch('pdd_tool.merchant_fill.fill_sku_table') as prices:
            result = fill_product(page, prepared, images_only=True, image_limit=1)
        self.assertEqual(batches, [('main', ['main-a']), ('detail', ['detail-a'])])
        self.assertEqual(len(prepared['main_urls']), 2)
        self.assertEqual(len(prepared['detail_urls']), 2)
        self.assertEqual(result['status'], 'image_probe_filled_without_saving')
        specs.assert_not_called()
        prices.assert_not_called()
        self.assertFalse(result['draft_saved'])


class FillTableTests(unittest.TestCase):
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
        self.page = self.browser.new_page(viewport={'width': 1600, 'height': 1000})
        self.page.route('**/*', lambda route: route.abort())

    def tearDown(self):
        self.page.close()

    def test_moving_offscreen_add_button_creates_each_requested_row_once(self):
        self.page.set_content('''<div style="height:1600px"></div>
          <div class="goods-spec"><button type="button" onclick="add()">添加规格类型(0/2)</button></div>
          <div style="height:1600px"></div>
          <button onclick="window.saved=true">保存草稿</button><button onclick="window.published=true">提交并上架</button>
          <style>@keyframes moving {from{transform:translateY(-1px)}to{transform:translateY(1px)}}
          .goods-spec>button{animation:moving .25s linear infinite alternate}</style>
          <script>window.added=0;function add(){
            window.added++;const row=document.createElement('div');row.className='goods-spec-row';
            const input=document.createElement('input');input.placeholder='规格类型'+window.added;
            row.append(input);document.querySelector('.goods-spec').append(row);
          }</script>''')
        spec = self.page.locator('.goods-spec')
        for index in (1, 2):
            field = add_spec_type(self.page, spec, index)
            self.assertEqual(field.get_attribute('placeholder'), f'规格类型{index}')
        self.assertEqual(self.page.evaluate('added'), 2)
        self.assertEqual(self.page.locator('.goods-spec-row').count(), 2)
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

    def test_add_button_is_not_activated_behind_an_overlay_or_when_disabled(self):
        for blocked in ('overlay', 'disabled'):
            with self.subTest(blocked=blocked):
                self.page.set_content('''<div class="goods-spec"><button type="button" onclick="window.added=true">添加规格类型(0/2)</button></div>''')
                if blocked == 'overlay':
                    self.page.evaluate('''()=>{const el=document.createElement('div');el.style='position:fixed;inset:0;z-index:99';document.body.append(el)}''')
                else:
                    self.page.locator('button').evaluate('el=>el.disabled=true')
                with self.assertRaises(ToolError) as error:
                    add_spec_type(self.page, self.page.locator('.goods-spec'), 1)
                self.assertEqual(error.exception.code, 'FILL_SPEC_ADD_UNAVAILABLE')
                self.assertFalse(self.page.evaluate('!!window.added'))

    def test_add_button_does_not_repeat_activation_when_no_row_appears(self):
        self.page.set_content('''<div class="goods-spec"><button type="button" onclick="window.added=(window.added||0)+1">添加规格类型(0/2)</button></div>''')
        with self.assertRaises(ToolError) as error:
            add_spec_type(self.page, self.page.locator('.goods-spec'), 1)
        self.assertEqual(error.exception.code, 'FILL_SPEC_ADD_NOT_CONFIRMED')
        self.assertEqual(self.page.evaluate('added'), 1)

    def test_spec_selector_does_not_click_an_overlay_or_save_button(self):
        self.page.set_content('''<input readonly placeholder="规格类型2" onclick="window.opened=true">
          <button type="button" onclick="window.saved=true">保存草稿</button>
          <div style="position:fixed;inset:0;z-index:99" onclick="window.overlayClicked=true"></div>''')
        with self.assertRaises(ToolError) as error:
            select_spec_type(self.page,self.page.locator('input'),'型号')
        self.assertEqual(error.exception.code,'FILL_SPEC_CONTROL_COVERED')
        self.assertFalse(self.page.evaluate('!!(window.opened||window.saved||window.overlayClicked)'))

    def test_add_five_colors_and_thirty_one_models_via_dropdown_and_appended_inputs(self):
        self.page.set_content('''<div class="goods-spec"><button type="button" onclick="addRow()">添加规格类型(0/2)</button></div>
          <div id="options" style="display:none"><div role="option" onclick="choose('颜色')">颜色</div>
          <div role="option" onclick="choose('型号')">型号</div></div>
          <button type="button" onclick="window.saved=true">保存草稿</button>
          <button type="button" onclick="window.published=true">提交并上架</button>
          <script>
          let selectedField;
          function choose(name){selectedField.value=name;document.querySelector('#options').style.display='none'}
          function addOption(container){
            const input=document.createElement('input');input.placeholder='请输入规格名称';
            input.onblur=()=>{if(input.value && input===container.lastElementChild)addOption(container)};
            container.append(input);
          }
          function addRow(){
            const index=document.querySelectorAll('.goods-spec-row').length+1;
            const row=document.createElement('div');row.className='goods-spec-row';
            const type=document.createElement('input');type.placeholder='规格类型'+index;type.readOnly=true;
            type.onclick=()=>{selectedField=type;document.querySelector('#options').style.display='block'};
            row.append(type);const values=document.createElement('div');row.append(values);addOption(values);
            document.querySelector('.goods-spec').append(row);
          }
          </script>''')
        dimensions = {'颜色': [f'测试色{i}' for i in range(5)], '型号': [f'测试型号{i}' for i in range(31)]}
        updates = []
        build_specs(self.page, dimensions, progress=updates.append)
        for index, (name, values) in enumerate(dimensions.items(), 1):
            row = self.page.locator('.goods-spec-row').nth(index-1)
            self.assertEqual(row.locator(f'input[placeholder="规格类型{index}"]').input_value(), name)
            actual = row.locator('input[placeholder="请输入规格名称"]').evaluate_all('els=>els.map(el=>el.value).filter(Boolean)')
            self.assertEqual(actual, values)
        self.assertEqual(updates[-1], {'name': '型号', 'filled_count': 31, 'expected_count': 31})
        self.assertFalse(self.page.evaluate('!!(window.saved || window.published)'))

    def test_all_155_virtual_skus_are_filled_and_read_back_by_combination(self):
        styles = [f'合成颜色{i}' for i in range(5)]
        models = [f'合成型号{i}' for i in range(31)]
        rows = [{'specs': {'款式': style, '型号': model}, 'stock': index,
                 'group_price_cents': 100 + index, 'single_price_cents': 500 + index}
                for index, (style, model) in enumerate((s, m) for s in styles for m in models)]
        records = [{'style': row['specs']['款式'], 'model': row['specs']['型号'],
                    'stock': 999, 'group': '', 'single': ''} for row in reversed(rows)]
        html = virtual_fixture().replace('<thead>', '<thead data-testid="beast-core-table-middle-thead">')
        html = re.sub(r'window.records = [^\n]+', lambda _: 'window.records = ' + json.dumps(records) + ';', html)
        self.page.set_content(html)
        updates = []
        result = fill_sku_table(self.page, {'dimensions': {'款式': styles, '型号': models},
                                          'product': {'skus': rows}}, progress=updates.append)
        self.assertEqual(result, {'filled_count': 155, 'readback_count': 155, 'expected_count': 155})
        self.assertEqual(updates[-1]['readback_count'], 155)
        actual = {(r['style'], r['model']): r for r in self.page.evaluate('records')}
        for row in rows:
            record = actual[(row['specs']['款式'], row['specs']['型号'])]
            self.assertEqual(int(record['stock']), row['stock'])
            self.assertEqual(round(float(record['group']) * 100), row['group_price_cents'])
            self.assertEqual(round(float(record['single']) * 100), row['single_price_cents'])
        self.assertFalse(self.page.evaluate('saved || published'))

    def test_spec_typing_waits_for_debounced_component_before_leaving_field(self):
        self.page.set_content('''<div class="goods-spec"><button type="button" onclick="addRow()">添加规格类型(0/2)</button></div>
          <script>
          function addInput(container){
            const input=document.createElement('input');input.placeholder='请输入规格名称';
            let committed='', timer;
            input.oninput=()=>{clearTimeout(timer);timer=setTimeout(()=>committed=input.value,250)};
            input.onblur=()=>{input.value=committed;if(committed && input===container.lastElementChild)addInput(container)};
            container.append(input);
          }
          function addRow(){
            const row=document.createElement('div');row.className='goods-spec-row';
            row.innerHTML='<input readonly placeholder="规格类型1" value="颜色"><div class="values"></div>';
            document.querySelector('.goods-spec').append(row);addInput(row.querySelector('.values'));
          }
          </script>''')
        values = ['合成颜色一', '合成颜色二', '【合成样式】透明软壳']
        build_specs(self.page, {'颜色': values})
        actual = self.page.locator('.values input').evaluate_all('els=>els.map(el=>el.value).filter(Boolean)')
        self.assertEqual(actual, values)

    def test_partial_spec_is_replaced_in_its_own_slot_without_duplicate_options(self):
        self.page.set_content('''<div id="values"><input value="前一个已确认型号"><input id="current"></div>
          <button type="button" onclick="window.saved=true">保存草稿</button>
          <button type="button" onclick="window.published=true">提交并上架</button>
          <script>
          window.writes=0;window.characterKeys=0;
          const current=document.querySelector('#current');
          current.onkeydown=event=>{if(event.key.length===1)window.characterKeys++};
          current.oninput=()=>{
            window.writes++;
            if(window.writes===1)current.value=current.value.slice(2);
            if(document.querySelectorAll('#values input').length===2){
              document.querySelector('#values').append(document.createElement('input'));
            }
          };
          </script>''')
        options = self.page.locator('#values input')
        fill_spec_value(self.page, options, 1, 'iPhone 16 Pro Max', ['前一个已确认型号', 'iPhone 16 Pro Max'])
        self.assertEqual(options.evaluate_all('els=>els.map(el=>el.value)'),
                         ['前一个已确认型号', 'iPhone 16 Pro Max', ''])
        self.assertEqual(self.page.evaluate('writes'), 2)
        self.assertEqual(self.page.evaluate('characterKeys'), 0)
        self.assertFalse(self.page.evaluate('!!(window.saved || window.published)'))

    def test_spec_repair_stops_if_an_earlier_option_has_changed(self):
        self.page.set_content('<div id="values"><input value="其他人改过的型号"><input value="hone 16 Pro Max"></div>')
        options = self.page.locator('#values input')
        before = options.evaluate_all('els=>els.map(el=>el.value)')
        with self.assertRaises(ToolError) as error:
            fill_spec_value(self.page, options, 1, 'iPhone 16 Pro Max', ['前一个已确认型号', 'iPhone 16 Pro Max'])
        self.assertEqual(error.exception.code, 'FILL_SPEC_CONFLICT')
        self.assertEqual(options.evaluate_all('els=>els.map(el=>el.value)'), before)

    def test_late_blur_reset_is_repaired_before_reporting_spec_committed(self):
        self.page.set_content('''<div id="values"><input value="前一个型号"><input id="current"></div>
          <button type="button" onclick="window.saved=true">保存草稿</button>
          <script>window.writes=0;window.blurs=0;
          const current=document.querySelector('#current');
          current.oninput=()=>window.writes++;
          current.onblur=()=>{
            if(++window.blurs===1)setTimeout(()=>current.value='',650);
            if(document.querySelectorAll('#values input').length===2)
              document.querySelector('#values').append(document.createElement('input'));
          };</script>''')
        options=self.page.locator('#values input')
        fill_spec_value(self.page,options,1,'iPhone 16',['前一个型号','iPhone 16'])
        self.assertEqual(options.evaluate_all('els=>els.map(el=>el.value)'),['前一个型号','iPhone 16',''])
        self.assertEqual(self.page.evaluate('writes'),2)
        self.assertFalse(self.page.evaluate('!!window.saved'))

    def upload_fixture(self, action):
        self.page.set_content('''<div id="goods_create"><div class="Form_item_test"><label class="Form_itemLabelContent_test">商品轮播图</label>
          <span id="counter">已上传0/10张</span><div id="previews"></div>
          <button type="button" onclick="window.localUploadClicked=true;if(event.target.tagName!=='INPUT')this.querySelector('input').click()">本地上传
            <input type="file" multiple style="display:none" data-tracking-click-viewid="carousel_img_localfile_upload"></button>
          <span id="error"></span></div></div>''')
        self.page.locator('input[type=file]').evaluate('(el,action)=>el.addEventListener("change",()=>{eval(action)})', action)

    def test_upload_counter_without_visible_previews_is_not_success(self):
        self.upload_fixture("document.getElementById('counter').textContent='已上传1/10张';")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'test.png'
            path.write_bytes(b'synthetic-file-selection-only')
            observations = []
            with self.assertRaises(ToolError) as error:
                upload_images(self.page, {'main_urls': ['test'], 'files': {'test': str(path)}}, 'main', progress=observations.append, timeout_seconds=.2)
        self.assertEqual(error.exception.code, 'FILL_UPLOAD_TIMEOUT')
        self.assertEqual(observations[-1]['page_uploaded_count'], 1)
        self.assertEqual(observations[-1]['preview_count'], 0)
        self.assertEqual(observations[0]['state'], 'selecting_files')
        self.assertNotEqual(observations[-1]['state'], 'previews_ready')

    def test_selected_files_and_local_preview_do_not_override_zero_upload_counter(self):
        self.upload_fixture("document.getElementById('previews').innerHTML='<div class=MaterialModalButton_v2_imageBox__test style=width:20px;height:20px></div>';")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'test.png'
            path.write_bytes(b'synthetic-file-selection-only')
            observations = []
            with self.assertRaises(ToolError) as error:
                upload_images(self.page, {'main_urls': ['test'], 'files': {'test': str(path)}}, 'main', progress=observations.append, timeout_seconds=.2)
        self.assertEqual(error.exception.code, 'FILL_UPLOAD_TIMEOUT')
        self.assertEqual(observations[-1]['selected_file_count'], 1)
        self.assertEqual(observations[-1]['preview_count'], 1)
        self.assertEqual(observations[-1]['page_uploaded_count'], 0)

    def test_upload_failure_text_stops_without_waiting_out_timeout(self):
        self.upload_fixture("document.getElementById('error').textContent='上传失败：测试提示';")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'test.png'
            path.write_bytes(b'synthetic-file-selection-only')
            with self.assertRaises(ToolError) as error:
                upload_images(self.page, {'main_urls': ['test'], 'files': {'test': str(path)}}, 'main', timeout_seconds=1)
        self.assertEqual(error.exception.code, 'FILL_UPLOAD_REJECTED')

    def test_uploaded_counter_and_visible_thumbnail_must_stay_ready(self):
        self.upload_fixture("document.getElementById('counter').textContent='已上传1/10张';document.getElementById('previews').innerHTML='<div class=MaterialModalButton_v2_imageBox__test style=width:20px;height:20px></div>';")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'test.png'
            path.write_bytes(b'synthetic-file-selection-only')
            result = upload_images(self.page, {'main_urls': ['test'], 'files': {'test': str(path)}}, 'main', timeout_seconds=3)
        self.assertEqual(result['state'], 'previews_ready')
        self.assertEqual(result['preview_count'], 1)
        self.assertEqual(result['page_uploaded_count'], 1)
        self.assertTrue(result['filechooser_used'])
        self.assertTrue(self.page.evaluate('localUploadClicked'))

    def test_detail_fifty_image_counter_and_empty_decoration_toast_are_recorded(self):
        self.page.set_content('''<div id="goods_create"><div id="detail_pic"><span>已上传0/50张</span>
          <div class="quick_decoration_v2_operateContainer__test"><button type="button"
            onclick="if(event.target.tagName!=='INPUT')this.querySelector('input').click()">本地上传
          <input type="file" style="display:none" data-tracking-click-viewid="detail_img_localfile_upload"></button></div></div></div>''')
        self.page.locator('input').evaluate('el=>el.addEventListener("change",()=>{const warning=document.createElement("div");warning.textContent="装修内容不能为空";document.body.append(warning);})')
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'test.png'
            path.write_bytes(b'synthetic-file-selection-only')
            observations = []
            with self.assertRaises(ToolError) as error:
                upload_images(self.page, {'detail_urls': ['test'], 'files': {'test': str(path)}}, 'detail', progress=observations.append, timeout_seconds=1)
        self.assertEqual(error.exception.code, 'FILL_DETAIL_EMPTY')
        self.assertEqual(observations[-1]['page_capacity'], 50)
        self.assertEqual(observations[-1]['page_uploaded_count'], 0)
        self.assertEqual(observations[-1]['page_error'], '装修内容不能为空')

    def test_virtual_table_uses_specs_and_distinct_prices_and_never_saves(self):
        self.page.set_content(virtual_fixture().replace('<thead>', '<thead data-testid="beast-core-table-middle-thead">'))
        rows = [{'specs': {'款式': style, '型号': model}, 'stock': i,
                 'group_price_cents': 100 + i, 'single_price_cents': 500 + i}
                for i, (style, model) in enumerate((s, m) for s in ('A', 'B') for m in ('M1', 'M2', 'M3', 'M4'))]
        result = fill_sku_table(self.page, {'dimensions': {'款式': ['A', 'B'], '型号': ['M1', 'M2', 'M3', 'M4']}, 'product': {'skus': rows}})
        self.assertEqual(result, {'filled_count': 8, 'readback_count': 8, 'expected_count': 8})
        records = self.page.evaluate('records')
        target = {(row['specs']['款式'], row['specs']['型号']): row for row in rows}
        for record in records:
            row = target[(record['style'], record['model'])]
            self.assertEqual(int(record['stock']), row['stock'])
            self.assertEqual(round(float(record['group']) * 100), row['group_price_cents'])
            self.assertEqual(round(float(record['single']) * 100), row['single_price_cents'])
        self.assertFalse(self.page.evaluate('saved || published'))

    def test_two_package_prices_survive_64_moving_virtual_rows(self):
        styles = ['合成单壳', '合成单壳加绳']
        models = [f'合成型号{i}' for i in range(32)]
        rows = [{'specs': {'款式': style, '型号': model}, 'stock': index,
                 'group_price_cents': 1080 if style == styles[0] else 1380,
                 'single_price_cents': 1180 if style == styles[0] else 1480}
                for index, (style, model) in enumerate((s, m) for s in styles for m in models)]
        records = [{'style': row['specs']['款式'], 'model': row['specs']['型号'],
                    'stock': '', 'group': '', 'single': ''} for row in rows]
        html = virtual_fixture().replace('<thead>', '<thead data-testid="beast-core-table-middle-thead">')
        html = re.sub(r'window.records = [^\n]+', lambda _: 'window.records = ' + json.dumps(records) + ';', html)
        self.page.set_content(html)
        self.page.add_style_tag(content='''
          @keyframes row-motion {from{transform:translateY(-1px)}to{transform:translateY(1px)}}
          tbody input {animation:row-motion .25s linear infinite alternate}
        ''')
        updates = []
        result = fill_sku_table(self.page, {'dimensions': {'款式': styles, '型号': models},
                                          'product': {'skus': rows}}, progress=updates.append)
        self.assertEqual(result, {'filled_count': 64, 'readback_count': 64, 'expected_count': 64})
        self.assertEqual(updates[-1]['readback_count'], 64)
        actual = {(r['style'], r['model']): r for r in self.page.evaluate('records')}
        for row in rows:
            record = actual[(row['specs']['款式'], row['specs']['型号'])]
            self.assertEqual(int(record['stock']), row['stock'])
            self.assertEqual(round(float(record['group'])*100), row['group_price_cents'])
            self.assertEqual(round(float(record['single'])*100), row['single_price_cents'])
        self.assertFalse(self.page.evaluate('saved || published'))

    def test_input_rebuilds_virtual_rows_before_blur_without_using_old_indices(self):
        self.page.set_content(virtual_fixture().replace('<thead>', '<thead data-testid="beast-core-table-middle-thead">'))
        self.page.evaluate('''()=>{
          window.rebuilds=0;
          body.addEventListener('input',event=>{
            if(!event.target.dataset.field)return;
            const index=Number(event.target.dataset.row);
            scroll.scrollTop=Math.floor(index/2)*48;
            render();window.rebuilds++;
          });
        }''')
        rows = [{'specs': {'款式': style, '型号': model}, 'stock': index,
                 'group_price_cents': 100+index, 'single_price_cents': 700+index}
                for index, (style, model) in enumerate((s, m) for s in ('A', 'B') for m in ('M1', 'M2', 'M3', 'M4'))]
        result = fill_sku_table(self.page, {'dimensions': {'款式': ['A', 'B'], '型号': ['M1', 'M2', 'M3', 'M4']},
                                          'product': {'skus': rows}})
        self.assertEqual(result['readback_count'], 8)
        self.assertGreater(self.page.evaluate('rebuilds'), 20)
        actual = {(r['style'], r['model']): r for r in self.page.evaluate('records')}
        for row in rows:
            record = actual[(row['specs']['款式'], row['specs']['型号'])]
            self.assertEqual(int(record['stock']), row['stock'])
            self.assertEqual(round(float(record['group'])*100), row['group_price_cents'])
            self.assertEqual(round(float(record['single'])*100), row['single_price_cents'])
        self.assertFalse(self.page.evaluate('saved || published'))

    def test_merged_new_form_rows_and_missing_group_are_not_shifted(self):
        self.page.set_content('''<table><thead data-testid="beast-core-table-middle-thead"><tr>
          <th>颜色</th><th>型号</th><th>*库存</th><th>*拼单价(元)</th><th>*单买价(元)</th>
          </tr></thead><tbody data-testid="beast-core-table-middle-tbody">
          <tr><td rowspan="2">黑色</td><td>B</td><td><input type="text"></td><td><input type="text"></td><td><input type="text"></td></tr>
          <tr><td>A</td><td><input type="text"></td><td><input type="text"></td><td><input type="text"></td></tr>
          </tbody></table>''')
        rows = [{'specs': {'颜色': '黑色', '型号': model}, 'stock': i, 'group_price_cents': 100+i, 'single_price_cents': 200+i}
                for i, model in enumerate(('A', 'B'))]
        result = fill_sku_table(self.page, {'dimensions': {'颜色': ['黑色'], '型号': ['A', 'B']}, 'product': {'skus': rows}})
        self.assertEqual(result['readback_count'], 2)
        self.assertEqual(self.page.locator('tbody > tr').nth(1).locator('input').nth(0).input_value(), '0')
        # A virtual window starting midway through the merged cell must not
        # reinterpret the model as a color or put a price in the wrong input.
        self.page.locator('tbody > tr').nth(0).evaluate('el=>el.remove()')
        before = self.page.locator('tbody input').evaluate_all('els=>els.map(el=>el.value)')
        with self.assertRaises(ToolError) as error:
            fill_sku_table(self.page, {'dimensions': {'颜色': ['黑色'], '型号': ['A', 'B']}, 'product': {'skus': rows}})
        self.assertEqual(error.exception.code, 'FILL_SKU_INCOMPLETE')
        self.assertEqual(self.page.locator('tbody input').evaluate_all('els=>els.map(el=>el.value)'), before)
