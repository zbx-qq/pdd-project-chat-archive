"""User-run image chooser interactions. No product save or publish actions.

Use the visible local-upload button to initialize the site's upload component.
An image-dialog confirmation is allowed only for the files selected in this run.
Unknown editors and crop dialogs are reported rather than clicked through.
"""
from __future__ import annotations

import re
import time
import json
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from .core import ToolError
from .ui_guard import ui_operation
from .diagnostics import diagnostic_folder


def _one_visible(locator, description):
    matches = [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]
    if len(matches) != 1:
        raise ToolError("FILL_UPLOAD_CONTROL", f"{description}没有唯一可见控件，已停止。")
    return matches[0]


def wait_upload_ready(page, timeout_seconds=20):
    """Wait for the site's own loading layer to leave; never remove it."""
    deadline = time.monotonic() + timeout_seconds
    clear_since = None
    announced = False
    while time.monotonic() < deadline:
        if page.locator(".init-loading:visible").count():
            clear_since = None
            if not announced:
                print("商品页还在加载，等待加载遮罩自行消失。", flush=True)
                announced = True
        else:
            clear_since = clear_since or time.monotonic()
            if time.monotonic() - clear_since >= 0.6:
                return
        page.wait_for_timeout(100)
    raise ToolError("FILL_FORM_LOADING", "商品页的加载遮罩一直未消失，尚未点击上传，请查看当前页面和运行日志。")


def upload_menu_diagnostics(page, area, button):
    """Record the actual upload component on user-run failure, not cookies."""
    folder = diagnostic_folder(Path(__file__).resolve().parent.parent / "data/merchant-step1")
    folder.mkdir(parents=True, exist_ok=True)
    try:
        controls = area.locator(
            '[class*="MaterialModalButton_v2_materialContainer__"],.uploadImgEnter,.uploadBtnText'
        ).evaluate_all("""els=>els.map(el=>{
          const r=el.getBoundingClientRect(), s=getComputedStyle(el);
          const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
          return {tag:el.tagName,className:el.className,text:el.innerText?.slice(0,160),
            display:s.display,visibility:s.visibility,pointerEvents:s.pointerEvents,
            rect:{x:r.x,y:r.y,width:r.width,height:r.height},
            centerHit:hit?{tag:hit.tagName,className:hit.className}:null};
        })""")
        info = {"controls": controls, "local_button_visible": button.is_visible(),
                "viewport": page.evaluate("""()=>({width:innerWidth,height:innerHeight,
                  focused:document.hasFocus(),devicePixelRatio,
                  visualViewport:window.visualViewport?{scale:visualViewport.scale,
                    offsetLeft:visualViewport.offsetLeft,offsetTop:visualViewport.offsetTop}:null,
                  hovered:Array.from(document.querySelectorAll(':hover')).map(el=>({tag:el.tagName,className:el.className}))})"""),
                "loading_mask_visible": bool(page.locator('.init-loading:visible').count())}
        (folder / "upload-menu.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        page.screenshot(path=str(folder / "upload-menu.png"), timeout=4000)
        print(f"上传入口现场已记录：{folder / 'upload-menu.json'}", flush=True)
    except (PlaywrightError, OSError) as error:
        print(f"记录上传入口现场失败：{error}", flush=True)


def upload_entry(area):
    # Hovering the text itself is unreliable: it stops accepting pointer events
    # or disappears as soon as the component switches to the expanded menu.
    # The material container can span the entire row. Its center can be blank
    # space, outside the small tile's mouse-enter/click handlers.
    entries = area.locator(".uploadImgEnter:not(.uploadImgEnterNew):visible")
    if entries.count() == 1:
        trigger = entries
    else:
        containers = area.locator('[class*="MaterialModalButton_v2_materialContainer__"]:visible')
        trigger = containers if containers.count() == 1 else _one_visible(
            area.locator(".uploadBtnText").filter(has_text=re.compile(r"^\s*上传图片\s*$")), "上传图片入口")
    return trigger


def exposed_point(target):
    """Read the visible tile's center; reject points covered by another element."""
    if target.count() != 1:
        return None
    return target.evaluate("""el=>{
      const r=el.getBoundingClientRect(),s=getComputedStyle(el);
      if(s.display==='none'||s.visibility!=='visible'||!r.width||!r.height)return null;
      const x=r.x+r.width/2,y=r.y+r.height/2;
      if(x<0||y<0||x>=innerWidth||y>=innerHeight)return null;
      const hit=document.elementFromPoint(x,y);
      return hit&&(hit===el||el.contains(hit))?{x,y}:null;
    }""")


def open_upload_menu(page, area, button):
    trigger = upload_entry(area)
    # Center the component so a fixed site header cannot cover its top edge.
    # Scrolling only; actual hover/click still uses Playwright actionability.
    trigger.evaluate("el=>el.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'})")
    try:
        # The tile can be replaced during mouse-enter. Resolve and hit-test it
        # before sending one normal mouse move, then observe the new menu.
        # No force click, synthetic DOM event, or hidden-input assignment.
        deadline = time.monotonic() + 3
        point = None
        while time.monotonic() < deadline:
            if button.is_visible() or image_dialog(page) is not None:
                return
            point = exposed_point(trigger)
            if point:
                break
            page.wait_for_timeout(100)
        if not point:
            raise ToolError("FILL_UPLOAD_ENTRY_COVERED", "上传方框中心仍被其他元素遮挡，未发送鼠标点击。")
        print("鼠标移入上传图片方框。", flush=True)
        page.mouse.move(point["x"], point["y"])
        try:
            deadline=time.monotonic()+1.5
            while not button.is_visible() and image_dialog(page) is None and time.monotonic()<deadline:
                page.wait_for_timeout(75)
            if not button.is_visible() and image_dialog(page) is None:
                raise PlaywrightTimeoutError('Upload menu not visible after hover')
        except PlaywrightTimeoutError:
            # Re-check the current tile before clicking; it may have moved or
            # been replaced. Never reuse coordinates for a different element.
            trigger = upload_entry(area)
            point = exposed_point(trigger)
            if not point:
                raise ToolError("FILL_UPLOAD_ENTRY_COVERED", "上传入口已经变化或被遮挡，未发送鼠标点击。")
            print("悬停后未展开，点击上传图片方框。", flush=True)
            page.mouse.click(point["x"], point["y"])
            deadline=time.monotonic()+3
            while not button.is_visible() and image_dialog(page) is None and time.monotonic()<deadline:
                page.wait_for_timeout(75)
            if not button.is_visible() and image_dialog(page) is None:
                raise ToolError('FILL_UPLOAD_MENU_BLOCKED','没有出现本地上传菜单或图片选择弹窗。')
    except (PlaywrightError, ToolError) as error:
        upload_menu_diagnostics(page, area, button)
        print(f"上传菜单操作记录：{str(error)[-2400:]}", flush=True)
        raise ToolError("FILL_UPLOAD_MENU_BLOCKED", "上传方框未能展开“本地上传”。尚未选择图片；已尝试记录截图和控件信息，请查看运行日志。") from error


def image_dialog(page):
    modals = page.locator('[data-testid="beast-core-modal-inner"]:visible')
    if not modals.count():
        modals = page.get_by_role("dialog")
    matches = []
    for index in range(modals.count()):
        modal = modals.nth(index)
        if not modal.is_visible():
            continue
        text = modal.inner_text()
        if re.search(r"图片裁剪|裁剪图片", text[:100]):
            raise ToolError("FILL_IMAGE_CROP_REQUIRED", "出现图片裁剪窗口；没有自动裁剪素材，需要确认该窗口的页面结构。")
        if re.search(r"图片空间|选择图片|图片选择|图片上传|上传图片", text):
            if re.search(r"保存并退出|添加组件|拖拽组件", text):
                raise ToolError("FILL_DETAIL_EDITOR_UNVERIFIED", "进入了商详装修组件编辑器，当前快捷上传流程不会点击编辑器保存按钮。")
            matches.append(modal)
    if len(matches) > 1:
        raise ToolError("FILL_IMAGE_DIALOG_AMBIGUOUS", "出现多个图片选择窗口，已停止确认。")
    return matches[0] if matches else None


@ui_operation
def choose_local_files(page, area, control, marker, paths, notify=None):
    """Click the real button first, then handle that page's native file chooser."""
    wait_upload_ready(page)
    if image_dialog(page) is not None:
        raise ToolError("FILL_IMAGE_DIALOG_ALREADY_OPEN", "开始上传前已有图片弹窗，请先返回空白商品表单再测试。")
    events = []

    def capture(chooser):
        events.append(chooser)

    def state(name):
        labels = {"opening_upload_menu": "展开上传图片菜单", "clicking_visible_local_upload": "点击可见的本地上传按钮",
                  "clicking_image_dialog_local_upload": "点击图片弹窗中的本地上传", "selecting_files_in_native_chooser": "已接收到文件选择器，选择本次图片"}
        print(labels[name] + "。", flush=True)
        if notify:
            notify({"chooser_stage": name})

    page.on("filechooser", capture)
    try:
        button = control.locator("xpath=ancestor::button[1]")
        if button.count() != 1 or button.inner_text().strip() != "本地上传":
            raise ToolError("FILL_UPLOAD_BUTTON_UNVERIFIED", "原生文件框没有对应的“本地上传”按钮，停止直接赋值。")
        if button.evaluate("el=>el.type") != "button":
            raise ToolError("FILL_UPLOAD_BUTTON_UNVERIFIED", "本地上传控件不是普通按钮，停止以避免触发表单提交。")
        if not button.is_visible():
            state("opening_upload_menu")
            open_upload_menu(page, area, button)
        clicked_root = False
        clicked_modal = False
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not events:
            dialog = image_dialog(page)
            if dialog is None and button.is_visible() and not clicked_root:
                state("clicking_visible_local_upload")
                button.click(timeout=10000)
                clicked_root = True
                continue
            if dialog is not None and not clicked_modal:
                state("clicking_image_dialog_local_upload")
                local = _one_visible(dialog.get_by_role("button", name="本地上传", exact=True), "图片弹窗本地上传")
                if local.evaluate("el=>el.type") != "button":
                    raise ToolError("FILL_UPLOAD_BUTTON_UNVERIFIED", "图片弹窗上传按钮可能提交表单，未点击。")
                local.click(timeout=10000)
                clicked_modal = True
                continue
            page.wait_for_timeout(100)
        if len(events) != 1:
            raise ToolError("FILL_FILE_CHOOSER_MISSING", "点击本地上传后未收到唯一文件选择器；没有退回隐藏文件框直接赋值。")
        chooser = events[0]
        if chooser.page is not page:
            raise ToolError("FILL_FILE_CHOOSER_PAGE", "文件选择器来自其他页面，未选择文件。")
        chooser_marker = chooser.element.get_attribute("data-tracking-click-viewid")
        if chooser_marker and chooser_marker != marker:
            raise ToolError("FILL_FILE_CHOOSER_TARGET", "文件选择器的上传目标与当前图片区域不一致。")
        if len(paths) > 1 and not chooser.is_multiple():
            raise ToolError("FILL_FILE_CHOOSER_SINGLE", "当前选择器只能选单张图片，未强行批量选择。")
        state("selecting_files_in_native_chooser")
        chooser.set_files(paths, timeout=20000)
        try:
            remaining = chooser.element.evaluate("el=>el.files.length")
        except PlaywrightError:
            remaining = None
        return {"file_selection_method": "visible_button_and_filechooser", "filechooser_used": True,
                "selected_file_count": len(paths), "native_file_count_after_change": remaining,
                "selected_file_names": [Path(path).name for path in paths]}
    finally:
        page.remove_listener("filechooser", capture)


@ui_operation
def confirm_image_picker(page, paths, state):
    """Confirm only a recognized picker containing exactly this run's files.

    No broad page-level 'confirm' lookup is used. A crop or a component editor
    is not this picker. Missing selection evidence leaves the dialog untouched.
    """
    dialog = image_dialog(page)
    if dialog is None:
        return {"present": False}
    text = dialog.inner_text()
    details = {"present": True, "dialog_hint": text[:1400]}
    if state.get("confirmation_clicked"):
        return {**details, "waiting": "已确认图片，等待弹窗关闭"}
    names = [Path(path).name for path in paths]
    attributes = dialog.locator("[title],[alt],[data-filename]").evaluate_all(
        "els=>els.flatMap(el=>['title','alt','data-filename'].map(name=>el.getAttribute(name)||''))"
    )
    evidence = "\n".join([text, *attributes])
    if not all(name in evidence for name in names):
        return {**details, "waiting": "尚未在图片窗口确认本次文件名，不选择其他素材"}
    selected = re.search(r"(?:已选择|已选中|已选|已勾选)\s*[:：]?\s*(\d+)", text)
    if not selected:
        return {**details, "waiting": "没有找到已选图片数量，未点击确认"}
    count = int(selected.group(1))
    if count > len(names):
        raise ToolError("FILL_IMAGE_SELECTION_EXTRA", "图片窗口还选中了其他素材，已停止确认。")
    # Prove which cards are selected even when the displayed count matches.
    # Uploaded filenames can coexist with unrelated, previously selected assets.
    requested = []
    for name in names:
        label = dialog.get_by_text(name, exact=True)
        if label.count() != 1:
            return {**details, "waiting": "文件卡片结构未确认，未自动勾选或确认"}
        card = label.locator('xpath=ancestor::*[count(.//input[@type="checkbox"])=1][1]')
        checkbox = card.locator('input[type="checkbox"]')
        if checkbox.count() != 1:
            return {**details, "waiting": "文件卡片没有唯一复选框，未自动勾选或确认"}
        requested.append(checkbox)
    checked = sum(checkbox.is_checked() for checkbox in requested)
    if count > checked:
        raise ToolError("FILL_IMAGE_SELECTION_EXTRA", "已选素材不全属于本次上传文件，已停止确认。")
    if checked < len(names):
        for checkbox in requested:
            if not checkbox.is_checked():
                if checkbox.is_visible():
                    checkbox.check()
                else:
                    _one_visible(checkbox.locator("xpath=ancestor::label[1]"), "图片卡片复选框").click()
        return {**details, "waiting": "已勾选本次文件，等待已选数量更新"}
    candidates = []
    for name in ("确认", "确定", "确认选择", "使用选中图片"):
        locator = dialog.get_by_role("button", name=name, exact=True)
        candidates.extend(locator.nth(i) for i in range(locator.count())
                          if locator.nth(i).is_visible() and locator.nth(i).is_enabled())
    if len(candidates) != 1:
        return {**details, "waiting": "图片窗口没有唯一可用确认按钮"}
    if candidates[0].evaluate("el=>el.type") != "button":
        raise ToolError("FILL_IMAGE_CONFIRM_UNVERIFIED", "图片确认按钮可能提交表单，未点击。")
    state["confirmation_clicked"] = True
    candidates[0].click()
    print("图片窗口：已确认本次选择，等待图片回填商品表单。", flush=True)
    return {"present": True, "confirmation_clicked": True}
