"""Draft suggestions on local synthetic forms; no platform requests."""
import copy
import unittest
from unittest.mock import patch

from pdd_tool.core import ToolError
from pdd_tool.merchant_fill import form_item, select_spec_type
from pdd_tool.merchant_review import fill_review_settings, review_plan


def synthetic_plan():
    return {'product': {'title': '合成测试全包硅胶手机壳',
                        'skus': [{'single_price_cents': 999}, {'single_price_cents': 1299}]},
            'dimensions': {'型号': ['iPhone 16', 'iPhone 17']}}


class ReviewPlanTests(unittest.TestCase):
    def test_draft_suggestions_are_provisional_and_never_invent_product_brand(self):
        plan = review_plan(synthetic_plan())
        self.assertEqual(plan['attributes'], {'适用品牌': 'Apple/苹果', '适用型号': ['iPhone 16', 'iPhone 17'], '保护套质地': '硅胶', '款式': '全包式'})
        self.assertIsNone(plan['product_brand'])
        self.assertEqual(plan['reference_price_cents'], 1399)
        self.assertTrue(plan['requires_owner_review'])

    def test_unrelated_models_and_missing_prices_are_not_guessed(self):
        source = synthetic_plan()
        source['dimensions']['型号'].append('合成其他型号')
        source['product']['skus'][0]['single_price_cents'] = None
        plan = review_plan(source)
        self.assertNotIn('适用品牌', plan['attributes'])
        self.assertIsNone(plan['reference_price_cents'])


class ReviewFormTests(unittest.TestCase):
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
        fields = ''.join(f'''<div class="Form_item_test"><label class="Form_itemLabelContent_test">重要{name}</label>
          <input readonly data-testid="beast-core-select-htmlInput" onclick="openOptions(this)"></div>'''
                         for name in ('适用品牌', '保护套质地', '款式'))
        self.page.set_content('''<div id="goods_create">
          <div class="Form_item_test"><label class="Form_itemLabelContent_test">品牌</label><input id="ownbrand" value="合成自有品牌"></div>'''
          + fields + '''<div class="Form_item_test"><label class="Form_itemLabelContent_test">商品参考价</label><input type="text"></div>
          <div class="Form_item_test"><label class="Form_itemLabelContent_test">承诺发货时间</label>
            <label data-testid="beast-core-radio"><input type="radio" name="dispatch" value="24" checked>24小时发货及揽收</label>
            <label data-testid="beast-core-radio"><input type="radio" name="dispatch" value="48">48小时发货及揽收</label></div>
          <div id="service.is_default_template_id" style="display:none">
            <label><input type="radio" name="shipping" value="test" checked>合成当前模板</label>
            <label><input type="radio" name="shipping" value="other">其他模板</label></div></div>
          <div id="menu" style="display:none"></div>
          <button type="button" onclick="window.saved=true">保存草稿</button>
          <button type="button" onclick="window.published=true">提交并上架</button>
          <script>
          function openOptions(input){
            const menu=document.querySelector('#menu');menu.innerHTML='';menu.style.display='block';
            for(const value of ['Apple/苹果','硅胶','全包式']){
              const option=document.createElement('div');option.setAttribute('role','option');option.textContent=value;
              option.onclick=()=>{input.value=value;menu.style.display='none'};menu.append(option);
            }
          }
          </script>''')

    def tearDown(self):
        self.page.close()

    def test_actual_options_reference_and_dispatch_are_read_back_without_saving(self):
        result = fill_review_settings(self.page, synthetic_plan(), form_item, select_spec_type)
        self.assertEqual(result['filled']['适用品牌'], 'Apple/苹果')
        self.assertEqual(result['filled']['保护套质地'], '硅胶')
        self.assertEqual(result['filled']['款式'], '全包式')
        self.assertEqual(result['filled']['商品参考价'], '13.99')
        self.assertEqual(result['filled']['承诺发货时间'], '48小时发货及揽收')
        self.assertEqual(result['filled']['运费模板（沿用）'], '合成当前模板')
        self.assertEqual(self.page.locator('#ownbrand').input_value(), '合成自有品牌')
        self.assertTrue(self.page.locator('input[name=shipping][value=test]').is_checked())
        self.assertTrue(result['requires_owner_review'])
        self.assertFalse(self.page.evaluate('!!(window.saved || window.published)'))

    def test_failed_selection_is_reported_pending_instead_of_success(self):
        source = synthetic_plan()
        original = copy.deepcopy(source)
        with patch('pdd_tool.merchant_review.fill_attribute', side_effect=ToolError('SYNTHETIC_OPTION_MISSING', '合成缺少选项')):
            result = fill_review_settings(self.page, source, form_item)
        self.assertNotIn('适用品牌', result['filled'])
        self.assertNotIn('保护套质地', result['filled'])
        self.assertTrue(any('尚未确认选择成功' in reason for reason in result['pending']))
        self.assertEqual(source, original)
        self.assertFalse(self.page.evaluate('!!(window.saved || window.published)'))

    def test_recommendation_text_is_not_mistaken_for_a_dropdown_option(self):
        self.page.evaluate('''()=>{
          const original=window.openOptions;
          window.openOptions=input=>{
            original(input);
            for(const option of document.querySelectorAll('[role=option]')){
              if(option.textContent==='硅胶')option.remove();
            }
          };
          const recommendation=document.createElement('div');recommendation.textContent='硅胶';
          recommendation.onclick=()=>window.wrongRecommendationClicked=true;
          document.body.append(recommendation);
        }''')
        result = fill_review_settings(self.page, synthetic_plan(), form_item, select_spec_type)
        self.assertNotIn('保护套质地', result['filled'])
        self.assertTrue(any('保护套质地' in reason for reason in result['pending']))
        self.assertFalse(self.page.evaluate('!!window.wrongRecommendationClicked'))
        self.assertFalse(self.page.evaluate('!!(window.saved || window.published)'))
