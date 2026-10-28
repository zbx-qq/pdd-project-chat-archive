"""Read-only merchant draft mapping from the supplied commit.detail.get document.

Uses platform field identities, including spec IDs and separate purchase prices.
Does not create drafts, map foreign shop products, or invent attribute labels.
"""
from __future__ import annotations

import json
import re
import time

from .core import ToolError, now, write_json


def positive_id(value, field):
    if type(value) is bool or not re.fullmatch(r"[1-9][0-9]{0,24}", str(value)):
        raise ToolError("DRAFT_ID_INVALID", f"{field}必须是明确的正整数ID。")
    return str(value)


def integer(value, field):
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ToolError("DRAFT_FIELD_INVALID", f"{field}不是明确的非负整数，未自动转换或补值。")
    return value


def image_list(value, field):
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(url, str) or not url for url in value):
        raise ToolError("DRAFT_FIELD_INVALID", f"{field}应为图片URL字符串数组。")
    return list(value)


def attributes(value, *, request):
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ToolError("DRAFT_FIELD_INVALID", "商品属性必须为对象数组。")
    items = []
    for item in value:
        # Display names are absent from this response schema; keep numeric identities.
        items.append({"ref_pid": str(item["ref_pid"]) if item.get("ref_pid") is not None else None,
                      "vid": str(item["vid"]) if item.get("vid") is not None else None,
                      "value": item.get("value" if request else "vvalue"),
                      "spec_id": str(item["spec_id"]) if item.get("spec_id") is not None else None})
    return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))


def sku_spec_ids(item, *, request):
    if request:
        value = item.get("spec_id_list")
        # edit.goods.commit documents this field as a STRING carrying a JSON list.
        if not isinstance(value, str):
            raise ToolError("DRAFT_SPEC_FORMAT", "新增草稿spec_id_list须按所提供文档传JSON数组字符串。")
        try:
            value = json.loads(value)
        except ValueError:
            raise ToolError("DRAFT_SPEC_FORMAT", "spec_id_list不是有效JSON数组字符串。") from None
    else:
        specs = item.get("spec")
        if specs is None:
            return None
        if not isinstance(specs, list) or any(not isinstance(s, dict) for s in specs):
            raise ToolError("DRAFT_SPEC_FORMAT", "回读spec应为对象数组。")
        value = [s.get("spec_id") for s in specs]
    if not isinstance(value, list) or not value:
        raise ToolError("DRAFT_SPEC_FORMAT", "SKU规格ID数组不能为空。")
    result = [positive_id(spec_id, "spec_id") for spec_id in value]
    if len(set(result)) != len(result):
        raise ToolError("DRAFT_SPEC_FORMAT", "SKU规格ID重复。")
    return sorted(result, key=int)


def skus(value, *, request):
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ToolError("DRAFT_FIELD_INVALID", "SKU必须为对象数组。")
    result = []
    seen = set()
    for item in value:
        ids = sku_spec_ids(item, request=request)
        key = tuple(ids) if ids else None
        if key is not None and key in seen:
            raise ToolError("DRAFT_DUPLICATE_SKU", "SKU出现重复规格组合。")
        if key is not None:
            seen.add(key)
        result.append({"spec_ids": ids,
                       "single_price_cents": integer(item.get("price"), "sku.price"),
                       "group_price_cents": integer(item.get("multi_price"), "sku.multi_price"),
                       "stock": integer(item.get("quantity"), "sku.quantity"),
                       "image_url": item.get("thumb_url"),
                       "is_onsale": integer(item.get("is_onsale"), "sku.is_onsale"),
                       "limit_quantity": integer(item.get("limit_quantity"), "sku.limit_quantity"),
                       "properties": attributes(item.get("sku_properties" if request else "sku_property_list"), request=True),
                       "weight_grams": integer(item.get("weight"), "sku.weight")})
    return sorted(result, key=lambda item: tuple(item["spec_ids"] or []))


def business_fields(data, *, request):
    return {
        "title": data.get("goods_name"),
        "carousel_images": image_list(data.get("carousel_gallery" if request else "carousel_gallery_list"), "carousel_gallery"),
        "detail_images": image_list(data.get("detail_gallery" if request else "detail_gallery_list"), "detail_gallery"),
        "category_id": positive_id(data["cat_id"], "cat_id") if data.get("cat_id") is not None else None,
        "attributes": attributes(data.get("goods_properties" if request else "goods_property_list"), request=request),
        "skus": skus(data.get("sku_list"), request=request),
        "market_price_cents": integer(data.get("market_price"), "market_price"),
        "shipping_template_id": positive_id(data["cost_template_id"], "cost_template_id") if data.get("cost_template_id") is not None else None,
        "shipment_limit_second": integer(data.get("shipment_limit_second"), "shipment_limit_second"),
        "delivery_one_day": integer(data.get("delivery_one_day"), "delivery_one_day"),
        "delivery_type": integer(data.get("delivery_type"), "delivery_type"),
    }


def normalize_commit_detail(response, goods_id, goods_commit_id):
    goods_id = positive_id(goods_id, "goods_id")
    goods_commit_id = positive_id(goods_commit_id, "goods_commit_id")
    data = response.get("goods_commit_detail_response") if isinstance(response, dict) else None
    if not isinstance(data, dict) or not data:
        raise ToolError("DRAFT_RESPONSE_SCHEMA", "响应缺少goods_commit_detail_response对象。")
    if positive_id(data.get("goods_id"), "返回goods_id") != goods_id:
        raise ToolError("DRAFT_ID_MISMATCH", "返回商品ID与请求不一致。")
    if positive_id(data.get("goods_commit_id"), "返回goods_commit_id") != goods_commit_id:
        raise ToolError("DRAFT_ID_MISMATCH", "返回草稿ID与请求不一致。")
    status = integer(data.get("goods_status"), "goods_status")
    if status is not None and status not in (0, 1, 2, 3):
        raise ToolError("DRAFT_STATUS_UNKNOWN", "出现文档未定义的商品状态，停止自动判断。")
    result = {"remote_goods_id": goods_id, "remote_commit_id": goods_commit_id,
              "goods_status": status, "deleted": integer(data.get("deleted"), "deleted"),
              "fields": business_fields(data, request=False)}
    missing = [key for key, value in result["fields"].items() if value is None]
    for index, sku in enumerate(result["fields"]["skus"] or []):
        missing.extend(f"skus[{index}].{key}" for key, value in sku.items() if value is None)
    for key in ("goods_status", "deleted"):
        if result[key] is None:
            missing.append(key)
    result["missing"] = missing
    return result


def compare_draft_request(request_body, actual):
    """Compare a reviewed edit.goods.commit business body to the separate read response."""
    supported = {"goods_name", "carousel_gallery", "detail_gallery", "cat_id", "goods_properties", "sku_list",
                 "market_price", "cost_template_id", "shipment_limit_second", "delivery_one_day", "delivery_type"}
    if set(request_body) - supported:
        raise ToolError("DRAFT_UNSUPPORTED_VERIFICATION", "计划包含尚未实现回读核验的字段，不能忽略后判定成功。")
    attribute_supported = {"ref_pid", "vid", "value", "spec_id"}
    if any(set(item) - attribute_supported for item in request_body.get("goods_properties") or []):
        raise ToolError("DRAFT_UNSUPPORTED_VERIFICATION", "商品属性包含尚未实现回读核验的字段。")
    sku_supported = {"spec_id_list", "price", "multi_price", "quantity", "thumb_url", "is_onsale", "weight",
                     "limit_quantity", "sku_properties"}
    if any(set(item) - sku_supported for item in request_body.get("sku_list") or []):
        raise ToolError("DRAFT_UNSUPPORTED_VERIFICATION", "SKU包含尚未实现回读核验的字段。")
    if any(set(prop) - attribute_supported for item in request_body.get("sku_list") or []
           for prop in item.get("sku_properties") or []):
        raise ToolError("DRAFT_UNSUPPORTED_VERIFICATION", "SKU属性包含尚未实现回读核验的字段。")
    expected = business_fields(request_body, request=True)
    missing = [key for key, value in expected.items() if value is None]
    for attr in expected["attributes"] or []:
        if not attr["ref_pid"] or not isinstance(attr["value"], str) or not attr["value"]:
            missing.append("attributes.ref_pid_or_value")
    for index, sku in enumerate(expected["skus"] or []):
        missing.extend(f"skus[{index}].{key}" for key, value in sku.items() if value is None)
    if missing or not expected["title"] or not expected["skus"] or not expected["carousel_images"] or not expected["detail_images"]:
        raise ToolError("DRAFT_EXPECTED_INCOMPLETE", "待核验计划字段不完整，不能用缺失值核验缺失值。")
    differences = {key: {"expected": value, "actual": actual["fields"].get(key)}
                   for key, value in expected.items() if value != actual["fields"].get(key)}
    # The document defines 0 as editing. Other states are not accepted for this draft-only task.
    if actual.get("goods_status") != 0:
        differences["goods_status"] = {"expected": 0, "actual": actual.get("goods_status")}
    if actual.get("deleted") != 0:
        differences["deleted"] = {"expected": 0, "actual": actual.get("deleted")}
    return {"verified": not differences and not actual.get("missing"), "differences": differences,
            "missing": actual.get("missing", []), "checked_at": now()}


def read_commit_detail(client, goods_id, goods_commit_id):
    goods_id = positive_id(goods_id, "goods_id")
    goods_commit_id = positive_id(goods_commit_id, "goods_commit_id")
    response = client.call_read("pdd.goods.commit.detail.get",
                                {"goods_id": int(goods_id), "goods_commit_id": int(goods_commit_id)})
    # If a successful-looking response is malformed, preserve it before attempting mapping.
    evidence_path = None
    if client.store:
        evidence_path = client.store.root / "evidence" / f"{time.time_ns()}-api-draft-{goods_commit_id}"
        write_json(evidence_path / "raw-response.json", response)
    normalized = normalize_commit_detail(response, goods_id, goods_commit_id)
    if evidence_path:
        write_json(evidence_path / "normalized.json", normalized)
    return normalized, str(evidence_path) if evidence_path else None
