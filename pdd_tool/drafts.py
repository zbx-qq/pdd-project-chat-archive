from __future__ import annotations

import hashlib
import contextlib
import re
from decimal import Decimal
from pathlib import Path

from .browser import (check_block, evidence, navigate, read_field, read_product,
                      require_verified, session)
from .core import ToolError, digest, missing_fields, now, read_json, validate_url, write_json


def validate_product(product):
    if product.get("live_mapping_validated") is False:
        raise ToolError("PRODUCT_MAPPING_UNVERIFIED", "商品字段映射尚未实店核验，不能用候选结果直接提交草稿。")
    missing = missing_fields(product)
    for i, sku in enumerate(product.get("skus") or []):
        if not sku.get("specs") or any(v in (None, "") for v in sku["specs"].values()):
            missing.append(f"skus[{i}].specs.values")
        if type(sku.get("price_cents")) is not int or sku["price_cents"] <= 0:
            missing.append(f"skus[{i}].price_cents.valid")
        if type(sku.get("stock")) is not int or sku["stock"] < 0:
            missing.append(f"skus[{i}].stock.valid")
    for index, attribute in enumerate(product.get("attributes") or []):
        if not attribute.get("name") or attribute.get("value") in (None, ""):
            missing.append(f"attributes[{index}]")
    specs = [tuple(sorted(row["specs"].items())) for row in product.get("skus") or [] if row.get("specs")]
    if len(set(specs)) != len(specs):
        missing.append("skus.duplicate_specs")
    if not product.get("title") or len(product["title"]) > 60:
        missing.append("title.valid")
    if missing:
        raise ToolError("INCOMPLETE_PRODUCT", "提交被阻止，字段缺失或不合法：" + ", ".join(sorted(set(missing))))


def plan(store, profile, goods_id, shipping_template_id, dispatch_value):
    rights = store.require_rights(goods_id)
    config = require_verified(profile, "merchant")
    draft_config = require_verified(profile, "draft")
    if not config.get("expected_store_id") or not config.get("expected_store_name"):
        raise ToolError("TARGET_STORE_REQUIRED", "必须指定真实目标店铺名称及ID。")
    if rights["store_name"] != config["expected_store_name"]:
        raise ToolError("RIGHTS_STORE_MISMATCH", "素材授权记录未覆盖当前目标店铺。")
    options_path = store.root / "merchant-options.json"
    if not options_path.exists():
        raise ToolError("OPTIONS_REQUIRED", "先读取目标店铺可用运费模板及类目属性。")
    options = read_json(options_path)
    if options.get("store_id") != config["expected_store_id"]:
        raise ToolError("STORE_MISMATCH", "可选项快照来自其他店铺。")
    shipping = next((row for row in options.get("shipping_templates") or [] if row["id"] == shipping_template_id), None)
    if not shipping:
        raise ToolError("SHIPPING_UNAVAILABLE", "运费模板不在实读可选项中。")
    if not options.get("category_attributes"):
        raise ToolError("CATEGORY_OPTIONS_MISSING", "未取得目标类目属性，不猜测必填项。")
    allowed_dispatch = draft_config.get("allowed_dispatch_values", [])
    if not dispatch_value or dispatch_value not in allowed_dispatch:
        raise ToolError("DISPATCH_REQUIRED", "发货设置必须来自已验证页面的可用值。")
    row = store.db.execute('SELECT edited_json FROM products WHERE goods_id=?', (goods_id,)).fetchone()
    product = store.product(goods_id, edited=bool(row and row['edited_json']))
    validate_product(product)
    # Do not silently pick category attributes; values must be compatible with real target options.
    available = {(item["id"], item["name"]) for item in options["category_attributes"]}
    for attribute in product["attributes"]:
        if (str(attribute.get("id", "")), attribute["name"]) not in available:
            raise ToolError("CATEGORY_MAPPING_REQUIRED", "来源类目属性尚未与目标可用属性对应；本阶段不自动猜测匹配。")
    assets = []
    urls = list(dict.fromkeys(url for key in ("main_images", "detail_images", "sku_images") for url in product[key]))
    for url in urls:
        asset = store.db.execute("SELECT * FROM assets WHERE goods_id=? AND url=?", (goods_id, url)).fetchone()
        if not asset or not Path(asset["path"]).is_file():
            raise ToolError("ASSET_MISSING", "真实图片尚未全部下载。")
        if hashlib.sha256(Path(asset["path"]).read_bytes()).hexdigest() != asset["sha256"]:
            raise ToolError("ASSET_CHANGED", "本地图片内容发生变化，请重新下载核对。")
        assets.append(dict(asset))
    payload = {"version": 1, "goods_id": goods_id, "store_id": config["expected_store_id"],
               "store_name": config["expected_store_name"], "product": product,
               "shipping_template_id": shipping_template_id, "shipping_template_name": shipping["name"],
               "dispatch_value": dispatch_value, "assets": assets, "rights": rights,
               "profile_hash": digest(profile), "options_hash": digest(options)}
    source = store.product(goods_id)
    payload["change_summary"] = {
        "title": source["title"] != product["title"],
        "specs": [s.get("specs") for s in source["skus"]] != [s.get("specs") for s in product["skus"]],
        "prices": [s.get("price_cents") for s in source["skus"]] != [s.get("price_cents") for s in product["skus"]],
        "stocks": [s.get("stock") for s in source["skus"]] != [s.get("stock") for s in product["skus"]]}
    write_json(store.root / "plans" / f"{goods_id}.json", payload)
    store.event("plan", "READY_FOR_REVIEW", goods_id=goods_id, payload_hash=digest(payload))
    return payload


def comparable(product):
    """Compare all required business fields, ignoring source-only metadata."""
    def sku_key(row):
        return digest(row.get("specs") or {})
    return {"title": product.get("title"), "main_images": product.get("main_images"),
            "detail_images": product.get("detail_images"), "sku_images": sorted(product.get("sku_images") or []),
            "category_id": product.get("category_id"),
            "attributes": sorted(product.get("attributes") or [], key=lambda a: str(a.get("name"))),
            "skus": [{key: row.get(key) for key in ("specs", "price_cents", "group_price_cents", "single_price_cents", "stock", "image_url")}
                     for row in sorted(product.get("skus") or [], key=sku_key)]}


def compare(expected, actual):
    left, right = comparable(expected["product"]), comparable(actual["product"])
    differences = {field: {"expected": left[field], "actual": right[field]} for field in left if left[field] != right[field]}
    for field in ("store_id", "shipping_template_id", "dispatch_value"):
        if expected.get(field) != actual.get(field):
            differences[field] = {"expected": expected.get(field), "actual": actual.get(field)}
    return {"verified": not differences, "differences": differences, "checked_at": now()}


def fill_exact(root, mapping, value):
    if not mapping or not mapping.get("selector"):
        raise ToolError("FORM_MAPPING_MISSING", "真实表单字段映射缺失。")
    locator = root.locator(mapping["selector"])
    if locator.count() != 1:
        raise ToolError("FORM_AMBIGUOUS", "表单字段必须唯一匹配。")
    if mapping.get("mode") == "select":
        locator.select_option(str(value))
    else:
        locator.fill(str(value))


def fill_form(page, config, payload):
    product = payload["product"]
    fill_exact(page, config.get("title"), product["title"])
    fill_exact(page, config.get("category_id"), product["category_id"])
    fill_exact(page, config.get("shipping_template_id"), payload["shipping_template_id"])
    fill_exact(page, config.get("dispatch_value"), payload["dispatch_value"])
    for attr in product["attributes"]:
        fill_exact(page, config.get("attributes", {}).get(str(attr["id"])), attr["value"])
    assets = {a["url"]: a["path"] for a in payload["assets"]}
    for key in ("main_images", "detail_images"):
        mapping = config.get(key, {})
        if mapping.get("mode") != "files" or not mapping.get("selector"):
            raise ToolError("IMAGE_FORM_MAPPING", "主图/详情图文件上传映射未验证。")
        upload = page.locator(mapping["selector"])
        if upload.count() != 1:
            raise ToolError("IMAGE_FORM_AMBIGUOUS", "图片上传控件不唯一。")
        upload.set_input_files([assets[url] for url in product[key]])
    sku_map = config.get("skus", {})
    if not sku_map.get("row_selector"):
        raise ToolError("SKU_FORM_MAPPING", "SKU行映射缺失。")
    rows = page.locator(sku_map["row_selector"])
    if rows.count() != len(product["skus"]):
        raise ToolError("SKU_ROW_COUNT", "实际SKU行数与计划不同；需先验证本类目的规格建行流程，未盲点按钮。")
    for i, sku in enumerate(product["skus"]):
        row = rows.nth(i)
        for dimension, value in sku["specs"].items():
            fill_exact(row, sku_map.get("specs", {}).get(dimension), value)
        fill_exact(row, sku_map.get("price"), format(Decimal(sku["price_cents"]) / 100, ".2f"))
        fill_exact(row, sku_map.get("stock"), sku["stock"])
        image_map = sku_map.get("image", {})
        if not image_map.get("selector") or image_map.get("mode") != "files":
            raise ToolError("SKU_IMAGE_MAPPING", "SKU图片上传映射缺失。")
        image_input = row.locator(image_map["selector"])
        if image_input.count() != 1:
            raise ToolError("SKU_IMAGE_MAPPING", "SKU图片控件不唯一。")
        image_input.set_input_files(assets[sku["image_url"]])


def read_draft(page, profile, goods_id):
    config = require_verified(profile, "draft")
    read_config = config.get("read", {})
    if not read_config:
        raise ToolError("DRAFT_READ_MAPPING", "没有真实草稿回读字段映射。")
    check_block(page)
    return {"product": read_product(page, read_config, goods_id),
            "store_id": read_field(page, profile["merchant"].get("store_id")),
            "shipping_template_id": read_field(page, read_config.get("shipping_template_id")),
            "dispatch_value": read_field(page, read_config.get("dispatch_value"))}


@contextlib.contextmanager
def _browser_context(store, profile, existing):
    if existing is not None:
        yield existing
    else:
        with session(store, profile) as context:
            yield context


def save_draft(store, profile, payload, confirmation, *, existing_context=None):
    # No --yes flag, and piped approval is rejected by the CLI. Bind review to exact plan.
    expected = "保存草稿 " + digest(payload)[:12]
    if confirmation != expected:
        raise ToolError("CONFIRMATION_REQUIRED", "未收到与拟提交内容一致的人工确认。")
    if digest(profile) != payload["profile_hash"]:
        raise ToolError("PLAN_STALE", "页面映射配置变化，必须重新生成计划并确认。")
    fresh = plan(store, profile, payload["goods_id"], payload["shipping_template_id"], payload["dispatch_value"])
    if digest(fresh) != digest(payload):
        raise ToolError("PLAN_STALE", "商品、授权、图片或店铺选项变化，必须重新审阅计划。")
    config = require_verified(profile, "draft")
    if config.get("save_button_name") != "保存草稿":
        raise ToolError("DRAFT_ONLY", "唯一允许的提交按钮是精确名称“保存草稿”。")
    validate_url(config["create_url"], ("mms.pinduoduo.com",))
    if not all(config.get(k) for k in ("success_selector", "saved_id", "reopen_url_template", "form", "read")):
        raise ToolError("DRAFT_MAPPING_INCOMPLETE", "草稿表单、成功结果及回读映射必须全部验证后才可尝试。")
    draft_id = store.reserve_draft(payload)
    store.event("draft", "RESERVED", draft_id=draft_id, payload_hash=digest(payload))
    with _browser_context(store, profile, existing_context) as context:
        page = context.new_page()
        clicked = False
        try:
            navigate(page, config["create_url"], store)
            evidence(page, store, f"draft-{draft_id}-before")
            check_block(page)
            if read_field(page, profile["merchant"].get("store_id")) != payload["store_id"]:
                raise ToolError("STORE_MISMATCH", "当前登录店铺不是目标店铺。")
            fill_form(page, config["form"], payload)
            evidence(page, store, f"draft-{draft_id}-filled")
            before = read_draft(page, profile, payload["goods_id"])
            precheck = compare(payload, before)
            write_json(store.root / "verification" / f"{draft_id}-before.json", precheck)
            if not precheck["verified"]:
                raise ToolError("PRECHECK_MISMATCH", "提交前回读与计划不一致，禁止保存；检查图片URL变化及字段映射。")
            store.draft_state(draft_id, "submitting")
            # Mark outcome unknown BEFORE dispatching click; never automatically retry writes.
            clicked = True
            page.get_by_role("button", name="保存草稿", exact=True).click(timeout=15000)
            success = config.get("success_selector")
            if not success:
                raise ToolError("SUCCESS_MAPPING_MISSING", "缺少已验证草稿保存结果选择器。")
            page.locator(success).wait_for(state="visible", timeout=15000)
            remote_id = read_field(page, config.get("saved_id"))
            if not remote_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", remote_id):
                raise ToolError("DRAFT_ID_MISSING", "保存后未读到有效草稿ID，不推断成功。")
            template = config.get("reopen_url_template", "")
            if template.count("{draft_id}") != 1:
                raise ToolError("DRAFT_URL_MISSING", "草稿回读URL模板未验证。")
            remote_url = template.replace("{draft_id}", remote_id)
            validate_url(remote_url, ("mms.pinduoduo.com",))
            store.draft_state(draft_id, "saved_unverified", remote_id, remote_url)
            evidence(page, store, f"draft-{draft_id}-saved")
            # New page is mandatory: reading the current form is not a reopen verification.
            reopened = context.new_page()
            navigate(reopened, remote_url, store)
            actual = read_draft(reopened, profile, payload["goods_id"])
            if read_field(reopened, config.get("saved_id")) != remote_id:
                raise ToolError("DRAFT_ID_MISMATCH", "重新打开的草稿ID与保存结果不一致或不可读。")
            evidence(reopened, store, f"draft-{draft_id}-reopened")
            report = compare(payload, actual)
            write_json(store.root / "verification" / f"{draft_id}.json", {"actual": actual, **report})
            store.draft_state(draft_id, "verified" if report["verified"] else "verification_failed")
            store.event("draft", "VERIFIED" if report["verified"] else "VERIFICATION_FAILED", draft_id=draft_id)
            return {"local_draft_id": draft_id, "remote_id": remote_id, **report}
        except Exception as exc:
            code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
            evidence(page, store, f"draft-{draft_id}-failed")
            current = store.db.execute("SELECT state FROM drafts WHERE id=?", (draft_id,)).fetchone()["state"]
            state = "outcome_unknown" if clicked and current == "submitting" else current if clicked else "pre_save_failed"
            store.draft_state(draft_id, state, error=code)
            store.event("draft", code, draft_id=draft_id, state=state)
            raise ToolError(code, f"草稿流程停止：{state}。保留截图及数据；禁止自动重建。") from None


def verify_saved(store, profile, draft_id, *, existing_context=None):
    row = store.db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    if not row or not row["remote_url"]:
        raise ToolError("RECONCILIATION_REQUIRED", "没有已确认的远端草稿地址；必须先在后台人工核对保存结果，不能重建。")
    import json
    payload = json.loads(row["payload_json"])
    validate_url(row["remote_url"], ("mms.pinduoduo.com",))
    with _browser_context(store, profile, existing_context) as context:
        page = context.new_page()
        navigate(page, row["remote_url"], store)
        evidence(page, store, f"draft-{draft_id}-verify")
        actual = read_draft(page, profile, row["goods_id"])
        if read_field(page, profile.get("draft", {}).get("saved_id")) != row["remote_id"]:
            raise ToolError("DRAFT_ID_MISMATCH", "重新打开的草稿ID与记录不一致或不可读。")
        report = compare(payload, actual)
        write_json(store.root / "verification" / f"{draft_id}.json", {"actual": actual, **report})
        store.draft_state(draft_id, "verified" if report["verified"] else "verification_failed")
        return report
