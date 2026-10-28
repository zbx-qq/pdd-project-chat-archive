"""Single/multi attribute selection in network-blocked synthetic forms."""
import unittest
from unittest.mock import MagicMock, patch

from pdd_tool.merchant_attributes import fill_attribute, value_key
from pdd_tool.merchant_attribute_step import run_attribute_step
from pdd_tool.merchant_review import review_plan
from pdd_tool.merchant_fill import fill_sku_table
from tests.test_merchant_adapter import virtual_fixture


class AttributeValueTests(unittest.TestCase):
    def test_attributes_only_cli_does_not_run_the_new_product_flow(self):
        import merchant_step1
        prepared = {'goods_id': '999999', 'product': {'skus': [{}]}, 'main_urls': ['main'], 'detail_urls': ['detail']}
        report = {'status': 'attributes_partial_without_saving', 'pending': ['合成待补']}
        with patch.object(merchant_step1, 'prepare_product', return_value=prepared), \
             patch.object(merchant_step1, 'connected_browser'), \
             patch.object(merchant_step1, 'refresh_attributes') as refresh, \
             patch.object(merchant_step1, 'run_attribute_step', return_value=report) as fill, \
             patch.object(merchant_step1, 'run_step') as new_product, \
             patch.object(merchant_step1, 'write_json') as write:
            code = merchant_step1.main(['--attributes-only', '--goods-id', '999999'])
        self.assertEqual(code, 0)
        refresh.assert_called_once()
        fill.assert_called_once()
        new_product.assert_not_called()
        self.assertEqual(write.call_args.args[1]['mode'], 'attributes_only')
        self.assertEqual(write.call_args.args[1]['fill'], report)
        self.assertFalse(write.call_args.args[1]['draft_saved'])

    def test_model_matching_keeps_pro_and_pro_max_distinct(self):
        self.assertEqual(value_key('苹果iPhone16 Pro Max', '适用型号'), value_key('iPhone 16 Pro Max', '适用型号'))
        self.assertNotEqual(value_key('iPhone 16 Pro', '适用型号'), value_key('iPhone 16 Pro Max', '适用型号'))

    def test_original_attributes_override_title_suggestions_and_brand_stays_separate(self):
        prepared = {'product': {'title': '合成硅胶全包手机壳', 'attributes': [
            {'name': '品牌', 'value': '合成壳品牌'}, {'name': '材质', 'value': '合成原材质'},
            {'name': '包装方式', 'values': ['合成包装']}], 'skus': []}, 'dimensions': {'型号': ['iPhone 16']}}
        plan = review_plan(prepared)
        self.assertEqual(plan['product_brand'], '合成壳品牌')
        self.assertEqual(plan['attributes']['适用品牌'], 'Apple/苹果')
        self.assertEqual(plan['attributes']['保护套质地'], '合成原材质')
        self.assertEqual(plan['attribute_origins']['保护套质地'], 'source_product_attribute')

    def test_attributes_only_step_uses_read_only_sku_checks_and_never_navigates(self):
        page = MagicMock()
        page.url = 'https://mms.pinduoduo.com/goods/goods_add/index'
        no_product = MagicMock(); no_product.count.return_value = 0
        title = MagicMock(); title.count.return_value = 1; title.input_value.return_value = '合成标题'
        page.locator.side_effect = lambda selector: no_product if selector == '.goods-id-wrap' else title
        page.get_by_text.return_value.count.return_value = 1
        page.get_by_text.return_value.nth.return_value.is_visible.return_value = True
        page.evaluate.return_value = 'visible'
        browser = MagicMock(); browser.contexts = [MagicMock(pages=[page])]
        prepared = {'goods_id': '999999', 'expected_store': '测试店铺', 'product': {'title': '合成标题'}}
        result = {'filled': {'款式': '全包式'}, 'attribute_results': {'款式': {'status': 'selected'}},
                  'pending': [], 'plan': {'attributes': {'款式': '全包式'}}}
        with patch('pdd_tool.merchant_attribute_step.verify_filled_images', return_value={'main': 4, 'detail': 7}), \
             patch('pdd_tool.merchant_attribute_step.verify_spec_images', return_value={'preview_verified': True}), \
             patch('pdd_tool.merchant_attribute_step.fill_sku_table', return_value={'readback_count': 155}) as verify, \
             patch('pdd_tool.merchant_attribute_step.fill_product_attributes', return_value=result):
            report = run_attribute_step(browser, prepared)
        self.assertEqual(verify.call_count, 2)
        self.assertTrue(all(call.kwargs == {'verify_only': True} for call in verify.call_args_list))
        page.goto.assert_not_called()
        page.get_by_role.assert_not_called()
        self.assertFalse(report['draft_saved'])
        self.assertFalse(report['publish_clicked'])


class AttributeUITests(unittest.TestCase):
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

    def test_multi_select_31_models_reads_tags_and_does_not_toggle_existing_choice(self):
        models = ['iPhone 16 Pro', 'iPhone 16 Pro Max'] + [f'合成型号{i}' for i in range(29)]
        self.page.set_content('''<div id="item"><div data-testid="beast-core-select-header"
          onclick="document.querySelector('#menu').style.display='block'">
          <span class="ST_selectValueMultiple_test" id="tags"></span>
          <input data-testid="beast-core-select-htmlInput"
            onkeydown="if(event.key==='Escape')document.querySelector('#menu').style.display='none'"></div></div>
          <div id="menu" role="listbox" style="display:none"></div>
          <button type="button" onclick="window.saved=true">保存草稿</button>
          <button type="button" onclick="window.published=true">提交并上架</button>''')
        self.page.evaluate('''models=>{
          const selected=new Set([models[0]]);window.optionClicks=0;
          function tags(){document.querySelector('#tags').innerHTML=Array.from(selected).map(v=>`<span data-testid="beast-core-tagGroup-tag">${v}</span>`).join('')}
          for(const value of models){
            const option=document.createElement('div');option.setAttribute('role','option');
            option.textContent=value.replaceAll(' ','').toLowerCase();
            option.onclick=()=>{window.optionClicks++;if(selected.has(value))selected.delete(value);else selected.add(value);tags()};
            document.querySelector('#menu').append(option);
          }tags();
        }''', models)
        result = fill_attribute(self.page, self.page.locator('#item'), '适用型号', models)
        self.assertEqual(result['status'], 'selected')
        self.assertEqual(len(result['selected']), 31)
        self.assertEqual(self.page.evaluate('optionClicks'), 30)
        self.assertFalse(self.page.evaluate('!!(window.saved || window.published)'))

    def test_material_text_fallback_is_scoped_to_dropdown(self):
        self.page.set_content('''<div id="item"><div data-testid="beast-core-select-header"
          onclick="document.querySelector('#menu').style.display='block'">
          <input readonly data-testid="beast-core-select-htmlInput"></div></div>
          <div onclick="window.wrong=true">硅胶</div>
          <div id="menu" class="ST_dropdown_test" style="display:none"><div
            onclick="document.querySelector('#item input').value='硅胶';this.parentElement.style.display='none'">硅胶</div></div>''')
        result = fill_attribute(self.page, self.page.locator('#item'), '保护套质地', ['硅胶'])
        self.assertEqual(result['status'], 'selected')
        self.assertFalse(self.page.evaluate('!!window.wrong'))

    def test_search_query_does_not_skip_the_actual_option_click(self):
        self.page.set_content('''<div id="item"><div data-testid="beast-core-select-header"
          onclick="document.querySelector('#menu').style.display='block'"><input data-testid="beast-core-select-htmlInput"
          oninput="document.querySelector('#menu').innerHTML='<div role=option onclick=select()>合成值</div>'"></div></div>
          <div id="menu" role="listbox" style="display:none"></div>
          <script>function select(){window.clicked=true;document.querySelector('#menu').style.display='none'}</script>''')
        result = fill_attribute(self.page, self.page.locator('#item'), '风格', ['合成值'])
        self.assertEqual(result['status'], 'selected')
        self.assertTrue(self.page.evaluate('!!window.clicked'))

    def test_unmatched_query_is_cleared_and_is_not_reported_as_selected(self):
        self.page.set_content('''<div id="item"><div data-testid="beast-core-select-header">
          <input data-testid="beast-core-select-htmlInput"></div></div>
          <div role="listbox"></div>''')
        result = fill_attribute(self.page, self.page.locator('#item'), '保护套质地', ['硅胶'])
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['selected'], [])
        self.assertEqual(result['missing'], ['硅胶'])
        self.assertEqual(self.page.locator('input').input_value(), '')

    def test_single_selection_survives_search_focus_reset_and_blur_commit(self):
        for name, value in [('适用品牌', 'Apple/苹果'), ('保护套质地', '硅胶'), ('款式', '全包式')]:
            with self.subTest(name=name):
                self.page.set_content('''<div id="item"><div data-testid="beast-core-select-header"
                  onclick="document.querySelector('#menu').style.display='block'">
                  <input data-testid="beast-core-select-htmlInput"
                    onfocus="this.value=''" onblur="this.value=window.chosen||''"></div></div>
                  <div id="menu" role="listbox" style="display:none"><div role="option"></div></div>
                  <button onclick="window.saved=true">保存草稿</button>
                  <button onclick="window.published=true">提交并上架</button>''')
                self.page.evaluate('''value=>{window.chosen='';const option=document.querySelector('[role=option]');
                  option.textContent=value;option.onclick=()=>{window.chosen=value;
                    document.querySelector('input').value=value;option.parentElement.style.display='none'};}''', value)
                result = fill_attribute(self.page, self.page.locator('#item'), name, [value])
                self.assertEqual(result['status'], 'selected')
                self.assertEqual(self.page.locator('input').input_value(), value)
                self.assertFalse(self.page.evaluate('!!(window.saved || window.published)'))

    def test_existing_single_value_is_not_cleared_by_cleanup(self):
        self.page.set_content('''<div id="item"><input data-testid="beast-core-select-htmlInput"
          value="硅胶" onfocus="this.value=''" onblur="this.value='硅胶'"></div>''')
        result = fill_attribute(self.page, self.page.locator('#item'), '保护套质地', ['硅胶'])
        self.assertEqual(result['status'], 'selected')
        self.assertEqual(self.page.locator('input').input_value(), '硅胶')

    def test_verify_only_checks_skus_without_input_events(self):
        self.page.set_content(virtual_fixture().replace('<thead>', '<thead data-testid="beast-core-table-middle-thead">'))
        self.page.evaluate("()=>{window.edits=0;document.addEventListener('input',()=>window.edits++)}")
        records = self.page.evaluate('records')
        rows = [{'specs': {'款式': r['style'], '型号': r['model']}, 'stock': r['stock'],
                 'group_price_cents': 899, 'single_price_cents': 999} for r in records]
        result = fill_sku_table(self.page, {'dimensions': {'款式': ['A', 'B'], '型号': ['M1', 'M2', 'M3', 'M4']},
                                          'product': {'skus': rows}}, verify_only=True)
        self.assertEqual(result['readback_count'], 8)
        self.assertEqual(result['filled_count'], 0)
        self.assertEqual(self.page.evaluate('edits'), 0)
        self.assertFalse(self.page.evaluate('saved || published'))
