"""Synthetic virtual-table browser test; every network request is blocked."""
import unittest

from pdd_tool.core import ToolError
from pdd_tool.merchant_adapter import CURRENT_HTML, fill_skus_local, scan_skus, window_snapshot
from pdd_tool.merchant_dom import DOM
from tests.test_merchant_dom import HEADERS


def virtual_fixture():
    header = ''.join(f'<th>{h}</th>' for h in HEADERS)
    return '''<body><input placeholder="商品标题组成：测试" value="本地合成测试">
      <input placeholder="规格类型1" value="款式">
      <input placeholder="请输入规格名称" value="A"><input placeholder="请输入规格名称" value="B">
      <input placeholder="规格类型2" value="型号">
      <input placeholder="请输入规格名称" value="M1"><input placeholder="请输入规格名称" value="M2">
      <input placeholder="请输入规格名称" value="M3"><input placeholder="请输入规格名称" value="M4">
      <table><thead><tr>''' + header + '''</tr></thead></table>
      <div data-testid="beast-core-table-middle-body"><div id="scroll" style="height:144px;overflow-y:scroll">
        <div id="padding"><table><tbody data-testid="beast-core-table-middle-tbody"></tbody></table></div>
      </div></div>
      <button onclick="window.saved=true">保存草稿</button><button onclick="window.published=true">提交并上架</button>
      <style>table{border-collapse:collapse}td{height:48px;padding:0}input{width:65px;height:20px}</style>
      <script>
      window.records = ['B','A'].flatMap(style=>['M4','M3','M2','M1'].map(model=>({style,model,stock:5,group:'8.99',single:'9.99'})));
      const scroll=document.getElementById('scroll'), padding=document.getElementById('padding'), body=document.querySelector('tbody');
      window.saved=false; window.published=false;
      function render(){
        const start=Math.floor(scroll.scrollTop/48), end=Math.min(start+3,records.length);
        padding.style.paddingTop=start*48+'px';padding.style.paddingBottom=(records.length-end)*48+'px';
        body.innerHTML=records.slice(start,end).map((r,j)=>`<tr>
          <td>${r.style}</td><td>${r.model}</td><td>5</td><td><input type="text" value=""></td>
          <td><input type="text" value="${r.stock}" data-row="${start+j}" data-field="stock"></td>
          <td><input type="text" value="${r.group}" data-row="${start+j}" data-field="group"></td>
          <td><input type="text" value="${r.single}" data-row="${start+j}" data-field="single"></td>
          <td></td><td><input type="text" value=""></td><td>已启用</td></tr>`).join('');
      }
      body.addEventListener('input',e=>{if(e.target.dataset.field) records[e.target.dataset.row][e.target.dataset.field]=e.target.value});
      scroll.addEventListener('scroll',render);render();
      </script></body>'''


class MerchantAdapterTests(unittest.TestCase):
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
        self.page = self.browser.new_page(viewport={"width": 1600, "height": 1000})
        self.page.route("**/*", lambda route: route.abort())
        self.page.set_content(virtual_fixture())

    def tearDown(self):
        self.page.close()

    def test_scroll_reads_all_rows_and_restores_position(self):
        self.assertEqual(window_snapshot(self.page)["sku_coverage"]["read_count"], 3)
        result = scan_skus(self.page)
        self.assertTrue(result["sku_coverage"]["complete"])
        self.assertEqual(result["sku_coverage"]["read_count"], 8)
        self.assertGreater(result["scanned_windows"], 1)
        self.assertEqual(self.page.locator('#scroll').evaluate('el=>el.scrollTop'), 0)
        self.assertFalse(self.page.evaluate('saved || published'))

    def test_fill_matches_specs_despite_shuffled_rows_and_reads_live_values(self):
        plan = [{"specs": {"款式": s, "型号": m}, "stock": i,
                 "group_price_cents": 100 + i, "single_price_cents": 200 + i}
                for i, (s, m) in enumerate((s, m) for s in ('A','B') for m in ('M1','M2','M3','M4'))]
        result = fill_skus_local(self.page, plan)
        self.assertEqual(result['sku_count'], 8)
        self.assertFalse(result['remote_draft_saved'])
        self.assertFalse(self.page.evaluate('saved || published'))
        actual = scan_skus(self.page)
        indexed = {tuple(sorted(r['specs'].items())): r for r in actual['skus']}
        for row in plan:
            found = indexed[tuple(sorted(row['specs'].items()))]
            self.assertEqual(found['stock'], row['stock'])
            self.assertEqual(found['single_price_cents'], row['single_price_cents'])

    def test_existing_product_is_read_only(self):
        self.page.locator('body').evaluate("el => el.insertAdjacentHTML('afterbegin','<div class=goods-id-wrap>商品ID: 123456</div>')")
        with self.assertRaises(ToolError) as error:
            fill_skus_local(self.page, [])
        self.assertEqual(error.exception.code, 'EXISTING_PRODUCT_READ_ONLY')
        self.assertFalse(self.page.evaluate('saved || published'))

    def test_incomplete_virtual_renderer_is_reported_without_fabricating_rows(self):
        # Deliberately broken local renderer: viewport shows a fourth partial
        # row but only three are rendered. A reader must retain the gap.
        self.page.locator('#scroll').evaluate("el => el.style.height='150px'")
        result = scan_skus(self.page)
        self.assertFalse(result['sku_coverage']['complete'])
        self.assertEqual(result['sku_coverage']['missing_count'], 1)

    def test_invalid_plan_fails_before_edits(self):
        initial = self.page.evaluate('JSON.stringify(records)')
        with self.assertRaises(ToolError):
            fill_skus_local(self.page, [{"specs": {"款式":"A","型号":"M1"},"stock":0,"group_price_cents":100}])
        self.assertEqual(initial, self.page.evaluate('JSON.stringify(records)'))

    def test_snapshot_serializes_current_text_and_selected_options_without_mutating_form(self):
        self.page.set_content('''<textarea>old description</textarea>
          <select><option value="old" selected>Old</option><option value="new">New</option></select>
          <select multiple><option value="a" selected>A</option><option value="b">B</option>
            <option value="c" selected>C</option></select>
          <input type="checkbox" checked><input type="text" value="old">''')
        self.page.locator('textarea').fill('new <description> & text')
        self.page.locator('select').nth(0).select_option('new')
        self.page.locator('select').nth(1).select_option(['b'])
        self.page.locator('input[type=checkbox]').uncheck()
        self.page.locator('input[type=text]').fill('new input')
        before = self.page.content()
        captured = self.page.locator('body').evaluate(CURRENT_HTML)
        nodes = list(DOM(captured).root.walk())
        self.assertEqual(next(n.text() for n in nodes if n.tag == 'textarea'), 'new <description> & text')
        self.assertEqual([n.attrs['value'] for n in nodes if n.tag == 'option' and 'selected' in n.attrs], ['new', 'b'])
        self.assertNotIn('checked', next(n.attrs for n in nodes if n.attrs.get('type') == 'checkbox'))
        self.assertEqual(next(n.attrs['value'] for n in nodes if n.attrs.get('type') == 'text'), 'new input')
        self.assertEqual(self.page.content(), before)


if __name__ == '__main__':
    unittest.main()
