"""Merchant form primitives; exercised on local pages, not live-validated.

No navigation, login, network replay, save or publish methods are provided here.
Writes remain restricted to local new-product fixtures until live integration.
"""
from __future__ import annotations

from decimal import Decimal
from urllib.parse import urlparse

from .core import ToolError
from .merchant_dom import coverage, read_snapshot, sku_key


BODY_ROWS = '[data-testid="beast-core-table-middle-tbody"] > tr'
SCROLLER = '[data-testid="beast-core-table-middle-body"] > div'

# outerHTML/page.content() serialize old value attributes in React forms.
# Read current DOM properties into an unattached clone; never modify the form.
CURRENT_HTML = """body => {
  const clone = body.cloneNode(true);
  const original = body.querySelectorAll('input,textarea,select');
  const copied = clone.querySelectorAll('input,textarea,select');
  original.forEach((input,i) => {
    const target = copied[i];
    if (input.tagName === 'TEXTAREA') {
      target.textContent = input.value;
    } else if (input.tagName === 'SELECT') {
      Array.from(input.options).forEach((option,j) => {
        if (option.selected) target.options[j].setAttribute('selected','');
        else target.options[j].removeAttribute('selected');
      });
    } else {
      target.setAttribute('value', input.value);
      if (input.checked) target.setAttribute('checked','');
      else target.removeAttribute('checked');
    }
  });
  return clone.outerHTML;
}"""


def window_snapshot(page):
    return read_snapshot(page.locator("body").evaluate(CURRENT_HTML))


def _scroller(page):
    locator = page.locator(SCROLLER)
    if locator.count() != 1:
        raise ToolError("MERCHANT_SCROLL_MAPPING", "SKU滚动容器不唯一或不存在。")
    return locator


def _position(locator, top):
    locator.evaluate("(el,top) => { el.scrollTop=top; el.dispatchEvent(new Event('scroll',{bubbles:true})); }", top)


def _settle(page):
    page.evaluate("() => new Promise(resolve => {setTimeout(resolve,120);requestAnimationFrame(() => requestAnimationFrame(resolve));})")


def scan_skus(page, max_windows=400):
    """Scroll and merge real rendered rows. Incomplete results stay incomplete.

    Restore scroll position on exit; don't assume a flat table has all rows.
    Conflicting snapshots, changing dimensions, and ambiguous rows fail closed.
    """
    initial = window_snapshot(page)
    dimensions = initial["dimensions"]
    merged = {}
    conflicts = []
    scrollers = page.locator(SCROLLER)
    if scrollers.count() == 0:
        return initial
    scroll = _scroller(page)
    original_top = scroll.evaluate("el => el.scrollTop")
    windows = 0
    try:
        _position(scroll, 0)
        _settle(page)
        for windows in range(1, max_windows + 1):
            current = window_snapshot(page)
            if current["dimensions"] != dimensions or current["goods_id"] != initial["goods_id"]:
                raise ToolError("MERCHANT_FORM_CHANGED", "扫描时商品或规格发生变化，停止读取。")
            for row in current["skus"]:
                key = sku_key(row)
                if key in merged and merged[key] != row:
                    conflicts.append(dict(row["specs"]))
                else:
                    merged[key] = row
            if conflicts:
                raise ToolError("MERCHANT_SKU_CONFLICT", "滚动期间同一SKU的数据不一致。")
            if coverage(dimensions, list(merged.values()))["complete"]:
                break
            size = scroll.evaluate("el => ({top:el.scrollTop,height:el.clientHeight,total:el.scrollHeight})")
            if size["top"] + size["height"] >= size["total"] - 1:
                break
            next_top = min(size["top"] + max(1, int(size["height"] * .5)), size["total"] - size["height"])
            _position(scroll, next_top)
            _settle(page)
            if scroll.evaluate("el => el.scrollTop") <= size["top"]:
                break
    finally:
        _position(scroll, original_top)
        _settle(page)
    result = dict(initial, skus=list(merged.values()))
    result["sku_coverage"] = coverage(dimensions, result["skus"])
    result["scanned_windows"] = windows
    result["missing"] = [item for item in initial["missing"] if item != "complete_sku_table"]
    if not result["sku_coverage"]["complete"]:
        result["missing"].append("complete_sku_table")
    return result


def _local_new_form(page):
    if page.url != "about:blank" and urlparse(page.url).scheme != "file":
        raise ToolError("MERCHANT_LIVE_UNVERIFIED", "该表单适配器尚未实店验证，当前只允许本地样本演练。")
    if window_snapshot(page)["page_mode"] != "new_product_form":
        raise ToolError("EXISTING_PRODUCT_READ_ONLY", "已有商品编辑页仅供读取，不自动修改。")


def fill_skus_local(page, desired_skus):
    """Exercise real input events against local new-product fixtures only.

    Match by specs, not row position. Validate entire plan before any edit.
    This method never clicks save or submit. No production CLI exposes it.
    """
    _local_new_form(page)
    original = scan_skus(page)
    if not original["sku_coverage"]["complete"]:
        raise ToolError("MERCHANT_SKUS_INCOMPLETE", "SKU读取不完整，停止填写。")
    desired = {}
    for row in desired_skus:
        if not isinstance(row.get("specs"), dict) or not row["specs"]:
            raise ToolError("MERCHANT_PATCH_INVALID", "SKU规格缺失。")
        key = sku_key(row)
        if key in desired:
            raise ToolError("MERCHANT_PATCH_DUPLICATE", "修改计划包含重复SKU。")
        for name in ("stock", "group_price_cents", "single_price_cents"):
            if type(row.get(name)) is not int or row[name] < (0 if name == "stock" else 1):
                raise ToolError("MERCHANT_PATCH_INVALID", "库存和两种价格必须明确且合法。")
        desired[key] = row
    if set(desired) != {sku_key(row) for row in original["skus"]}:
        raise ToolError("MERCHANT_PATCH_KEYS", "修改计划与实际SKU组合不同，不能按行号套用。")
    scroll = _scroller(page)
    original_top = scroll.evaluate("el => el.scrollTop")
    edited = set()
    try:
        _position(scroll, 0)
        _settle(page)
        for _ in range(400):
            current = window_snapshot(page)
            if current["unresolved_rendered_rows"]:
                raise ToolError("MERCHANT_ROW_AMBIGUOUS", "当前窗口存在无法对应规格的行，停止填写。")
            rows = page.locator(BODY_ROWS)
            if rows.count() != len(current["skus"]):
                raise ToolError("MERCHANT_ROW_AMBIGUOUS", "页面行数与已读取规格不一致。")
            for index, observed in enumerate(current["skus"]):
                key = sku_key(observed)
                if key in edited:
                    continue
                target = desired[key]
                inputs = rows.nth(index).locator('input[type="text"]')
                # Observed edit-layout: delta, resulting stock, group, single, code.
                if inputs.count() != 5:
                    raise ToolError("MERCHANT_ROW_LAYOUT", "SKU输入控件数量与样本不同。")
                for input_index, name in ((1, "stock"), (2, "group_price_cents"), (3, "single_price_cents")):
                    value = str(target[name]) if name == "stock" else format(Decimal(target[name]) / 100, ".2f")
                    inputs.nth(input_index).fill(value)
                    inputs.nth(input_index).blur()
                edited.add(key)
            if len(edited) == len(desired):
                break
            size = scroll.evaluate("el => ({top:el.scrollTop,height:el.clientHeight,total:el.scrollHeight})")
            if size["top"] + size["height"] >= size["total"] - 1:
                break
            _position(scroll, size["top"] + max(1, int(size["height"] * .5)))
            _settle(page)
        actual = scan_skus(page)
        if not actual["sku_coverage"]["complete"] or len(edited) != len(desired):
            raise ToolError("MERCHANT_FILL_INCOMPLETE", "未能完整填写并回读SKU。")
        for row in actual["skus"]:
            target = desired[sku_key(row)]
            if any(row[name] != target[name] for name in ("stock", "group_price_cents", "single_price_cents")):
                raise ToolError("MERCHANT_FILL_MISMATCH", "填写后读取值与计划不一致。")
        return {"status": "local_form_filled_and_read_back", "sku_count": len(edited),
                "remote_draft_saved": False, "live_validated": False}
    finally:
        _position(scroll, original_top)
        _settle(page)
