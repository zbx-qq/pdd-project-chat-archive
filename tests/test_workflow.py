"""All product content here is synthetic test data, never seeded into production SQLite."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from unittest.mock import MagicMock

from pdd_tool.assets import download_assets, image_extension
from pdd_tool.cli import main
from pdd_tool.core import (Store, ToolError, cents, digest, dumps, edit_product,
                           id_from_navigation, missing_fields, parse_link, title_from_template)
from pdd_tool.drafts import compare, save_draft, validate_product


def synthetic_product():
    return {"goods_id": "999999", "title": "测试专用手机壳（非真实商品）", "main_images": ["https://images.example/main.png"],
            "detail_images": ["https://images.example/detail.png"],
            "sku_images": ["https://images.example/a.png"], "category_id": "test-cat",
            "attributes": [{"id": "test-attr", "name": "材质", "value": "测试材质"}],
            "skus": [{"source_sku_id": "test1", "specs": {"型号": "Model A", "颜色": "黑色"},
                      "price_cents": 1234, "stock": 0, "image_url": "https://images.example/a.png"},
                     {"source_sku_id": "test2", "specs": {"型号": "Model A", "颜色": "白色"},
                      "price_cents": 1256, "stock": 2, "image_url": "https://images.example/a.png"}]}


class LinkTests(unittest.TestCase):
    def test_direct_share_and_login_return_url(self):
        self.assertEqual(parse_link("https://mobile.yangkeduo.com/goods.html?goods_id=123")["goods_id"], "123")
        self.assertIsNone(parse_link("https://mobile.yangkeduo.com/goods2.html?ps=abc")["goods_id"])
        self.assertEqual(id_from_navigation("https://mobile.yangkeduo.com/login.html?from=https%3A%2F%2Fmobile.yangkeduo.com%2Fgoods1.html%3Fgoods_id%3D456"), "456")

    def test_reject_wrong_hosts_ambiguous_ids_and_nested_external_urls(self):
        for url in ("https://evil.example/goods.html?goods_id=1", "http://mobile.yangkeduo.com/goods.html?goods_id=1",
                    "https://mobile.yangkeduo.com/goods.html?goods_id=1&goods_id=2",
                    "https://mobile.yangkeduo.com/goods.html?goods_id=-1"):
            with self.subTest(url=url), self.assertRaises(ToolError):
                parse_link(url)
        with self.assertRaises(ToolError):
            id_from_navigation("https://mobile.yangkeduo.com/login.html?from=https%3A%2F%2Fevil.example%2F%3Fgoods_id%3D1")


class EditTests(unittest.TestCase):
    def test_title_unicode_limit_and_template_safety(self):
        self.assertEqual(len(title_from_template("{original}", {"original": "字" * 80}, 30)["title"]), 30)
        self.assertEqual(len(title_from_template("{original}", {"original": "字" * 80}, 60)["title"]), 60)
        for template in ("{original.__class__}", "{missing}", "{original!r}"):
            with self.assertRaises(ToolError):
                title_from_template(template, {"original": "测试"}, 30)

    def test_preserve_source_skus_append_cross_product_dedupe_and_edit_all(self):
        original = synthetic_product()
        before = copy.deepcopy(original)
        edited = edit_product(original, template="{original}", limit=60, values={},
                              models=["Model A", "Model B", "model b"], model_dimension="型号",
                              price="19.90", stock=9, rename={"黑色": "曜石黑"})
        self.assertEqual(original, before)
        self.assertEqual(len(edited["skus"]), 4)
        self.assertEqual([row["source_sku_id"] for row in edited["skus"][:2]], ["test1", "test2"])
        self.assertTrue(all(row["price_cents"] == 1990 and row["stock"] == 9 for row in edited["skus"]))
        self.assertTrue(all(row["image_url"] is None for row in edited["skus"][2:]))
        self.assertIn("skus[2].image_url", edited["missing"])

    def test_added_model_unknown_values_do_not_inherit_stock_price_image(self):
        edited = edit_product(synthetic_product(), template="{original}", limit=30, values={},
                              models=["Model B"], model_dimension="型号")
        self.assertIsNone(edited["skus"][2]["price_cents"])
        self.assertIsNone(edited["skus"][2]["stock"])

    def test_collision_fails_instead_of_silently_dropping_source_sku(self):
        with self.assertRaises(ToolError) as error:
            edit_product(synthetic_product(), template="{original}", limit=30, values={}, models=[],
                         model_dimension="型号", rename={"白色": "黑色"})
        self.assertEqual(error.exception.code, "SKU_COLLISION")

    def test_precision_and_stock_missing(self):
        self.assertEqual(cents("0.01"), 1)
        for value in ("1.001", "NaN", "Infinity", "0", "-2"):
            with self.assertRaises(ToolError):
                cents(value)
        product = synthetic_product()
        self.assertEqual(missing_fields(product), [])
        product["skus"][0]["stock"] = None
        self.assertIn("skus[0].stock", missing_fields(product))
        with self.assertRaises(ToolError):
            validate_product(product)


class StorageAndDraftTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_sqlite_reopen_and_source_change_invalidates_edit(self):
        product = synthetic_product()
        self.store.save_product(product, "test-only")
        self.store.db.execute("UPDATE products SET edited_json=?", (dumps(product),))
        self.store.db.commit()
        self.store.save_product(product, "test-only")
        self.assertEqual(self.store.product("999999", edited=True)["title"], product["title"])
        product["title"] += "变更"
        self.store.save_product(product, "test-only")
        with self.assertRaises(ToolError):
            self.store.product("999999", edited=True)
        other = Store(self.temp.name)
        try:
            self.assertEqual(other.product("999999")["title"], product["title"])
        finally:
            other.close()

    def test_duplicate_lock_survives_restart_and_blocks_changed_payload(self):
        payload = {"store_id": "test-store", "goods_id": "999999", "title": "one"}
        self.store.reserve_draft(payload)
        other = Store(self.temp.name)
        try:
            with self.assertRaises(ToolError) as error:
                other.reserve_draft({**payload, "title": "two"})
            self.assertEqual(error.exception.code, "DUPLICATE_DRAFT")
        finally:
            other.close()

    def test_download_without_rights_does_not_touch_network(self):
        with patch("urllib.request.build_opener") as network:
            with self.assertRaises(ToolError) as error:
                download_assets(self.store, "999999", ["images.example"])
            self.assertEqual(error.exception.code, "RIGHTS_UNCONFIRMED")
            network.assert_not_called()

    def test_reject_html_as_product_image(self):
        with self.assertRaises(ToolError):
            image_extension(b"<html>login</html>")

    def test_missing_confirmation_never_opens_browser_or_reserves(self):
        payload = {"goods_id": "999999"}
        with patch("pdd_tool.drafts.session") as browser:
            with self.assertRaises(ToolError) as error:
                save_draft(self.store, {}, payload, "yes")
            self.assertEqual(error.exception.code, "CONFIRMATION_REQUIRED")
            browser.assert_not_called()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM drafts").fetchone()[0], 0)

    def test_reopen_comparison_detects_images_prices_stock_shipping_and_specs(self):
        expected = {"product": synthetic_product(), "store_id": "test", "shipping_template_id": "t1", "dispatch_value": "48"}
        actual = copy.deepcopy(expected)
        self.assertTrue(compare(expected, actual)["verified"])
        actual["product"]["skus"][0]["stock"] = 1
        actual["product"]["skus"][0]["price_cents"] = 1
        actual["product"]["skus"][0]["specs"]["型号"] = "wrong"
        actual["product"]["main_images"] = []
        actual["shipping_template_id"] = "wrong"
        result = compare(expected, actual)
        self.assertFalse(result["verified"])
        self.assertEqual(set(result["differences"]), {"skus", "main_images", "shipping_template_id"})

    def test_timeout_after_one_save_click_retains_unknown_and_blocks_retry(self):
        config = {"merchant": {"store_id": {"selector": "#store"}},
                  "draft": {"verified": True, "verified_at": "test-only", "save_button_name": "保存草稿",
                            "create_url": "https://mms.pinduoduo.com/test-only", "success_selector": "#success",
                            "saved_id": {"selector": "#draft-id"}, "reopen_url_template": "https://mms.pinduoduo.com/test-only/{draft_id}",
                            "form": {"test": True}, "read": {"test": True}}}
        payload = {"goods_id": "999999", "store_id": "test", "shipping_template_id": "t1", "dispatch_value": "48",
                   "profile_hash": digest(config), "product": synthetic_product()}
        page = MagicMock()
        page.get_by_role.return_value.click.side_effect = TimeoutError("test-only unknown click outcome")
        context = MagicMock()
        context.new_page.return_value = page
        session = MagicMock()
        session.__enter__.return_value = context
        with patch("pdd_tool.drafts.plan", return_value=payload), patch("pdd_tool.drafts.session", return_value=session), \
             patch("pdd_tool.drafts.navigate"), patch("pdd_tool.drafts.evidence"), patch("pdd_tool.drafts.check_block"), \
             patch("pdd_tool.drafts.read_field", return_value="test"), patch("pdd_tool.drafts.fill_form"), \
             patch("pdd_tool.drafts.read_draft", return_value=payload):
            with self.assertRaises(ToolError):
                save_draft(self.store, config, payload, "保存草稿 " + digest(payload)[:12])
        self.assertEqual(page.get_by_role.return_value.click.call_count, 1)
        self.assertEqual(self.store.db.execute("SELECT state FROM drafts").fetchone()[0], "outcome_unknown")
        with self.assertRaises(ToolError) as error:
            self.store.reserve_draft(payload)
        self.assertEqual(error.exception.code, "DUPLICATE_DRAFT")


if __name__ == "__main__":
    unittest.main()
