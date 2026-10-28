"""Read user-supplied merchant DOM, without executing HTML or contacting a site.

The output is evidence, not a collected product or permission to reuse materials.
SKU rows outside a virtual table's rendered window are never synthesized.
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from .core import ToolError, cents, now, write_json


@dataclass
class Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    parent: Node | None = field(default=None, repr=False)
    children: list = field(default_factory=list, repr=False)

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()

    def text(self):
        if self.tag in {"script", "style", "svg"}:
            return ""
        return "".join(c.text() if isinstance(c, Node) else c for c in self.children).strip()

    def has_class(self, token):
        return token in self.attrs.get("class", "").split()


class DOM(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = Node("document")
        self.current = self.root
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, dict(attrs), self.current)
        self.current.children.append(node)
        if tag not in self.VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        node = self.current
        while node.parent:
            if node.tag == tag:
                self.current = node.parent
                return
            node = node.parent

    def handle_data(self, data):
        self.current.children.append(data)


def only_value(nodes):
    values = [n.attrs.get("value") for n in nodes]
    if len(values) > 1:
        raise ToolError("MERCHANT_DOM_AMBIGUOUS", "页面字段不唯一，停止自动匹配。")
    return values[0] if values else None


def image_urls(node):
    urls = []
    for item in node.walk():
        candidates = []
        if item.tag == "img":
            candidates.append(item.attrs.get("src", ""))
        # Merchant product thumbnails use CSS backgrounds, not img elements.
        candidates += re.findall(r"url\(\s*['\"]?([^'\")]+)", item.attrs.get("style", ""))
        for url in candidates:
            if url.startswith("//"):
                url = "https:" + url
            if url.startswith("https://") and url not in urls:
                urls.append(url)
    return urls


def _number(text, money=False):
    if text is None or not str(text).strip():
        return None
    text = str(text).strip()
    if money:
        return cents(text)
    if not re.fullmatch(r"\d+", text):
        raise ToolError("MERCHANT_STOCK_PARSE", "页面库存不是非负整数，未自行补值。")
    return int(text)


def _cell_value(cell):
    inputs = [n for n in cell.walk() if n.tag == "input" and n.attrs.get("type") not in {"checkbox", "radio", "file"}]
    return only_value(inputs) if inputs else cell.text()


def _table_rows(nodes, dimensions):
    headers = []
    for row in nodes:
        if row.tag == "tr":
            columns = [c.text().lstrip("* ") for c in row.children if isinstance(c, Node) and c.tag == "th"]
            if "拼单价(元)" in columns and "单买价(元)" in columns:
                if headers and headers != columns:
                    raise ToolError("MERCHANT_TABLE_AMBIGUOUS", "发现不一致的SKU表头。")
                headers = columns
    if not headers:
        return [], 0
    rows, unresolved = [], 0
    # Track actual rowspan cells within each tbody. Never infer missing cells
    # in the middle of a virtual window from Cartesian-product row positions.
    for body in (n for n in nodes if n.tag == "tbody"):
        spans = {}
        for row in (c for c in body.children if isinstance(c, Node) and c.tag == "tr"):
            cells = [c for c in row.children if isinstance(c, Node) and c.tag == "td"]
            if not cells:
                continue
            mapped = {}
            cursor = 0
            active = dict(spans)
            spans = {i: (cell, count - 1) for i, (cell, count) in active.items() if count > 1}
            for i, (cell, _) in active.items():
                mapped[i] = cell
            for cell in cells:
                while cursor in mapped:
                    cursor += 1
                mapped[cursor] = cell
                span = int(cell.attrs.get("rowspan", "1"))
                if span > 1:
                    spans[cursor] = (cell, span - 1)
                cursor += 1
            # A virtual window may start inside a merged cell. Reject that
            # incomplete row instead of shifting prices into the wrong SKU.
            if set(mapped) != set(range(len(headers))):
                unresolved += 1
                continue
            record = dict(zip(headers, (mapped[i] for i in range(len(headers)))))
            if not all(name in record for name in dimensions):
                unresolved += 1
                continue
            specs = {name: record[name].text() for name in dimensions}
            if any(value not in dimensions[name] for name, value in specs.items()):
                unresolved += 1
                continue
            stock_cell = record.get("改后库存", record.get("库存"))
            group = record.get("拼单价(元)")
            single = record.get("单买价(元)")
            preview = record.get("预览图")
            urls = image_urls(preview) if preview else []
            rows.append({"specs": specs,
                         "stock": _number(_cell_value(stock_cell)) if stock_cell else None,
                         "current_stock": _number(_cell_value(record["当前库存"])) if "当前库存" in record else None,
                         "group_price_cents": _number(_cell_value(group), True) if group else None,
                         "single_price_cents": _number(_cell_value(single), True) if single else None,
                         "image_url": urls[0] if len(urls) == 1 else None,
                         "code": _cell_value(record["规格编码"]) if "规格编码" in record else None,
                         "state": record["状态"].text() if "状态" in record else None})
    return rows, unresolved


def sku_key(sku):
    return tuple(sorted(sku["specs"].items()))


def coverage(dimensions, rows):
    if not dimensions or any(not values for values in dimensions.values()):
        return {"expected_count": None, "read_count": len(rows), "missing_count": None, "complete": False}
    expected_count = math.prod(len(set(values)) for values in dimensions.values())
    actual = {tuple(row["specs"].get(k) for k in dimensions) for row in rows}
    valid_count = sum(all(value in dimensions[name] for name, value in zip(dimensions, key)) for key in actual)
    return {"expected_count": expected_count, "read_count": len(actual),
            "missing_count": expected_count - valid_count, "unexpected_count": len(actual) - valid_count,
            "complete": valid_count == len(actual) == expected_count}


def form_controls(nodes):
    """Describe controls in supplied HTML, without treating them as live mappings.

    An image accept list alone cannot distinguish main, auxiliary and detail
    uploads. Unknown markers stay unknown; file order is never a role mapping.
    """
    image_roles = {"carousel_img_localfile_upload": "main_images",
                   "white_bg_img_localfile_upload": "white_background_images",
                   "detail_img_localfile_upload": "detail_images"}
    uploads = []
    for node in nodes:
        if node.tag != "input" or node.attrs.get("type") != "file":
            continue
        marker = node.attrs.get("data-tracking-click-viewid")
        accepted = [value.strip().lower() for value in node.attrs.get("accept", "").split(",") if value.strip()]
        image_only = bool(accepted) and all(value.startswith("image/") for value in accepted)
        video = any(value.startswith("video/") for value in accepted)
        role = image_roles.get(marker, "unknown_images") if image_only else ("video" if video else "unknown")
        uploads.append({"role": role, "marker": marker, "accept": accepted,
                        "multiple": "multiple" in node.attrs})
    title = next((n for n in nodes if n.tag == "input" and n.attrs.get("placeholder", "").startswith("商品标题组成")), None)
    maximum = title.attrs.get("maxlength", "") if title else ""
    return {"title": {"placeholder": title.attrs.get("placeholder"),
                       "html_max_length": int(maximum) if maximum.isascii() and maximum.isdigit() else None} if title else None,
            "uploads": uploads, "live_validated": False}


def read_snapshot(html):
    nodes = list(DOM(html).root.walk())
    title = only_value(n for n in nodes if n.tag == "input" and n.attrs.get("placeholder", "").startswith("商品标题组成"))
    dimensions, current = {}, None
    for node in nodes:
        if node.tag != "input":
            continue
        placeholder, value = node.attrs.get("placeholder", ""), node.attrs.get("value", "").strip()
        if re.fullmatch(r"规格类型\d+", placeholder) and value:
            current = value
            if current in dimensions:
                raise ToolError("MERCHANT_SPEC_DUPLICATE", "规格类型重复。")
            dimensions[current] = []
        elif placeholder == "请输入规格名称" and value and current:
            if value in dimensions[current]:
                raise ToolError("MERCHANT_SPEC_DUPLICATE", "同一规格类型中出现重复值。")
            dimensions[current].append(value)
    rows, unresolved = _table_rows(nodes, dimensions)
    unique = {}
    for row in rows:
        key = sku_key(row)
        if key in unique and unique[key] != row:
            raise ToolError("MERCHANT_SKU_CONFLICT", "同一SKU出现不同数据。")
        unique[key] = row
    rows = list(unique.values())
    attributes = []
    form_items = [n for n in nodes if any(c.startswith("Form_item_") for c in n.attrs.get("class", "").split())]
    main_images, detail_images = [], []
    for node in form_items:
        label = next((n for n in node.walk() if n.tag == "label" and "Form_itemLabelContent_" in n.attrs.get("class", "")), None)
        if not label:
            continue
        name = re.sub(r"^(重要|\*)", "", label.text()).strip()
        if name == "商品轮播图":
            main_images.extend(url for child in node.walk() if "MaterialModalButton_v2_imageBox__" in child.attrs.get("class", "") for url in image_urls(child))
        ancestor = node.parent
        is_property = False
        while ancestor:
            is_property = is_property or ancestor.has_class("property-item")
            ancestor = ancestor.parent
        if not is_property:
            continue
        values = [n.attrs["value"] for n in node.walk() if n.tag == "input" and n.attrs.get("value")]
        tags = [n.text() for n in node.walk() if n.attrs.get("data-testid") == "beast-core-tagGroup-tag"]
        placeholders = {n.attrs["placeholder"] for n in node.walk() if n.attrs.get("placeholder")}
        selected_text = [n.text() for n in node.walk() if "ST_selectValueSingle_" in n.attrs.get("class", "")
                         and n.text() not in placeholders and n.text()]
        attributes.append({"id": None, "name": name, "values": list(dict.fromkeys(tags or values or selected_text)) or None})
    checked = [n.text() for n in nodes if n.tag == "label" and any(c.tag == "input" and "checked" in c.attrs for c in n.walk())]
    ids = set(re.findall(r"商品ID\s*[:：]\s*(\d+)", " ".join(n.text() for n in nodes if n.has_class("goods-id-wrap"))))
    if len(ids) > 1:
        raise ToolError("MERCHANT_ID_AMBIGUOUS", "页面出现多个商品ID。")
    category = min((n.text() for n in nodes if n.text().count(">") == 2 and "手机保护套/壳" in n.text() and len(n.text()) < 70), key=len, default=None)
    for node in nodes:
        if node.has_class("detail_pic"):
            detail_images.extend(image_urls(node))
    shipping_names = [n.text() for n in nodes if "ST_selectValueSingle_" in n.attrs.get("class", "") and "模板" in n.text()]
    buttons = [n.text() for n in nodes if n.tag == "button"]
    return {"schema": "merchant-dom-evidence/v1", "source_kind": "user_supplied_html",
            "page_mode": "existing_product_edit" if ids else ("new_product_form" if title is not None else "category_selection"),
            "goods_id": next(iter(ids), None), "title": title, "category_path": category,
            "category_id": None, "dimensions": dimensions, "skus": rows,
            "sku_coverage": coverage(dimensions, rows), "unresolved_rendered_rows": unresolved,
            "main_images": list(dict.fromkeys(main_images)) or None,
            "detail_images": list(dict.fromkeys(detail_images)) or None,
            "attributes": attributes, "checked_options": checked,
            "shipping_template_names": list(dict.fromkeys(shipping_names)), "shipping_template_id": None,
            "has_save_draft_button": "保存草稿" in buttons,
            "form_controls": form_controls(nodes),
            "live_validated": False, "submission_allowed": False,
            "missing": ["category_id", "shipping_template_id"] + ([] if coverage(dimensions, rows)["complete"] else ["complete_sku_table"])}


def inspect_file(path, output_root):
    raw = Path(path).read_bytes()
    if len(raw) > 20 * 1024 * 1024:
        raise ToolError("HTML_TOO_LARGE", "页面样本超过20MiB。")
    result = read_snapshot(raw.decode("utf-8-sig"))
    sha = hashlib.sha256(raw).hexdigest()
    result.update(source_sha256=sha, inspected_at=now())
    destination = Path(output_root) / "dom-samples" / (sha + ".json")
    write_json(destination, result)
    return {"status": "offline_sample_inspected", "result_path": str(destination.resolve()),
            "goods_id": result["goods_id"], "page_mode": result["page_mode"],
            "dimension_counts": {k: len(v) for k, v in result["dimensions"].items()},
            "sku_coverage": result["sku_coverage"], "missing": result["missing"],
            "live_validated": False, "submission_allowed": False}
