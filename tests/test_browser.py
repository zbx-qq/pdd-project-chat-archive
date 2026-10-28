"""Local synthetic HTML only. These tests do not validate the live PDD adapters."""
import unittest

from pdd_tool.browser import check_block, read_product
from pdd_tool.core import ToolError, missing_fields


class BrowserReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise unittest.SkipTest("Playwright未安装；使用项目.venv运行浏览器测试。")
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Exception:
            cls.playwright.stop()
            raise unittest.SkipTest("Playwright Chromium未安装。")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.set_content('''<html><body><h1>本地合成测试标题</h1>
          <img class="main" src="https://images.example/main.png">
          <img class="detail" src="https://images.example/detail.png">
          <input id="cat" value="test-cat">
          <div class="sku"><span class="model">Test Model</span><span class="price">1.20</span>
          <span class="stock">0</span><img src="https://images.example/sku.png"></div>
          <div class="attribute"><span class="name" data-id="test-attr">测试属性</span><span class="value">测试值</span></div>
          </body></html>''')
        self.mapping = {"title": {"selector": "h1"}, "main_images": {"selector": "img.main"},
                        "detail_images": {"selector": "img.detail"},
                        "category_id": {"selector": "#cat", "attribute": "value"},
                        "skus": {"row_selector": ".sku", "specs": {"型号": {"selector": ".model"}},
                                 "price": {"selector": ".price"}, "price_unit": "yuan",
                                 "stock": {"selector": ".stock"}, "image": {"selector": "img", "attribute": "src"}},
                        "attributes": {"row_selector": ".attribute", "name": {"selector": ".name"},
                                       "id": {"selector": ".name", "attribute": "data-id"},
                                       "value": {"selector": ".value"}}}

    def tearDown(self):
        self.page.close()

    def test_real_browser_reads_exact_units_zero_stock_and_attribute_id(self):
        product = read_product(self.page, self.mapping, "999999")
        self.assertEqual(product["skus"][0]["price_cents"], 120)
        self.assertEqual(product["skus"][0]["stock"], 0)
        self.assertEqual(product["attributes"][0]["id"], "test-attr")
        self.assertEqual(missing_fields(product), [])

    def test_missing_stock_is_null_and_not_assumed_zero(self):
        self.mapping["skus"]["stock"]["selector"] = ".not-present"
        product = read_product(self.page, self.mapping, "999999")
        self.assertIsNone(product["skus"][0]["stock"])
        self.assertIn("skus[0].stock", product["missing"])

    def test_ambiguous_selector_and_non_numeric_stock_stop_reader(self):
        self.mapping["title"]["selector"] = "span"
        with self.assertRaises(ToolError) as error:
            read_product(self.page, self.mapping, "999999")
        self.assertEqual(error.exception.code, "SELECTOR_AMBIGUOUS")
        self.mapping["title"]["selector"] = "h1"
        self.mapping["skus"]["stock"]["selector"] = ".model"
        with self.assertRaises(ToolError) as error:
            read_product(self.page, self.mapping, "999999")
        self.assertEqual(error.exception.code, "STOCK_PARSE")

    def test_security_challenge_stops_without_interacting(self):
        self.page.set_content("<body>请完成验证</body>")
        with self.assertRaises(ToolError) as error:
            check_block(self.page)
        self.assertEqual(error.exception.code, "SECURITY_CHALLENGE")


if __name__ == "__main__":
    unittest.main()
