"""User-run new-product form filling. This module never saves or publishes.

Source data and assets are read from the local database. No first-product HTML
values are copied into another product and no missing business values invented.
"""
from __future__ import annotations

import hashlib
import copy
import itertools
import json
import re
import sqlite3
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError

from .assets import image_extension
from .core import ToolError, now
from .merchant_upload import choose_local_files, confirm_image_picker
from .merchant_review import fill_review_settings
from .merchant_spec_images import fill_spec_images
from .ui_guard import ui_operation, ui_transaction
from .product_images import clean_main_gallery


BODY = '[data-testid="beast-core-table-middle-tbody"]'
SCROLLER = '[data-testid="beast-core-table-middle-body"] > div'
FORBIDDEN_ACTIONS = {"保存草稿", "提交", "提交并上架", "发布", "确认发布"}


def key(specs):
    return tuple(sorted(specs.items()))


def prepare_product(root, goods_id, expected_store, *, edited=False, require_assets=True):
    """Build the entire fill plan read-only before changing any browser field."""
    root = Path(root).resolve()
    database = root / "products.sqlite3"
    if not database.is_file():
        raise ToolError("FILL_SOURCE_MISSING", "没有本机商品数据库，请先采集商品。")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT source_json,edited_json FROM products WHERE goods_id=?", (goods_id,)).fetchone()
        rights = db.execute("SELECT store_name FROM rights WHERE goods_id=?", (goods_id,)).fetchone()
        assets = {a["url"]: dict(a) for a in db.execute("SELECT * FROM assets WHERE goods_id=?", (goods_id,))}
    if row is None:
        raise ToolError("FILL_SOURCE_MISSING", "这条商品还没采集到本机。")
    if rights is None or rights["store_name"] != expected_store:
        raise ToolError("FILL_RIGHTS_MISSING", "本机素材授权记录不属于当前目标店铺。")
    product = json.loads((row["edited_json"] if edited else None) or row["source_json"])
    # Also handle captures made before the collection filter was added.
    # This changes only the fill plan; the saved original source stays intact.
    clean_main_gallery(product)
    if str(product.get("category_id")) != "3045":
        raise ToolError("FILL_CATEGORY_MISMATCH", "该脚本目前只填写已确认的手机保护套/壳类目3045。")
    if not product.get("title") or not product.get("skus"):
        raise ToolError("FILL_SOURCE_MISSING", "真实标题或SKU缺失。")
    title_units = len(product["title"].encode("utf-16-le")) // 2
    if title_units > 60:
        raise ToolError("FILL_TITLE_LENGTH", "原始标题超过页面输入框maxlength=60，没有自动截断。")
    rows = product["skus"]
    names = list(rows[0].get("specs", {}))
    if any(name in FORBIDDEN_ACTIONS for name in names):
        raise ToolError("FILL_SPEC_NAME_INVALID", "来源规格名称与页面提交动作冲突，停止填写。")
    # An image-varying dimension precedes the phone model; keep the source names.
    names.sort(key=lambda name: name == "型号")
    if not 1 <= len(names) <= 2:
        raise ToolError("FILL_SPEC_DIMENSIONS", "页面只支持1至2个规格维度。")
    dimensions = {name: [] for name in names}
    unique = set()
    for sku in rows:
        if set(sku.get("specs", {})) != set(names) or any(not isinstance(v, str) or not v.strip() for v in sku["specs"].values()):
            raise ToolError("FILL_SPEC_MISSING", "SKU规格维度或名称不完整。")
        sku_key = key(sku["specs"])
        if sku_key in unique:
            raise ToolError("FILL_SKU_DUPLICATE", "来源存在重复规格组合。")
        unique.add(sku_key)
        for name, value in sku["specs"].items():
            if value not in dimensions[name]:
                dimensions[name].append(value)
        for field in ("group_price_cents", "single_price_cents", "stock"):
            if type(sku.get(field)) is not int or sku[field] < (0 if field == "stock" else 1):
                raise ToolError("FILL_SKU_VALUES", "SKU必须有真实拼单价、单买价和非负库存。")
        if not sku.get("image_url"):
            raise ToolError("FILL_SKU_IMAGE", "来源SKU图片缺失。")
    cartesian = {key(dict(zip(names, values))) for values in itertools.product(*dimensions.values())}
    if unique != cartesian:
        raise ToolError("FILL_SKU_MATRIX", "来源不是完整规格组合，不能让页面生成多余SKU。")
    main_urls = list(dict.fromkeys(product.get("main_images") or []))
    detail_urls = list(dict.fromkeys(product.get("detail_images") or []))
    if not main_urls:
        raise ToolError("FILL_IMAGES_MISSING", "没有采集到商品主图，请重新采集后再试。")
    if len(main_urls) > 10:
        raise ToolError("FILL_IMAGES_MISSING", f"当前有{len(main_urls)}张商品主图，最多允许10张；请先选择保留的主图。")
    if not detail_urls:
        raise ToolError("FILL_IMAGES_MISSING", "没有采集到商品详情图，请补齐详情图后再试。")
    files = {}
    missing_assets = []
    urls = list(dict.fromkeys(main_urls + detail_urls + [s["image_url"] for s in rows]))
    for url in urls:
        asset = assets.get(url)
        path = Path(asset["path"]) if asset else None
        if path is None or not path.is_file():
            if not require_assets:
                missing_assets.append(url)
                continue
            raise ToolError("FILL_ASSET_MISSING", "所需图片尚未下载，请先补齐本机图片。")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != asset["sha256"]:
            if not require_assets:
                missing_assets.append(url)
                continue
            raise ToolError("FILL_ASSET_CHANGED", "本机图片内容和采集记录不一致。")
        if image_extension(data) not in (".jpg", ".png") or len(data) > 3 * 1024 * 1024:
            raise ToolError("FILL_ASSET_FORMAT", "图片必须是页面支持的JPEG/PNG且不超过3MiB，没有自动转图或压缩。")
        files[url] = str(path.resolve())
    return {"goods_id": str(goods_id), "expected_store": expected_store, "product": product,
            "dimensions": dimensions, "files": files, "main_urls": main_urls, "detail_urls": detail_urls,
            "missing_asset_urls": missing_assets}


def unique(locator, description):
    if locator.count() != 1:
        raise ToolError("FILL_CONTROL_AMBIGUOUS", f"{description}控件不唯一或不存在，停止填写。")
    return locator


def wait_until(page, predicate, message, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        page.wait_for_timeout(150)
    raise ToolError("FILL_WAIT_FAILED", message)


def form_item(page, name):
    root = unique(page.locator("#goods_create"), "商品表单")
    # `has` is evaluated relative to each form item, so its selector must not
    # include the outer #goods_create prefix a second time.
    label = page.locator('label[class*="Form_itemLabelContent_"]').filter(has_text=re.compile(r"^\s*\*?\s*(?:重要\s*)?" + re.escape(name) + r"\s*$"))
    return unique(root.locator('[class*="Form_item_"]:visible').filter(has=label), name)


def upload_images(page, prepared, kind, progress=None, timeout_seconds=60):
    from .upload_diagnostics import UploadTrace
    with UploadTrace(page) as trace:
        try:
            return _upload_images(page, prepared, kind, progress, timeout_seconds)
        except Exception as error:
            try:
                report=trace.save(prepared,kind,error)
                failures=report['network_failures']
                error.retryable_upload=(any(e.get('failed') or e.get('http_status') in {500,502,503,504} for e in failures)
                                        and not any(e.get('http_status') in {401,403,429} for e in failures))
                print(f"{kind}上传已停止，记录{len(report['network_failures'])}条失败请求；未自动重新上传。",flush=True)
            except (OSError, KeyError):
                pass
            raise


def _upload_images(page, prepared, kind, progress=None, timeout_seconds=60):
    main = kind == "main"
    marker = "carousel_img_localfile_upload" if main else "detail_img_localfile_upload"
    urls = prepared["main_urls" if main else "detail_urls"]
    section = form_item(page, "商品轮播图") if main else unique(page.locator("#goods_create #detail_pic:visible"), "详情图")
    section.scroll_into_view_if_needed()
    preview = section.locator('[class*="MaterialModalButton_v2_imageBox__"]:visible' if main else 'img[data-tracking-click-viewid="el_preview_business_details"]:visible')
    if preview.count():
        raise ToolError("FILL_FORM_NOT_EMPTY", "页面已经有商品图片，停止追加以免重复上传。请从空白新建页测试。")
    initial_counter = re.search(r"已上传\s*(\d+)\s*/\s*(\d+)", section.inner_text())
    if initial_counter and int(initial_counter.group(1)):
        raise ToolError("FILL_FORM_NOT_EMPTY", "页面已上传计数不为0，停止追加图片以免重复。")
    # The detail area has two separate workflows. Use only the supplied quick
    # editor; never pick a file input from the advanced decoration editor.
    area = section if main else unique(section.locator('[class*="quick_decoration_v2_operateContainer__"]:visible'), "详情快捷编辑区")
    control = unique(area.locator(f'input[type="file"][data-tracking-click-viewid="{marker}"]'), "主图上传" if main else "详情图上传")
    label = "主图" if main else "详情图"
    info = {"kind": kind, "state": "selecting_files", "expected_count": len(urls),
            "selected_file_count": 0, "preview_count": 0, "page_uploaded_count": None,
            "visible_preview_required": True}
    if progress:
        progress(dict(info))
    print(f"{label}：正在选择{len(urls)}个本机图片文件。", flush=True)
    paths = [prepared["files"][url] for url in urls]

    def chooser_progress(changes):
        info.update(changes)
        if progress:
            progress(dict(info))

    info.update(choose_local_files(page, area, control, marker, paths, notify=chooser_progress))
    info["state"] = "waiting_for_upload"
    started = time.monotonic()
    deadline = started + timeout_seconds
    next_log = started
    next_progress = started
    ready_since = None
    picker_state = {}
    last_picker_wait = None
    while time.monotonic() < deadline:
        picker = confirm_image_picker(page, paths, picker_state)
        info["image_picker"] = picker
        if picker.get("waiting") and picker["waiting"] != last_picker_wait:
            print(f"{label}图片窗口：{picker['waiting']}", flush=True)
            last_picker_wait = picker["waiting"]
        text = section.inner_text()
        counter = re.search(r"已上传\s*(\d+)\s*/\s*(\d+)", text)
        info.update(preview_count=preview.count(),
                    page_uploaded_count=int(counter.group(1)) if counter else None,
                    page_capacity=int(counter.group(2)) if counter else None,
                    elapsed_seconds=int(time.monotonic() - started), page_hint=text[-1600:])
        if progress and time.monotonic() >= next_progress:
            progress(dict(info))
            next_progress = time.monotonic() + 1
        if re.search(r"上传失败|不支持的图片格式|图片格式不支持|图片上传出错", text):
            raise ToolError("FILL_UPLOAD_REJECTED", f"{label}上传失败。页面提示：{text[-500:]}")
        decoration_error = page.get_by_text("装修内容不能为空", exact=True)
        if any(decoration_error.nth(i).is_visible() for i in range(decoration_error.count())):
            info["state"] = "detail_editor_empty"
            info["page_error"] = "装修内容不能为空"
            if progress:
                progress(dict(info))
            raise ToolError("FILL_DETAIL_EMPTY", "页面提示“装修内容不能为空”，详情编辑器没有接受图文内容；已停止，需要核对当前详情编辑器结构。")
        # A transient count without visible thumbnails was observed in the
        # user's failed run. Require both, stable over a short interval.
        ready = (not picker["present"] and info["preview_count"] == len(urls)
                 and (not counter or info["page_uploaded_count"] == len(urls)))
        ready_since = (ready_since if ready_since is not None else time.monotonic()) if ready else None
        if ready_since is not None and time.monotonic() - ready_since >= 1:
            info["state"] = "previews_ready"
            if progress:
                progress(dict(info))
            print(f"{label}：页面已显示{len(urls)}张。", flush=True)
            return {**info, "remote_image_content_verified": False}
        if time.monotonic() >= next_log:
            print(f"{label}上传等待中：预览{info['preview_count']}/{len(urls)}，页面已上传数{info['page_uploaded_count']}，已等{info['elapsed_seconds']}秒。", flush=True)
            next_log = time.monotonic() + 5
        page.wait_for_timeout(150)
    raise ToolError("FILL_UPLOAD_TIMEOUT", f"{label}上传等待超时：预览{info['preview_count']}/{len(urls)}，页面已上传数{info['page_uploaded_count']}。请查看 data/merchant-step1/run.log 和结果文件；本次不会再次上传或保存。")


@ui_operation
def click_spec_control(page, target):
    """One native pointer click on a checked spec control, without a RAF gate.

    The pinned element must remain visible, enabled and hit-testable. Re-read
    after hover, keep the focus transaction, and never click through an overlay.
    Used only for the already matched spec selector/option, never save buttons.
    """
    handle = unique(target, '规格选择控件').element_handle(timeout=3000)
    if handle is None:
        raise ToolError('FILL_SPEC_CONTROL_CHANGED', '规格选择控件已变化，停止点击。')
    try:
        handle.evaluate("el=>el.scrollIntoView({behavior:'instant',block:'center',inline:'nearest'})")
        deadline = time.monotonic()+3
        while time.monotonic()<deadline:
            state = handle.evaluate('''el=>{
              const r=el.getBoundingClientRect(),s=getComputedStyle(el),x=r.x+r.width/2,y=r.y+r.height/2;
              const hit=document.elementFromPoint(x,y);
              return {connected:el.isConnected,disabled:el.disabled||el.getAttribute('aria-disabled')==='true',
                visible:r.width>0&&r.height>0&&s.visibility==='visible'&&s.display!=='none',
                clear:!!hit&&(hit===el||el.contains(hit)),x,y};
            }''')
            if not state['connected']:
                raise ToolError('FILL_SPEC_CONTROL_CHANGED', '规格选择控件刷新，尚未点击。')
            if state['disabled']:
                raise ToolError('FILL_SPEC_CONTROL_DISABLED', '规格选择控件被禁用，尚未点击。')
            if state['visible'] and state['clear']:
                page.mouse.move(state['x'],state['y'])
                point = handle.evaluate('''el=>{
                  if(!el.isConnected)return null;
                  const r=el.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
                  const hit=document.elementFromPoint(x,y);
                  return hit&&(hit===el||el.contains(hit))?{x,y}:null;
                }''')
                if point:
                    page.mouse.click(point['x'],point['y'])
                    return
            page.wait_for_timeout(75)
        raise ToolError('FILL_SPEC_CONTROL_COVERED', '规格选择控件仍不可见或被遮挡，尚未点击。')
    finally:
        handle.dispose()


@ui_operation
def select_spec_type(page, field, name, *, allow_text_fallback=True):
    if name in FORBIDDEN_ACTIONS:
        raise ToolError("FILL_SPEC_NAME_INVALID", "提交动作不能作为规格下拉选项。")
    if field.input_value() == name:
        return
    click_spec_control(page, field)
    exact = re.compile(r"^\s*" + re.escape(name) + r"\s*$")
    candidates = [page.get_by_role("option", name=name, exact=True),
                  page.locator('[data-testid="beast-core-select-option"]:visible').filter(has_text=exact)]
    if allow_text_fallback:
        candidates.append(page.get_by_text(name, exact=True))
    deadline = time.monotonic() + (8 if allow_text_fallback else 4)
    chosen = None
    while time.monotonic() < deadline:
        for option in candidates:
            visible = [option.nth(i) for i in range(option.count()) if option.nth(i).is_visible()]
            if len(visible) == 1:
                chosen = visible[0]
                break
        if chosen is not None:
            break
        page.wait_for_timeout(150)
    if chosen is None:
        raise ToolError("FILL_SPEC_OPTION_MISSING", f"规格下拉框中没有找到唯一的“{name}”选项，没有改用其他规格名称。")
    if chosen.locator("xpath=ancestor-or-self::button").count():
        raise ToolError("FILL_SPEC_OPTION_UNVERIFIED", "找到的规格名称位于按钮中，不能当作下拉选项点击。")
    click_spec_control(page, chosen)
    wait_until(page, lambda: field.input_value() == name, f"规格类型“{name}”未选中。")


def verify_filled_images(page, prepared):
    """Check the product form again after the detail upload, not a popup."""
    result = {}
    for kind, urls in (("main", prepared["main_urls"]), ("detail", prepared["detail_urls"])):
        section = form_item(page, "商品轮播图") if kind == "main" else unique(page.locator("#goods_create #detail_pic:visible"), "详情图")
        selector = '[class*="MaterialModalButton_v2_imageBox__"]:visible' if kind == "main" else 'img[data-tracking-click-viewid="el_preview_business_details"]:visible'
        count = section.locator(selector).count()
        counter = re.search(r"已上传\s*(\d+)\s*/\s*(\d+)", section.inner_text())
        if count != len(urls) or (counter and int(counter.group(1)) != len(urls)):
            raise ToolError("FILL_IMAGE_FIELDS_RESET", f"{kind}图片在商品表单上没有保留预期数量，未将本轮填写报告为成功。")
        result[kind] = count
    return result


@ui_operation
def fill_spec_value(page, options, index, value, expected):
    """Write one owned spec slot atomically; never append a retry as a new SKU."""
    def retained(seconds):
        deadline = time.monotonic() + 3
        ready_since = None
        while time.monotonic() < deadline:
            observed = options.evaluate_all("els=>els.map(el=>el.value)")
            if [v for v in observed if v] == expected:
                ready_since = ready_since or time.monotonic()
                if time.monotonic() - ready_since >= seconds:
                    return True
            else:
                ready_since = None
            page.wait_for_timeout(50)
        return False

    for attempt in range(3):
        observed = options.evaluate_all("els=>els.map(el=>el.value)")
        # This slot was empty when allocated. Replacement is allowed only in
        # that same slot, with all earlier values intact and no later values.
        if (index >= len(observed) or observed[:index] != expected[:-1]
                or any(observed[index+1:])):
            raise ToolError("FILL_SPEC_CONFLICT", "规格框的位置或前后内容已变化，停止局部修正，未追加新规格。")
        options.nth(index).fill(value, timeout=5000)
        if retained(.5):
            options.nth(index).press("Tab", timeout=3000)
            # A visible DOM value can precede the component's delayed blur
            # commit. Keep ownership until it has survived that commit before
            # another worker takes focus or the next slot is allocated.
            if retained(1.0):
                return
        if attempt < 2:
            print(f"规格值“{value}”未完整保留，正在原输入框修正（{attempt+1}/2），不新增规格。", flush=True)
    actual = options.evaluate_all("els=>els.map(el=>el.value)")
    raise ToolError("FILL_SPEC_COMMIT_REJECTED", f"规格值“{value}”整段填写后仍未保留；页面现有{actual}。")


@ui_operation
def add_spec_type(page, spec, index):
    """Activate this one native add button, then require its new row.

    Keyboard activation does not wait for a stable pointer rectangle. It stays
    attached to the checked button even if the form's layout moves.
    """
    button = unique(spec.get_by_role("button", name=re.compile(r"^添加规格类型")), "添加规格类型")
    handle = button.element_handle(timeout=3000)
    if handle is None:
        raise ToolError("FILL_SPEC_ADD_UNAVAILABLE", "未找到添加规格类型按钮。")
    try:
        state = handle.evaluate(r'''el=>{
          el.scrollIntoView({behavior:'instant',block:'center',inline:'nearest'});
          const r=el.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
          const hit=document.elementFromPoint(x,y);
          return {native:el.tagName==='BUTTON'&&el.type==='button',
            text:(el.innerText||'').trim(),disabled:el.disabled||el.getAttribute('aria-disabled')==='true',
            visible:el.isConnected&&r.width>0&&r.height>0&&getComputedStyle(el).visibility!=='hidden',
            clear:!!hit&&(hit===el||el.contains(hit)),visibility:document.visibilityState};
        }''')
        if (not state['native'] or not re.fullmatch(r"添加规格类型\s*(?:[（(]\s*[01]\s*/\s*2\s*[)）])?", state['text'])
                or state['disabled'] or not state['visible'] or not state['clear']):
            raise ToolError("FILL_SPEC_ADD_UNAVAILABLE", f"添加规格类型按钮被遮挡、不可用或状态不符，未触发；页面状态：{state['visibility']}。")
        handle.press("Space", timeout=3000)
    except PlaywrightTimeoutError:
        raise ToolError("FILL_SPEC_ADD_TIMEOUT", "触发添加规格类型按钮超时，未再次触发。") from None
    finally:
        handle.dispose()
    field = spec.locator(f'input[placeholder="规格类型{index}"]')
    try:
        field.wait_for(state="visible", timeout=5000)
    except PlaywrightTimeoutError:
        raise ToolError("FILL_SPEC_ADD_NOT_CONFIRMED", "已触发一次添加规格类型，但没有确认到新规格行，停止重复添加。") from None
    return field


def build_specs(page, dimensions, progress=None):
    spec = unique(page.locator(".goods-spec"), "商品规格区")
    if spec.locator(".goods-spec-row").count():
        raise ToolError("FILL_FORM_NOT_EMPTY", "页面已有规格，停止添加以免重复。请从空白新建页测试。")
    for index, (name, values) in enumerate(dimensions.items(), 1):
        print(f"添加规格：{name}，{len(values)}个选项。", flush=True)
        field = add_spec_type(page, spec, index)
        select_spec_type(page, unique(field, "规格类型"), name)
        block = unique(spec.locator(".goods-spec-row").filter(
            has=page.locator(f'input[placeholder="规格类型{index}"]')
        ), "规格行")
        options = block.locator('input[placeholder="请输入规格名称"]')
        if any(options.evaluate_all("els=>els.map(el=>el.value)")):
            raise ToolError("FILL_SPEC_NOT_EMPTY", f"选择“{name}”后已有规格值，未覆盖或追加。")
        for filled_count, value in enumerate(values, 1):
            wait_until(page, lambda: any(v == "" for v in options.evaluate_all("els=>els.map(el=>el.value)")), f"“{name}”没有出现可填写的新规格名称框。")
            observed = options.evaluate_all("els=>els.map(el=>el.value)")
            empty_index = observed.index("")
            fill_spec_value(page, options, empty_index, value, values[:filled_count])
            if progress:
                progress({"name": name, "filled_count": filled_count, "expected_count": len(values)})
            if filled_count == 1 or filled_count % 5 == 0 or filled_count == len(values):
                print(f"规格{name}：已填写{filled_count}/{len(values)}个选项。", flush=True)
        actual = [v for v in options.evaluate_all("els=>els.map(el=>el.value)") if v]
        if actual != values:
            raise ToolError("FILL_SPEC_READBACK", f"“{name}”填写后的选项与原始商品不一致。")


# Read-only table inspection. Resolve rowspan cells within the rendered window;
# an unresolved virtual row stays unresolved instead of guessing a SKU by index.
SKU_WINDOW = r'''(body, dimensions) => {
  const table=body.closest('table');
  let head=table && table.querySelector('thead');
  if (!head) head=document.querySelector('[data-testid="beast-core-table-middle-thead"]');
  const headers=head ? Array.from(head.querySelectorAll('th')).map(el=>el.innerText.trim().replace(/^\*\s*/,'')) : [];
  const rows=[], spans=new Map();
  Array.from(body.children).filter(el=>el.tagName==='TR').forEach((tr,rowIndex)=>{
    const cells=Array.from(tr.children).filter(el=>el.tagName==='TD'), mapped=new Map();
    for (const [column,entry] of Array.from(spans)) {
      mapped.set(column,entry);
      entry.remaining-=1;
      if (entry.remaining<=0) spans.delete(column);
    }
    let column=0;
    cells.forEach((cell,cellIndex)=>{
      while(mapped.has(column)) column++;
      const entry={cell,cellIndex,rowIndex,remaining:Number(cell.getAttribute('rowspan')||1)-1};
      mapped.set(column,entry);
      if(entry.remaining>0) spans.set(column,entry);
      column++;
    });
    if(mapped.size!==headers.length) return;
    const specs={}, controls={};
    for(const name of dimensions) {
      const entry=mapped.get(headers.indexOf(name));
      if(!entry) return;
      specs[name]=entry.cell.innerText.trim();
    }
    for(const [name,header] of [['stock',headers.includes('改后库存')?'改后库存':'库存'],['group_price_cents','拼单价(元)'],['single_price_cents','单买价(元)']]) {
      const entry=mapped.get(headers.indexOf(header));
      if(!entry || entry.rowIndex!==rowIndex) return;
      const inputs=entry.cell.querySelectorAll('input[type="text"],input[type="number"]');
      if(inputs.length!==1) return;
      controls[name]={cell_index:entry.cellIndex,value:inputs[0].value};
    }
    rows.push({row_index:rowIndex,specs,controls});
  });
  return {headers,rows};
}'''


SKU_INPUT_IDENTITY = r'''(el, expected) => {
  const body=el.closest('tbody'), tr=el.closest('tr');
  if(!el.isConnected || !body || !tr)return false;
  const snapshot=(''' + SKU_WINDOW + r''')(body, Object.keys(expected.specs));
  const index=Array.from(body.children).filter(node=>node.tagName==='TR').indexOf(tr);
  const row=snapshot.rows.find(row=>row.row_index===index);
  if(!row || !Object.keys(expected.specs).every(name=>row.specs[name]===expected.specs[name]))return false;
  const control=row.controls[expected.field];
  return !!control && tr.children[control.cell_index]===el.closest('td');
}'''


def fill_sku_table(page, prepared, progress=None, *, verify_only=False):
    body = unique(page.locator(BODY), "SKU表格")
    desired = {key(row["specs"]): row for row in prepared["product"]["skus"]}
    dimensions = list(prepared["dimensions"])
    scrolls = page.locator(SCROLLER)
    if scrolls.count() > 1:
        raise ToolError("FILL_SKU_SCROLL", "SKU表格滚动容器不唯一。")
    scroll = scrolls if scrolls.count() == 1 else None
    original_top = scroll.evaluate("el=>el.scrollTop") if scroll else None
    filled, verified = set(), set()
    started=time.monotonic(); local_retries=0; native_writes=0; snapshots=0

    def notify(checking):
        count = len(verified if checking else filled)
        if count == 1 or count % 10 == 0 or count == len(desired):
            print(f"SKU{'回读核对' if checking else '填写'}：{count}/{len(desired)}条。", flush=True)
            if progress:
                progress({"filled_count": len(filled), "readback_count": len(verified),
                          "expected_count": len(desired), "phase": "readback" if checking else "fill",
                          "elapsed_seconds":round(time.monotonic()-started,2), "local_retries":local_retries,
                          "native_writes":native_writes,"table_reads":snapshots})

    def settle():
        page.wait_for_timeout(25)

    def move(top):
        scroll.evaluate("(el,top)=>{el.scrollTop=top;el.dispatchEvent(new Event('scroll',{bubbles:true}));}", top)
        settle()

    def matching(row):
        sku_key = key(row["specs"])
        if sku_key not in desired:
            raise ToolError("FILL_SKU_UNEXPECTED", "页面出现来源中没有的SKU组合，已停止。")
        return sku_key, desired[sku_key]

    def same_number(actual, name, target):
        try:
            number = Decimal(actual)
            return number == (Decimal(target) if name == "stock" else Decimal(target) / 100)
        except ArithmeticError:
            return False

    def read_window():
        nonlocal snapshots
        snapshots+=1
        return body.evaluate(SKU_WINDOW,dimensions)

    def current_row(sku_key, window_top):
        row = next((row for row in read_window()["rows"]
                    if key(row["specs"]) == sku_key), None)
        if row is None and scroll:
            move(window_top)
            row = next((row for row in read_window()["rows"]
                        if key(row["specs"]) == sku_key), None)
        if row is None:
            raise ToolError("FILL_SKU_CHANGED", "表格刷新后没有找到当前颜色和型号组合，已停止，不按旧行号填写。")
        return row

    def row_control(row, name):
        return body.locator(":scope > tr").nth(row["row_index"]).locator(":scope > td").nth(
            row["controls"][name]["cell_index"]).locator('input[type="text"],input[type="number"]')

    def checked_control(row,name):
        control=row_control(row,name)
        if control.count()==0:raise ToolError('FILL_SKU_CHANGED','当前SKU控件正在刷新，等待重新定位。')
        return unique(control,'SKU数值')

    try:
        for checking in ((True,) if verify_only else (False, True)):
            if scroll:
                move(0)
            for _ in range(500):
                window_top = scroll.evaluate("el=>el.scrollTop") if scroll else None
                snapshot = read_window()
                for observed in snapshot["rows"]:
                    sku_key, target = matching(observed)
                    if checking:
                        if not all(same_number(c["value"], name, target[name]) for name, c in observed["controls"].items()):
                            raise ToolError("FILL_SKU_READBACK", "SKU价格或库存回读与原始商品不一致。")
                        if sku_key not in verified:
                            verified.add(sku_key)
                            notify(True)
                        continue
                    if sku_key in filled:
                        continue
                    for attempt in range(3):
                        try:
                            with ui_transaction(page):
                                current=current_row(sku_key,window_top)
                                checked_control(current,'stock').evaluate(
                                    "el=>el.scrollIntoView({behavior:'instant',block:'center',inline:'nearest'})",timeout=1500)
                                settle()
                                current=current_row(sku_key,window_top)
                                for name in ('stock','group_price_cents','single_price_cents'):
                                    if same_number(current['controls'][name]['value'],name,target[name]):continue
                                    handle=checked_control(current,name).element_handle(timeout=1500)
                                    if handle is None:raise ToolError('FILL_SKU_CHANGED','当前SKU输入框刷新，等待重新定位。')
                                    try:
                                        if not handle.evaluate(SKU_INPUT_IDENTITY,{'specs':target['specs'],'field':name}):
                                            raise ToolError('FILL_SKU_CHANGED','当前输入框已不属于此SKU，未写入。')
                                        value=str(target[name]) if name=='stock' else format(Decimal(target[name])/100,'.2f')
                                        handle.fill(value,timeout=1500)
                                        native_writes+=1
                                        # Keyboard input belongs to the pinned page element.
                                        try:
                                            handle.press('Tab',timeout=1500)
                                        except PlaywrightError as error:
                                            if not re.search(r'not attached|detached',str(error),re.I):raise
                                            # Some controlled tables replace the entire
                                            # row on input. Never type into that old
                                            # handle again; prove the same SKU received
                                            # this value and rebind the next control.
                                            current=current_row(sku_key,window_top)
                                            if not same_number(current['controls'][name]['value'],name,target[name]):raise
                                    finally:handle.dispose()
                                deadline=time.monotonic()+1.5
                                while True:
                                    after=current_row(sku_key,window_top)
                                    if all(same_number(after['controls'][name]['value'],name,target[name])
                                           for name in ('stock','group_price_cents','single_price_cents')):break
                                    if time.monotonic()>=deadline:
                                        raise ToolError('FILL_SKU_READBACK','当前SKU数值未保留。')
                                    page.wait_for_timeout(50)
                            break
                        except (PlaywrightError,ToolError) as error:
                            transient=(error.code in {'FILL_SKU_CHANGED','FILL_SKU_READBACK'} if isinstance(error,ToolError)
                                       else isinstance(error,PlaywrightTimeoutError) or bool(re.search(r'not attached|detached',str(error),re.I)))
                            if not transient or page.is_closed() or attempt==2:
                                raise
                            local_retries+=1
                            if progress:progress({'filled_count':len(filled),'readback_count':len(verified),
                                'expected_count':len(desired),'phase':'relocating','local_retries':local_retries,
                                'elapsed_seconds':round(time.monotonic()-started,2),'message':'表格刷新，按规格重新定位当前SKU。'})
                            if scroll:move(window_top)
                            page.wait_for_timeout(75)
                    filled.add(sku_key)
                    notify(False)
                done = verified if checking else filled
                if len(done) == len(desired):
                    break
                if not scroll:
                    break
                # Focus/Tab can scroll the table while editing overscan rows.
                # Advance from the scanned window, so those jumps skip no SKUs.
                move(window_top)
                position = scroll.evaluate("el=>({top:el.scrollTop,height:el.clientHeight,total:el.scrollHeight})")
                if position["top"] + position["height"] >= position["total"] - 1:
                    break
                move(min(position["top"] + max(1, int(position["height"] * .5)), position["total"] - position["height"]))
            if len(done) != len(desired):
                raise ToolError("FILL_SKU_INCOMPLETE", f"SKU{'回读' if checking else '填写'}只确认了{len(done)}/{len(desired)}行；其余行未猜测匹配，已停止。")
        return {"filled_count": len(filled), "readback_count": len(verified), "expected_count": len(desired)}
    finally:
        if scroll:
            move(original_top)


def fill_product(page, prepared, progress=None, *, images_only=False, image_limit=None):
    if image_limit is not None:
        if not images_only or type(image_limit) is not int or not 1 <= image_limit <= 10:
            raise ToolError("FILL_IMAGE_PROBE_LIMIT", "限制图片数量仅允许用于1至10张的图片测试。")
        prepared = copy.deepcopy(prepared)
        prepared["main_urls"] = prepared["main_urls"][:image_limit]
        prepared["detail_urls"] = prepared["detail_urls"][:image_limit]
    report = {"status": "filling", "goods_id": prepared["goods_id"], "completed": {},
              "pending": ["商品类目属性需要实际来源值或用户确认", "商品参考价未提供，保持未填", "运费模板及发货设置保持页面原值，尚未核验"],
              "draft_saved": False, "publish_clicked": False, "checked_at": now()}
    operation_started=time.monotonic();stage_started=operation_started
    report['stage_seconds']={}

    def timing():
        report['elapsed_seconds']=round(time.monotonic()-operation_started,1)
        report['stage_elapsed_seconds']=round(time.monotonic()-stage_started,1)

    def stage(name, result):
        report["completed"][name] = result
        report["updated_at"] = now()
        if progress:
            progress(report)

    def begin(name, message):
        nonlocal stage_started
        if report.get('current_stage'):
            report['stage_seconds'][report['current_stage']]=round(time.monotonic()-stage_started,1)
        stage_started=time.monotonic()
        report["current_stage"] = name
        timing()
        report["updated_at"] = now()
        print(message, flush=True)
        if progress:
            progress(report)

    def upload_progress(info):
        timing()
        report["current_upload"] = info
        report["updated_at"] = now()
        if progress:
            progress(report)

    def field_progress(field):
        def update(info):
            timing()
            report[field] = info
            report["updated_at"] = now()
            if progress:
                progress(report)
        return update

    try:
        begin("check_blank_form", "检查目标店铺和空白商品表单。")
        parts = urlsplit(page.url)
        if parts.scheme != "https" or parts.hostname != "mms.pinduoduo.com":
            raise ToolError("FILL_PAGE_REQUIRED", "没有停在真实商家新建商品页。")
        if page.locator(".goods-id-wrap").count():
            raise ToolError("FILL_EXISTING_PRODUCT", "这是已有商品编辑页，停止填写。")
        store = page.get_by_text(prepared["expected_store"], exact=True)
        if not any(store.nth(i).is_visible() for i in range(store.count())):
            raise ToolError("FILL_STORE_MISMATCH", "页面未显示授权目标店铺名称，停止填写。")
        title = unique(page.locator('input[placeholder^="商品标题组成"]'), "商品标题")
        if title.input_value() or page.locator(".goods-spec-row").count():
            raise ToolError("FILL_FORM_NOT_EMPTY", "当前表单已填有标题或规格，停止覆盖。请从空白新建页测试。")
        # The supplied form explicitly asks to upload main images before title
        # entry. Wait for actual image acceptance before changing the title.
        begin("main_images", "4. 先上传原始主图，等待页面显示上传结果。")
        stage("main_images", upload_images(page, prepared, "main", progress=upload_progress))
        begin("title", "5. 主图显示后，填写原始商品标题。")
        title.fill(prepared["product"]["title"])
        title.blur()
        if title.input_value() != prepared["product"]["title"]:
            raise ToolError("FILL_TITLE_READBACK", "标题回读不一致。")
        stage("title", title.input_value())
        begin("detail_images", "6. 上传原始详情图。")
        stage("detail_images", upload_images(page, prepared, "detail", progress=upload_progress))
        stage("image_fields_readback", verify_filled_images(page, prepared))
        if images_only:
            if title.input_value() != prepared["product"]["title"]:
                raise ToolError("FILL_TITLE_RESET", "图片步骤后标题发生变化，未把本次填写报告为成功。")
            report.update(status="image_probe_filled_without_saving", current_stage="stopped_after_image_probe",
                          image_probe={"main_count": len(prepared["main_urls"]), "detail_count": len(prepared["detail_urls"])},
                          updated_at=now())
            report["pending"].append("本轮仅验证图片测试数量，未进行全量图片、规格和价格填写")
            if progress:
                progress(report)
            print("图片测试结束：主图、标题、详情预览已回读。本轮不继续规格和价格，不保存草稿或上架。", flush=True)
            return report
        begin("review_settings", "7. 填写已授权拟定的草稿属性、参考价和发货设置，记录待确认项。")
        review = fill_review_settings(page, prepared, form_item, select_spec_type)
        stage("review_settings", review)
        report["pending"] = list(review["pending"])
        begin("specifications", "8. 添加原始规格及选项。")
        build_specs(page, prepared["dimensions"], progress=field_progress("current_specification"))
        stage("specifications", {name: len(values) for name, values in prepared["dimensions"].items()})
        begin("sku_images", "9. 匹配规格图片控件。")
        images = fill_spec_images(page, prepared, progress=field_progress("current_sku_images"))
        stage("sku_images", images)
        if not images.get("preview_verified"):
            report["pending"].append(images["reason"])
        begin("skus", "10. 按规格组合填写拼单价、单买价和库存，并回读。")
        stage("skus", fill_sku_table(page, prepared, progress=field_progress("current_skus")))
        report["status"] = "known_fields_filled_without_saving"
        report['stage_seconds']['skus']=round(time.monotonic()-stage_started,1)
        timing()
        report["current_stage"] = "stopped_for_review"
        report["updated_at"] = now()
        print("已填写可确认的原始商品字段。停在页面，不保存草稿，不提交上架。", flush=True)
        for pending in report["pending"]:
            print("待确认：", pending, flush=True)
        if progress:
            progress(report)
        return report
    except Exception as error:
        timing()
        report["status"] = "fill_stopped_without_saving"
        report["error_code"] = getattr(error, "code", "FILL_ERROR")
        report["error_message"] = str(error)
        report["updated_at"] = now()
        if progress:
            progress(report)
        raise
