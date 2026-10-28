"""Visible, ordinary Playwright; no stealth flags, captcha handlers or private APIs.

Selectors must come from an observed, authorized page. Empty defaults are deliberate.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from .core import (ToolError, canonical, cents, digest, id_from_navigation,
                   missing_fields, now, validate_url, write_json)


AUTH_MARKERS = ("请完成验证", "安全验证", "滑块验证", "访问过于频繁", "验证码验证", "人机验证")


def require_verified(profile, section):
    config = profile.get(section, {})
    if config.get("verified") is not True or not config.get("verified_at"):
        raise ToolError("ADAPTER_UNVERIFIED", f"{section} 页面映射尚未根据真实页面验证。")
    return config


def launch_options(profile):
    """Start the installed executable, not a persistent-profile browser.

    No caller-supplied flags, stealth switches or daily-profile access. Explicit
    executable paths fail clearly when absent rather than using another binary.
    """
    executable = profile.get("browser_executable")
    channel = profile.get("browser_channel") or "chrome"
    if executable:
        candidate = Path(executable)
        if not candidate.is_absolute() or not candidate.is_file():
            raise ToolError("BROWSER_EXECUTABLE_MISSING", "指定的浏览器exe不存在或不是绝对路径。")
        return {"headless": False, "executable_path": str(candidate)}
    if channel == "chrome":
        candidates = [Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
                      Path("C:/Program Files (x86)/Google/Chrome/Application/chrome.exe")]
        if os.environ.get("LOCALAPPDATA"):
            candidates.append(Path(os.environ["LOCALAPPDATA"]) / "Google/Chrome/Application/chrome.exe")
        candidate = next((p for p in candidates if p.is_file()), None)
        if not candidate:
            raise ToolError("BROWSER_EXECUTABLE_MISSING", "没有找到本机Chrome，请通过--executable-path指定已安装的chrome.exe。")
        return {"headless": False, "executable_path": str(candidate)}
    if channel == "msedge":
        return {"headless": False, "channel": "msedge"}
    if channel == "chromium":
        return {"headless": False}
    raise ToolError("BROWSER_CHANNEL", "浏览器只支持chrome/msedge/chromium。")


@contextlib.contextmanager
def session(store, profile):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ToolError("PLAYWRIGHT_MISSING", "请先安装项目及Playwright浏览器，详见README。") from None
    options = launch_options(profile)
    # This is state from this program's own context, never a user's daily profile.
    # It contains credentials and belongs only in the ignored local data folder.
    state_path = store.root / "browser-session-state.json"
    with sync_playwright() as playwright:
        browser = None
        try:
            browser = playwright.chromium.launch(**options)
            context_options = {"accept_downloads": False, "viewport": {"width": 1280, "height": 900}}
            if state_path.is_file():
                context_options["storage_state"] = str(state_path)
            context = browser.new_context(**context_options)
        except Exception as exc:
            if browser:
                browser.close()
            raise ToolError("BROWSER_LAUNCH", f"浏览器启动失败（{type(exc).__name__}）；检查exe路径或本地会话文件。") from None
        try:
            yield context
        finally:
            try:
                context.storage_state(path=str(state_path))
            except Exception:
                store.event("browser", "LOCAL_STATE_SAVE_FAILED")
            finally:
                try:
                    context.close()
                finally:
                    browser.close()


def navigate(page, url, store, attempts=3):
    """Only retry transport/5xx on read navigation. Never retry security/login blocks."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    for attempt in range(1, attempts + 1):
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if response and response.status in (401, 403, 429):
                raise ToolError("ACCESS_RESTRICTED", f"平台返回 HTTP {response.status}，停止自动重试。")
            if response and response.status >= 500:
                raise PlaywrightTimeout("server error")
            if response and response.status >= 400:
                raise ToolError("HTTP_ERROR", f"平台返回 HTTP {response.status}。")
            return
        except PlaywrightTimeout:
            store.event("navigate", "READ_RETRY", attempt=attempt)
            if attempt == attempts:
                raise ToolError("NAVIGATION_TIMEOUT", "只读页面导航重试后仍超时。") from None
            time.sleep(min(2 ** attempt, 4))


def check_block(page):
    parsed = urlparse(page.url)
    if any(part in parsed.path.lower() for part in ("login", "captcha", "verify", "risk")):
        raise ToolError("LOGIN_OR_SECURITY_REQUIRED", "页面要求人工登录或安全验证，自动化已停止。")
    text = page.locator("body").inner_text(timeout=10000)
    if any(marker in text for marker in AUTH_MARKERS):
        raise ToolError("SECURITY_CHALLENGE", "页面出现安全验证/限流提示，未尝试绕过。")


def evidence(page, store, label, body=True):
    directory = store.root / "evidence" / f"{time.time_ns()}-{label}"
    directory.mkdir(parents=True)
    try:
        page.screenshot(path=str(directory / "page.png"), full_page=True, timeout=15000)
    except Exception:
        store.event("evidence", "SCREENSHOT_FAILED", label=label)
    # Full URLs and HTML may contain tokens. Keep only pathname and visible content.
    write_json(directory / "navigation.json", {"time": now(), "origin": f"{urlparse(page.url).scheme}://{urlparse(page.url).netloc}",
                                               "path": urlparse(page.url).path})
    if body:
        try:
            (directory / "visible.txt").write_text(page.locator("body").inner_text(timeout=5000), encoding="utf-8")
        except Exception:
            pass
    return directory


def read_field(root, mapping):
    if not mapping or not mapping.get("selector"):
        return None
    locator = root.locator(mapping["selector"])
    if not locator.count():
        return None
    if locator.count() != 1:
        raise ToolError("SELECTOR_AMBIGUOUS", "字段选择器匹配多个元素，禁止取第一个猜测。")
    attr = mapping.get("attribute")
    value = locator.get_attribute(attr) if attr else locator.inner_text()
    return value.strip() if isinstance(value, str) and value.strip() else None


def read_images(root, mapping):
    if not mapping or not mapping.get("selector"):
        return None
    values = []
    for locator in root.locator(mapping["selector"]).all():
        value = locator.get_attribute(mapping.get("attribute", "src"))
        if value:
            if value.startswith("//"):
                value = "https:" + value
            if urlparse(value).scheme != "https":
                raise ToolError("IMAGE_URL", "图片地址不是明确的HTTPS地址，未猜测或改写。")
            if value not in values:
                values.append(value)
    return values or None


def read_skus(page, mapping):
    if not mapping or not mapping.get("row_selector"):
        return None
    rows = []
    for row in page.locator(mapping["row_selector"]).all():
        price = read_field(row, mapping.get("price"))
        stock = read_field(row, mapping.get("stock"))
        specs = {dimension: read_field(row, field) for dimension, field in mapping.get("specs", {}).items()}
        if stock is not None and not re.fullmatch(r"[0-9]+", stock):
            raise ToolError("STOCK_PARSE", "库存文本不是明确整数；禁止把销量当库存或估算。")
        if price is not None:
            if mapping.get("price_unit") == "yuan":
                price = cents(price)
            elif mapping.get("price_unit") == "cents" and re.fullmatch(r"[0-9]+", price):
                price = int(price)
            else:
                raise ToolError("PRICE_UNIT", "必须配置真实价格单位（yuan/cents），价格文本须为纯数值。")
        image = read_field(row, mapping.get("image"))
        if image and image.startswith("//"):
            image = "https:" + image
        rows.append({"source_sku_id": read_field(row, mapping.get("id")),
                     "specs": specs or None, "price_cents": price,
                     "stock": int(stock) if stock is not None else None, "image_url": image})
    return rows or None


def read_product(page, config, goods_id):
    skus = read_skus(page, config.get("skus"))
    attributes = None
    if config.get("attributes", {}).get("row_selector"):
        attributes = []
        for row in page.locator(config["attributes"]["row_selector"]).all():
            attribute = {"name": read_field(row, config["attributes"].get("name")),
                         "value": read_field(row, config["attributes"].get("value"))}
            attr_id = read_field(row, config["attributes"].get("id"))
            if attr_id:
                attribute["id"] = attr_id
            attributes.append(attribute)
    product = {"goods_id": goods_id, "title": read_field(page, config.get("title")),
               "main_images": read_images(page, config.get("main_images")),
               "detail_images": read_images(page, config.get("detail_images")),
               "sku_images": list(dict.fromkeys(s["image_url"] for s in skus or [] if s.get("image_url"))) or None,
               "skus": skus, "category_id": read_field(page, config.get("category_id")),
               "attributes": attributes, "collection_method": "visible_dom"}
    product["missing"] = missing_fields(product)
    return product


def collect(store, profile, link_id):
    row = store.db.execute("SELECT * FROM links WHERE id=?", (link_id,)).fetchone()
    if not row:
        raise ToolError("LINK_NOT_FOUND", "链接不存在。")
    with session(store, profile) as context:
        page = context.new_page()
        try:
            navigate(page, row["original_url"], store)
            goods_id = id_from_navigation(page.url) or row["goods_id"]
            directory = evidence(page, store, f"link-{link_id}")
            if goods_id:
                store.resolve(link_id, goods_id, "resolved", "从真实浏览器导航地址解析")
            check_block(page)
            if not goods_id:
                raise ToolError("UNRESOLVED", "页面未提供可验证商品ID。")
            config = require_verified(profile, "product")
            product = read_product(page, config, goods_id)
            if not product.get("title"):
                raise ToolError("TITLE_MISSING", "未采到真实标题，不把其他页面当商品入库。")
            store.save_product(product, directory)
            status = "partial" if product["missing"] else "collected"
            store.resolve(link_id, goods_id, status, "缺失：" + ",".join(product["missing"]))
            store.event("collect", status.upper(), goods_id=goods_id, missing=product["missing"])
            return product
        except Exception as exc:
            code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
            evidence(page, store, f"link-{link_id}-failed")
            store.resolve(link_id, None, "blocked", code)
            store.event("collect", code, link_id=link_id)
            if isinstance(exc, ToolError):
                raise
            raise ToolError("BROWSER_ERROR", f"采集异常：{type(exc).__name__}，参见本地截图。") from None


def inspect_merchant(store, profile):
    """Read shipping/category option labels and values; do not invent platform endpoints."""
    config = require_verified(profile, "merchant")
    validate_url(config["settings_url"], ("mms.pinduoduo.com",))
    with session(store, profile) as context:
        page = context.new_page()
        navigate(page, config["settings_url"], store)
        directory = evidence(page, store, "merchant-settings")
        check_block(page)
        store_id = read_field(page, config.get("store_id"))
        if store_id != config.get("expected_store_id"):
            raise ToolError("STORE_MISMATCH", "当前登录店铺ID与目标店铺不一致或未读取。")
        result = {"store_id": store_id, "captured_at": now(), "evidence": str(directory)}
        for key in ("shipping_templates", "category_attributes"):
            mapping = config.get(key, {})
            items = []
            if mapping.get("row_selector"):
                for row in page.locator(mapping["row_selector"]).all():
                    item = {"id": read_field(row, mapping.get("id")),
                            "name": read_field(row, mapping.get("name"))}
                    if item["id"] and item["name"]:
                        items.append(item)
            result[key] = items or None
        result["missing"] = [key for key in ("shipping_templates", "category_attributes") if not result[key]]
        write_json(store.root / "merchant-options.json", result)
        store.event("merchant", "PARTIAL" if result["missing"] else "READ", missing=result["missing"])
        return result
