"""Single/multi attribute selection in network-blocked synthetic forms."""
import unittest
from unittest.mock import MagicMock, patch

from pdd_tool.core import ToolError
from pdd_tool.merchant_attributes import click_attribute_element, fill_attribute, value_key
from pdd_tool.merchant_attribute_step import run_attribute_step
from pdd_tool.merchant_review import fill_product_attributes, review_plan
from pdd_tool.merchant_fill import fill_sku_table
from tests.test_merchant_adapter import virtual_fixture


class AttributeValueTests(unittest.TestCase):
    def test_field_failures_retry_twice_without_repeating_other_fields(self):
        from collections import Counter
        page=MagicMock();calls=Counter()
        prepared={'product':{'title':'合成商品','skus':[], 'attributes':[
            {'name':'款式','values':['全包式']}, {'name':'风格','values':['简约']}]}}
        def select(page,item,name,values):
            calls[name]+=1
            if name=='风格':raise ToolError('ATTRIBUTE_CLICK_UNAVAILABLE','候选“简约”暂不可用')
            return {'status':'selected','selected':values,'expected':values,'missing':[],'extra':[]}
        with patch('pdd_tool.merchant_review.fill_attribute',side_effect=select):
            result=fill_product_attributes(page,prepared,lambda p,n:object())
        self.assertEqual(calls,{'款式':1,'风格':3})
        self.assertEqual(result['filled'],{'款式':'全包式'})
        self.assertEqual(result['attribute_results']['风格']['attempt_count'],3)
        self.assertEqual(len(result['attribute_results']['风格']['attempt_errors']),3)
        self.assertTrue(any('风格' in p and '简约' in p and '3次' in p for p in result['pending']))

    def test_dependent_control_is_resolved_again_on_field_retry(self):
        page=MagicMock();lookups=[]
        prepared={'product':{'title':'合成商品','skus':[], 'attributes':[{'name':'适用型号','values':['合成型号']} ]}}
        def find(page,name):
            lookups.append(name)
            if len(lookups)==1:raise ToolError('ATTRIBUTE_CONTROL_MISSING','型号控件尚未出现')
            return object()
        with patch('pdd_tool.merchant_review.fill_attribute',return_value={
            'status':'selected','selected':['合成型号'],'expected':['合成型号'],'missing':[],'extra':[]}):
            result=fill_product_attributes(page,prepared,find)
        self.assertEqual(len(lookups),2)
        self.assertEqual(result['attribute_results']['适用型号']['attempt_count'],2)
        self.assertEqual(result['filled']['适用型号'],'合成型号')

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
        self.assertEqual(value_key('苹果11PRO', '适用型号'), value_key('iPhone 11 Pro', '适用型号'))
        self.assertEqual(value_key('苹果XSMAX', '适用型号'), value_key('iPhone XS Max', '适用型号'))
        self.assertNotEqual(value_key('苹果11PRO', '适用型号'), value_key('iPhone 11 Pro Max', '适用型号'))
        self.assertNotEqual(value_key('苹果7PLUS/苹果8PLUS', '适用型号'), value_key('iPhone 7 Plus', '适用型号'))

    def test_explicit_source_models_are_not_replaced_by_sku_labels(self):
        models = ['iPhone 11', 'iPhone 11 Pro', 'iPhone XS Max']
        prepared = {'product': {'title': '合成手机壳', 'attributes': [
            {'name': '适用品牌', 'values': ['Apple/苹果']},
            {'name': '适用型号', 'values': models}], 'skus': []},
            'dimensions': {'型号': ['苹果11', '苹果11PRO', '苹果XSMAX', '苹果7PLUS/苹果8PLUS']}}
        plan = review_plan(prepared)
        self.assertEqual(plan['attributes']['适用型号'], models)
        self.assertEqual(plan['attribute_origins']['适用型号'], 'source_product_attribute')
        self.assertEqual(prepared['dimensions']['型号'][0], '苹果11')

    def test_sku_models_are_used_only_when_source_models_are_missing(self):
        models = ['苹果11', '苹果11PRO']
        plan = review_plan({'product': {'title': '合成手机壳', 'skus': []}, 'dimensions': {'型号': models}})
        self.assertEqual(plan['attributes']['适用型号'], models)
        self.assertEqual(plan['attribute_origins']['适用型号'], 'source_sku_models')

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

    def test_animated_attribute_uses_element_clicks_one_second_apart(self):
        from playwright.sync_api import Locator
        self.page.set_content('''<style>@keyframes move{from{transform:translateX(0)}to{transform:translateX(10px)}}
          [data-testid="beast-core-select-header"],[role="option"]{animation:move .2s infinite alternate linear}</style>
          <div id="item"><div data-testid="beast-core-select-header"
          onclick="window.clicks.push(performance.now());document.querySelector('#menu').hidden=false">
          <input readonly data-testid="beast-core-select-htmlInput"></div></div>
          <div id="menu" role="listbox" hidden><div role="option"
          onclick="window.clicks.push(performance.now());document.querySelector('input').value='硅胶';this.parentElement.hidden=true">硅胶</div></div>
          <button onclick="window.saved=true">保存草稿</button><button onclick="window.published=true">提交并上架</button>
          <script>window.clicks=[]</script>''')
        with patch.object(Locator,'click',side_effect=AssertionError('Attribute clicks must not wait for stable frames')):
            result=fill_attribute(self.page,self.page.locator('#item'),'保护套质地',['硅胶'])
        clicks=self.page.evaluate('clicks')
        self.assertEqual(result['status'],'selected')
        self.assertEqual(len(clicks),2)
        self.assertGreaterEqual(clicks[1]-clicks[0],950)
        self.assertGreaterEqual(self.page.evaluate('performance.now()')-clicks[-1],950)
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

    def test_attribute_click_rejects_disabled_hidden_and_duplicate_targets(self):
        self.page.set_content('''<div data-disabled="true"><span id="disabled" onclick="window.clicked=true">硅胶</span></div>
          <span id="hidden" style="display:none" onclick="window.clicked=true">硅胶</span>
          <span class="duplicate">硅胶</span><span class="duplicate">硅胶</span>
          <div id="disabled-control"><div data-testid="beast-core-select-header" onclick="window.clicked=true">
          <input disabled data-testid="beast-core-select-htmlInput"></div></div>
          <div id="duplicate-control"><div data-testid="beast-core-select-header" onclick="window.clicked=true">入口1</div>
          <div data-testid="beast-core-select-header" onclick="window.clicked=true">入口2</div>
          <input readonly data-testid="beast-core-select-htmlInput"></div>''')
        for selector in ['#disabled','#hidden','.duplicate']:
            with self.subTest(selector=selector),self.assertRaises(ToolError):
                click_attribute_element(self.page,self.page.locator(selector),'保护套质地',option_value='硅胶')
        for selector in ['#disabled-control','#duplicate-control']:
            with self.subTest(selector=selector),self.assertRaises(ToolError):
                fill_attribute(self.page,self.page.locator(selector),'保护套质地',['硅胶'])
        self.assertFalse(self.page.evaluate('!!window.clicked'))

    def test_partial_model_retry_preserves_selected_models_and_only_fills_missing(self):
        self.page.set_content('''<div id="models"><div data-testid="beast-core-select-header"
          onclick="document.querySelector('#models-menu').hidden=false"><span class="ST_selectValueMultiple_test" id="tags"></span>
          <input readonly data-testid="beast-core-select-htmlInput"
          onkeydown="if(event.key==='Escape')document.querySelector('#models-menu').hidden=true"></div></div>
          <div id="models-menu" role="listbox" hidden></div>
          <div id="style"><div data-testid="beast-core-select-header" onclick="document.querySelector('#style-menu').hidden=false">
          <input readonly data-testid="beast-core-select-htmlInput"></div></div>
          <div id="style-menu" role="listbox" hidden><div role="option" onclick="window.styleClicks++;document.querySelector('#style input').value='全包式';this.parentElement.hidden=true">全包式</div></div>
          <button onclick="window.saved=true">保存草稿</button><button onclick="window.published=true">提交并上架</button>
          <script>
          window.modelClicks={};window.styleClicks=0;const chosen=new Set(['A']);
          function tags(){document.querySelector('#tags').innerHTML=[...chosen].map(v=>`<span data-testid="beast-core-tagGroup-tag">${v}</span>`).join('')}
          for(const value of ['A','B','C']){const option=document.createElement('div');option.role='option';option.textContent=value;
          option.onclick=()=>{modelClicks[value]=(modelClicks[value]||0)+1;if(value==='C'&&modelClicks[value]===1)return;
          if(chosen.has(value))chosen.delete(value);else chosen.add(value);tags()};document.querySelector('#models-menu').append(option)}tags();
          </script>''')
        prepared={'product':{'title':'合成商品','skus':[], 'attributes':[
            {'name':'适用型号','values':['A','B','C']},{'name':'款式','values':['全包式']}]}}
        result=fill_product_attributes(self.page,prepared,lambda p,n:p.locator('#models' if n=='适用型号' else '#style'))
        self.assertEqual(result['attribute_results']['适用型号']['attempt_count'],2)
        self.assertEqual(result['filled']['适用型号'],['A','B','C'])
        self.assertEqual(self.page.evaluate('modelClicks'),{'B':1,'C':2})
        self.assertEqual(self.page.evaluate('styleClicks'),1)
        self.assertFalse(self.page.evaluate('!!(window.saved||window.published)'))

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
