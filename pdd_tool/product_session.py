"""Project-owned product reader using an ordinary, manually logged-in browser.

No manual cookie transfer, daily-profile copying, private API replay or anti-bot
signatures. This program's own state stays local. Live product-state mapping
remains unverified until a real capture.
"""
from __future__ import annotations

import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse

from .browser import check_block, evidence, navigate, session
from .core import ToolError, id_from_navigation, missing_fields, validate_url, write_json
from .product_attributes import normalize_attributes
from .product_images import clean_main_gallery


# Read product fields only. Do not serialize rawData wholesale: it can contain
# unrelated account data. In particular, never return cookies or access tokens.
READ_PRODUCT_STATE = Path(__file__).with_name('product_page_state.js').read_text(encoding='utf-8')


def _yuan_cents(value, field):
    if value is None or value == '':
        return None
    if not isinstance(value, str) or not re.fullmatch(r'\d+(?:\.\d{1,2})?', value):
        raise ToolError('PRODUCT_STATE_PRICE_UNIT', f'{field}不是已适配页面的元金额字符串。')
    try:
        cents = Decimal(value) * 100
    except InvalidOperation:
        raise ToolError('PRODUCT_STATE_PRICE_UNIT', f'{field}金额格式不合法。') from None
    if cents <= 0 or cents != cents.to_integral_value():
        raise ToolError('PRODUCT_STATE_PRICE_UNIT', f'{field}不能精确转换为正整数分。')
    return int(cents)


def _camel_goods(goods):
    """Actual observed rendered-page schema: price strings are yuan, quantity is stock."""
    raw_skus = goods.get('skus')
    if raw_skus is not None and not isinstance(raw_skus, list):
        raise ToolError('PRODUCT_SKU_SCHEMA', '原SKU不是列表。')
    skus = None
    if raw_skus is not None:
        skus = []
        for source in raw_skus:
            if not isinstance(source, dict):
                raise ToolError('PRODUCT_SKU_SCHEMA', '原SKU结构不符。')
            if source.get('goodsId') is not None and str(source['goodsId']) != str(goods.get('goodsID')):
                raise ToolError('PRODUCT_ID_MISMATCH', 'SKU所属商品与当前商品不一致。')
            skus.append({'sku_id':source.get('skuId'), 'group_price':_yuan_cents(source.get('groupPrice'), 'groupPrice'),
                         'normal_price':_yuan_cents(source.get('normalPrice'), 'normalPrice'),
                         'quantity':source.get('quantity'), 'thumb_url':source.get('thumbUrl'),
                         'specs':source.get('specs')})
    return {'goods_id':goods.get('goodsID'), 'goods_name':goods.get('goodsName'),
            'category_id':goods.get('catID'), 'gallery':goods.get('topGallery'),
            'detail_gallery':goods.get('detailGallery'), 'skus':skus, 'attributes':goods.get('attributes')}


def _integer(value, field, positive=False):
    if value is None or value == "":
        return None
    if type(value) is bool or not re.fullmatch(r"\d+", str(value)):
        raise ToolError("PRODUCT_STATE_NUMBER", f"商品字段{field}不是明确的整数，停止转换。")
    result = int(value)
    if positive and result <= 0:
        raise ToolError("PRODUCT_STATE_NUMBER", f"商品字段{field}必须大于0。")
    return result


def _image(value):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ToolError("PRODUCT_STATE_IMAGE", "商品图片地址类型不明确。")
    if value.startswith("//"):
        value = "https:" + value
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ToolError("PRODUCT_STATE_IMAGE", "商品图片不是明确的HTTPS地址。")
    return value


def _gallery(values):
    if values is None:
        return None
    if not isinstance(values, list):
        raise ToolError("PRODUCT_STATE_IMAGE", "商品图片列表结构不符。")
    result = []
    for item in values:
        value = item if isinstance(item, str) else item.get("url") if isinstance(item, dict) else None
        if value is None and isinstance(item, dict):
            value = item.get("image_url")
        image = _image(value)
        if image and image not in result:
            result.append(image)
    return result or None


def normalize_product_state(state, expected_goods_id):
    """Explicit candidate schema only; absent values stay absent, never guessed.

    Presence of a goods object is not enough: require matching ID and title.
    The platform may use a different schema; that is an explicit failure.
    """
    if not isinstance(state, dict):
        raise ToolError("PRODUCT_STATE_UNSUPPORTED", "商品页面结构不是对象。")
    if state.get("need_login") is True:
        raise ToolError("PRODUCT_LOGIN_REQUIRED", "商品页面要求登录，未尝试绕过。")
    goods = state.get("goods")
    if not isinstance(goods, dict):
        raise ToolError("PRODUCT_STATE_UNSUPPORTED", "页面未提供已支持的商品结构；需继续适配，不能当成采集成功。")
    if state.get('schema') == 'pdd_camel_goods_yuan_v1':
        goods = _camel_goods(goods)
    actual_id = str(goods.get("goods_id", ""))
    if not re.fullmatch(r"[1-9]\d{0,24}", actual_id) or (expected_goods_id and actual_id != expected_goods_id):
        raise ToolError("PRODUCT_ID_MISMATCH", "商品结构中的ID与目标链接不一致或缺失。")
    title = goods.get("goods_name")
    if not isinstance(title, str) or not title.strip():
        raise ToolError("PRODUCT_TITLE_MISSING", "没有取得明确商品标题，不把登录页当商品。")
    skus = []
    seen = set()
    raw_skus = goods.get("skus")
    if raw_skus is not None and not isinstance(raw_skus, list):
        raise ToolError("PRODUCT_SKU_SCHEMA", "原SKU不是列表。")
    for source in raw_skus or []:
        if not isinstance(source, dict):
            raise ToolError("PRODUCT_SKU_SCHEMA", "原SKU结构不符。")
        specs = {}
        spec_ids = {}
        raw_specs = source.get("specs")
        if raw_specs is not None and not isinstance(raw_specs, list):
            raise ToolError("PRODUCT_SPEC_SCHEMA", "SKU规格结构不符。")
        for spec in raw_specs or []:
            if not isinstance(spec, dict):
                raise ToolError("PRODUCT_SPEC_SCHEMA", "SKU规格项结构不符。")
            name, value = spec.get("spec_key"), spec.get("spec_value")
            if not isinstance(name, str) or not isinstance(value, str) or not name.strip() or not value.strip():
                raise ToolError("PRODUCT_SPEC_SCHEMA", "规格名称或值缺失，未自行命名。")
            if name in specs:
                raise ToolError("PRODUCT_SPEC_SCHEMA", "SKU内出现重复规格类型。")
            specs[name] = value
            if spec.get('spec_key_id') is not None or spec.get('spec_value_id') is not None:
                spec_ids[name] = {'key_id':spec.get('spec_key_id'), 'value_id':spec.get('spec_value_id')}
        sku_id = source.get("sku_id")
        key = str(sku_id) if sku_id is not None else tuple(sorted(specs.items()))
        if key in seen:
            raise ToolError("PRODUCT_SKU_DUPLICATE", "原商品出现重复SKU，不静默丢弃。")
        seen.add(key)
        group = _integer(source.get("group_price"), "group_price", True)
        single = _integer(source.get("normal_price"), "normal_price", True)
        skus.append({"source_sku_id": str(sku_id) if sku_id is not None else None,
                     "specs": specs or None, "price_cents": group,
                     "group_price_cents": group, "single_price_cents": single,
                     "stock": _integer(source.get("quantity"), "quantity"),
                     "image_url": _image(source.get("thumb_url"))})
        if spec_ids:
            skus[-1]['source_spec_ids'] = spec_ids
    candidates = list(state.get('attribute_candidates') or [])
    # Also accept the same named list in offline schema fixtures/imports.
    if isinstance(goods.get('attributes'), list):
        candidates.append({'source': 'goods.attributes', 'items': goods['attributes']})
    attributes = normalize_attributes(candidates)
    product = {"goods_id": actual_id, "title": title.strip(),
               "main_images": _gallery(goods.get("gallery")),
               "detail_images": _gallery(goods.get("detail_gallery")),
               "sku_images": list(dict.fromkeys(row["image_url"] for row in skus if row["image_url"])) or None,
               "skus": skus or None,
               "category_id": str(goods["category_id"]) if goods.get("category_id") is not None else None,
               "attributes": attributes, "collection_method": "project_browser_product_state_candidate_v1",
               "live_mapping_validated": False}
    clean_main_gallery(product)
    product['attribute_capture'] = {'status': 'captured' if attributes else 'not_found',
                                  'count': len(attributes or []), 'probe': state.get('attribute_probe') or {}}
    if state.get('schema'):
        product['capture_schema'] = state['schema']
        product['page_state_source'] = state.get('page_state_source')
    product["missing"] = missing_fields(product)
    return product


def wait_for_manual_login(page, target_url, store, seconds, progress):
    """Only wait for user login; no login button, credential or CAPTCHA actions."""
    deadline = time.monotonic() + seconds
    notified = False
    validate_url(page.url)
    while "login" in urlparse(page.url).path.lower():
        if not notified:
            progress("请在程序打开的商品窗口中自行登录；程序不读取或要求你复制Cookie。")
            store.event("product-session", "WAITING_FOR_MANUAL_LOGIN")
            notified = True
        if time.monotonic() >= deadline:
            raise ToolError("PRODUCT_LOGIN_TIMEOUT", "等待人工登录超时，未取得商品数据。")
        page.wait_for_timeout(500)
        validate_url(page.url)
    check_block(page)
    if notified:
        navigate(page, target_url, store, attempts=1)
        check_block(page)


def collect_url(store, url, source, channel="chrome", login_wait=300, progress=print, executable_path=None):
    if channel not in {"chrome", "msedge", "chromium"}:
        raise ToolError("BROWSER_CHANNEL", "浏览器只支持chrome/msedge/chromium。")
    if not 0 <= login_wait <= 900:
        raise ToolError("LOGIN_WAIT", "等待登录时间需在0到900秒之间。")
    link = store.add_link(url, source)
    store.event("product-session", "STARTED", link_id=link["id"], channel=channel)
    browser_config = {"browser_channel": channel}
    if executable_path:
        browser_config["browser_executable"] = executable_path
    with session(store, browser_config) as context:
        page = context.new_page()
        try:
            navigate(page, url, store, attempts=1)
            wait_for_manual_login(page, url, store, login_wait, progress)
            check_block(page)
            validate_url(page.url)
            expected_id = id_from_navigation(page.url) or link["goods_id"]
            state = page.evaluate(READ_PRODUCT_STATE)
            product = normalize_product_state(state, expected_id)
            directory = evidence(page, store, f"product-session-{link['id']}")
            # Save normalized allowlisted product fields, never the complete page
            # JS state or browser credentials. Keep candidate schema separate.
            write_json(directory / "product-candidate.json", product)
            store.save_product(product, directory)
            store.resolve(link["id"], product["goods_id"], "partial", "候选商品映射；类目属性等仍缺失，实店适配未验证。")
            store.event("product-session", "PARTIAL", goods_id=product["goods_id"], missing=product["missing"])
            return product
        except Exception as exc:
            code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
            evidence(page, store, f"product-session-{link['id']}-failed", body=False)
            store.resolve(link["id"], None, "blocked", code)
            store.event("product-session", code, link_id=link["id"])
            if isinstance(exc, ToolError):
                raise
            raise ToolError("PRODUCT_SESSION_ERROR", f"商品采集停止（{type(exc).__name__}），已保留本地证据。") from None
