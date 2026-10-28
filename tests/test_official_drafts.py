"""Synthetic API payloads for documented schema mapping. No real product data."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pdd_tool.core import Store, ToolError
from pdd_tool.official_drafts import compare_draft_request, normalize_commit_detail, read_commit_detail


def synthetic_response():
    return {"goods_commit_detail_response": {
        "goods_id": 99001, "goods_commit_id": 88001, "goods_name": "本地合成测试草稿",
        "goods_status": 0, "deleted": 0, "cat_id": 101,
        "carousel_gallery_list": ["https://images.example/test-main.png"],
        "detail_gallery_list": ["https://images.example/test-detail.png"],
        "cost_template_id": 202, "shipment_limit_second": 86400, "delivery_one_day": 0, "delivery_type": 1,
        "market_price": 5000, "goods_property_list": [{"ref_pid": 303, "vid": 404, "vvalue": "合成测试值"}],
        "sku_list": [{"sku_id": 505, "price": 2000, "multi_price": 1500, "quantity": 0,
                      "thumb_url": "https://images.example/test-sku.png", "is_onsale": 1, "weight": 80,
                      "limit_quantity": 999, "sku_property_list": [],
                      "spec": [{"spec_id": 606, "parent_id": 707, "parent_name": "测试型号", "spec_name": "Model Test"}]}]}}


def synthetic_request():
    return {"goods_name": "本地合成测试草稿", "cat_id": 101,
            "carousel_gallery": ["https://images.example/test-main.png"],
            "detail_gallery": ["https://images.example/test-detail.png"],
            "cost_template_id": 202, "shipment_limit_second": 86400, "delivery_one_day": 0, "delivery_type": 1,
            "market_price": 5000, "goods_properties": [{"ref_pid": 303, "vid": 404, "value": "合成测试值"}],
            "sku_list": [{"price": 2000, "multi_price": 1500, "quantity": 0,
                          "thumb_url": "https://images.example/test-sku.png", "is_onsale": 1, "weight": 80,
                          "limit_quantity": 999, "sku_properties": [], "spec_id_list": "[606]"}]}


class OfficialDraftTests(unittest.TestCase):
    def actual(self, response=None):
        return normalize_commit_detail(response or synthetic_response(), "99001", "88001")

    def test_map_exact_field_names_two_prices_zero_stock_and_attribute_value(self):
        actual = self.actual()
        self.assertEqual(actual["missing"], [])
        self.assertEqual(actual["fields"]["skus"][0]["single_price_cents"], 2000)
        self.assertEqual(actual["fields"]["skus"][0]["group_price_cents"], 1500)
        self.assertEqual(actual["fields"]["skus"][0]["stock"], 0)
        self.assertEqual(actual["fields"]["attributes"][0]["value"], "合成测试值")
        self.assertNotIn("name", actual["fields"]["attributes"][0])
        self.assertTrue(compare_draft_request(synthetic_request(), actual)["verified"])

    def test_both_remote_ids_must_match(self):
        for field in ("goods_id", "goods_commit_id"):
            response = synthetic_response()
            response["goods_commit_detail_response"][field] += 1
            with self.subTest(field=field), self.assertRaises(ToolError) as error:
                self.actual(response)
            self.assertEqual(error.exception.code, "DRAFT_ID_MISMATCH")

    def test_missing_prices_and_stock_remain_null_not_zero(self):
        response = synthetic_response()
        sku = response["goods_commit_detail_response"]["sku_list"][0]
        for key in ("price", "multi_price", "quantity"):
            del sku[key]
        actual = self.actual(response)
        self.assertIsNone(actual["fields"]["skus"][0]["stock"])
        self.assertIn("skus[0].single_price_cents", actual["missing"])
        self.assertFalse(compare_draft_request(synthetic_request(), actual)["verified"])

    def test_wrong_image_price_stock_spec_and_dispatch_detected(self):
        response = synthetic_response()
        data = response["goods_commit_detail_response"]
        data["detail_gallery_list"] = []
        data["sku_list"][0].update({"price": 2100, "multi_price": 1600, "quantity": 5})
        data["sku_list"][0]["spec"][0]["spec_id"] = 607
        data["shipment_limit_second"] = 172800
        result = compare_draft_request(synthetic_request(), self.actual(response))
        self.assertFalse(result["verified"])
        self.assertEqual(set(result["differences"]), {"detail_images", "skus", "shipment_limit_second"})

    def test_other_status_deleted_or_unknown_never_pass_as_saved_draft(self):
        for status in (1, 2, 3, None):
            response = synthetic_response()
            response["goods_commit_detail_response"]["goods_status"] = status
            self.assertFalse(compare_draft_request(synthetic_request(), self.actual(response))["verified"])
        response = synthetic_response()
        response["goods_commit_detail_response"]["deleted"] = 1
        self.assertFalse(compare_draft_request(synthetic_request(), self.actual(response))["verified"])
        response["goods_commit_detail_response"]["goods_status"] = 999
        with self.assertRaises(ToolError):
            self.actual(response)

    def test_incomplete_or_unmapped_expected_fields_cannot_pass(self):
        request = synthetic_request()
        del request["sku_list"][0]["quantity"]
        with self.assertRaises(ToolError):
            compare_draft_request(request, self.actual())
        request = synthetic_request()
        request["is_pre_sale"] = True
        with self.assertRaises(ToolError) as error:
            compare_draft_request(request, self.actual())
        self.assertEqual(error.exception.code, "DRAFT_UNSUPPORTED_VERIFICATION")
        request = synthetic_request()
        request["goods_properties"][0]["img_url"] = "https://images.example/unmapped.png"
        with self.assertRaises(ToolError) as error:
            compare_draft_request(request, self.actual())
        self.assertEqual(error.exception.code, "DRAFT_UNSUPPORTED_VERIFICATION")

    def test_spec_identity_duplicate_and_malformed_json(self):
        request = synthetic_request()
        request["sku_list"][0]["spec_id_list"] = "[606,606]"
        with self.assertRaises(ToolError):
            compare_draft_request(request, self.actual())
        request["sku_list"][0]["spec_id_list"] = "not json"
        with self.assertRaises(ToolError):
            compare_draft_request(request, self.actual())

    def test_read_uses_documented_method_ids_and_saves_response_before_mapping_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            try:
                client = MagicMock()
                client.store = store
                response = synthetic_response()
                client.call_read.return_value = response
                actual, path = read_commit_detail(client, "99001", "88001")
                client.call_read.assert_called_once_with("pdd.goods.commit.detail.get", {"goods_id": 99001, "goods_commit_id": 88001})
                self.assertEqual(json.loads((Path(path) / "raw-response.json").read_text(encoding="utf-8")), response)
                self.assertTrue((Path(path) / "normalized.json").exists())
                response["goods_commit_detail_response"]["goods_id"] = 99002
                with self.assertRaises(ToolError):
                    read_commit_detail(client, "99001", "88001")
                self.assertEqual(len(list((store.root / "evidence").glob("*/raw-response.json"))), 2)
                self.assertEqual(store.db.execute("SELECT count(*) FROM products").fetchone()[0], 0)
                self.assertEqual(store.db.execute("SELECT count(*) FROM drafts").fetchone()[0], 0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
