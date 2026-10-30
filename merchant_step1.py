"""User-run flow: choose phone-case category, fill known fields, never save.

Writing this file does not connect to Chrome. Only explicitly running main()
performs the requested navigation and field changes. No draft is saved here.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from pdd_tool.browser_attach import connected_browser
from pdd_tool.core import ToolError, now, write_json
from pdd_tool.merchant_fill import fill_product, prepare_product
from pdd_tool.attribute_refresh import refresh_attributes
from pdd_tool.merchant_attribute_step import run_attribute_step
from pdd_tool.diagnostics import diagnostic_folder, diagnostic_scope


GOODS_LIST = "https://mms.pinduoduo.com/goods/goods_list?msfrom=mms_sidenav&activeKeyNew=key_7"
MERCHANT_HOST = "mms.pinduoduo.com"
QUALITY_NOTICE_TITLE = "您店铺的品质退款率数据偏高！"
CATEGORY_PATH = ["数码电器", "3C数码配件", "手机配件", "手机保护套/壳"]


def is_merchant_path(url, path=None):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.hostname == MERCHANT_HOST
            and parts.port in (None, 443) and not parts.username and not parts.password
            and (path is None or parts.path.rstrip("/") == path))


def select_page(browser):
    """Reuse a unique goods-list tab, otherwise open a tab in the same profile."""
    matches = [page for context in browser.contexts for page in context.pages
               if is_merchant_path(page.url, "/goods/goods_list")]
    if len(matches) > 1:
        raise ToolError("MERCHANT_PAGE_AMBIGUOUS", "商品列表标签开了多个，请只留一个后再运行。")
    if matches:
        return matches[0]
    contexts = [context for context in browser.contexts
                if any(is_merchant_path(page.url) for page in context.pages)]
    if not contexts and len(browser.contexts) == 1:
        contexts = list(browser.contexts)
    if len(contexts) != 1:
        raise ToolError("MERCHANT_CONTEXT_AMBIGUOUS", "没有找到唯一的原 Chrome 会话，请保留已登录的商家后台窗口。")
    return contexts[0].new_page()


def dismiss_quality_notice(page):
    """Acknowledge only the supplied optional notice through its real button.

    Wait briefly for asynchronous appearance. Absence is normal; ambiguity or
    failure to close stops the step instead of removing overlays or forcing a
    click through them. Other dialogs are left untouched.
    """
    notice = page.locator('[data-testid="beast-core-modal-inner"]:visible').filter(
        has=page.locator(".mall-quality-modal")
    ).filter(has_text=QUALITY_NOTICE_TITLE)
    try:
        notice.wait_for(state="visible", timeout=5000)
    except PlaywrightTimeoutError:
        print("没有出现品质退款率提示，跳过。", flush=True)
        return "not_shown_during_5s_check"
    if notice.count() != 1:
        raise ToolError("QUALITY_NOTICE_AMBIGUOUS", "品质提示弹窗不唯一，已停止，没有随意关闭其他弹窗。")
    close = notice.get_by_role("button", name="我知道了", exact=True)
    if close.count() != 1:
        raise ToolError("QUALITY_NOTICE_BUTTON_MISSING", "品质提示中没有唯一的“我知道了”按钮，已停止。")
    print("发现品质退款率提示，点击“我知道了”。", flush=True)
    close.click(timeout=5000)
    notice.wait_for(state="hidden", timeout=5000)
    print("品质提示已关闭。", flush=True)
    return "dismissed"


def named_item(page, selector, name):
    # Exact text excludes breadcrumbs, recent-category shortcuts and partial
    # matches. Do not depend on generated data-volta values or row positions.
    return page.locator(selector + ":visible").filter(
        has_text=re.compile(r"^\s*" + re.escape(name) + r"\s*$")
    )


def click_category_item(locator, name):
    deadline = time.monotonic()+15
    while locator.count() == 0 and time.monotonic() < deadline:
        locator.page.wait_for_timeout(100)
    count = locator.count()
    if count != 1:
        code = 'CATEGORY_ITEM_MISSING' if count == 0 else 'CATEGORY_ITEM_AMBIGUOUS'
        raise ToolError(code, f"类目“{name}”有{count}个可见匹配，已停止。")
    print(f"选择类目：{name}", flush=True)
    locator.click(timeout=20000)
    locator.page.wait_for_timeout(1000)


def choose_phone_case_category(page, on_form_wait=None):
    staple = named_item(page, ".staple-name-container .staple-name", "数码电器")
    staple.wait_for(state="visible", timeout=20000)
    if staple.count() != 1:
        raise ToolError("CATEGORY_ITEM_AMBIGUOUS", "“数码电器”入口不唯一，已停止。")
    group = page.locator('.staple-category-container').filter(has=staple)
    if group.count() != 1:
        raise ToolError('CATEGORY_GROUP_AMBIGUOUS', '没有唯一的数码电器类目分组，停止选择。')
    first = group.locator('.level-one-container li#selectedCate2933 .c-name:visible').filter(
        has_text=re.compile(r'^\s*3C数码配件\s*$'))
    # Restore expansion checks; every actual click also waits one second in
    # click_category_item, including the final category confirmation.
    deadline=time.monotonic()+12; clicks=0; last_click=-10; ready_since=None
    while time.monotonic()<deadline:
        shown=first.count()==1
        if shown:
            ready_since=ready_since or time.monotonic()
            if time.monotonic()-ready_since>=.2:break
        else:
            ready_since=None
            collapsed=group.evaluate("""el=>{
              const ul=el.querySelector('.level-one-container');
              return !!el.querySelector('[data-testid="beast-core-icon-down-circle"]') ||
                !!ul&&(ul.hidden||ul.classList.contains('hidden'));
            }""")
            if collapsed and clicks<2 and time.monotonic()-last_click>=1:
                click_category_item(staple,'数码电器');clicks+=1;last_click=time.monotonic()
        page.wait_for_timeout(50)
    click_category_item(first, "3C数码配件")
    click_category_item(named_item(page, "li.content-cat#selectedCate2946 .c-name", "手机配件"), "手机配件")
    click_category_item(named_item(page, "li.content-cat#selectedCate3045 .c-name", "手机保护套/壳"), "手机保护套/壳")

    selected = page.locator("li.content-cat.selected#selectedCate3045").filter(
        has=named_item(page, ".c-name", "手机保护套/壳")
    )
    selected.wait_for(state="visible", timeout=10000)
    confirm = named_item(page, 'button[data-e2e-id="e2e-publish-button"]', "确认发布该类商品")
    before_pages = list(page.context.pages)
    opened=[]
    def popup(candidate):opened.append(candidate)
    page.on('popup',popup)
    try:
        click_category_item(confirm,'确认发布该类商品')
        if on_form_wait:on_form_wait()
        deadline=time.monotonic()+30
        observed=[]
        while time.monotonic()<deadline:
            candidates=[];observed=[]
            pages=list(page.context.pages)
            for candidate in opened:
                if candidate not in pages:pages.append(candidate)
            for candidate in pages:
                if candidate.is_closed() or (candidate is not page and candidate in before_pages):continue
                if not is_merchant_path(candidate.url):continue
                title=candidate.locator('input[placeholder^="商品标题组成"]:visible')
                save=candidate.get_by_role('button',name='保存草稿',exact=True)
                observed.append({'path':urlsplit(candidate.url).path,'title_count':title.count(),
                                 'save_count':save.count()})
                if title.count()==1 and save.count()==1 and save.is_visible():candidates.append(candidate)
            if len(candidates)==1:
                return {'status':'product_form_opened','category_path':CATEGORY_PATH,'selected_leaf_id':'3045',
                        'destination_path':urlsplit(candidates[0].url).path,'product_fields_filled':False},candidates[0]
            if len(candidates)>1:
                raise ToolError('PRODUCT_FORM_AMBIGUOUS','出现多个本任务的商品填写页，已停止后续操作。')
            page.wait_for_timeout(100)
        folder=diagnostic_folder(Path(__file__).resolve().parent/'data/merchant-step1')
        folder.mkdir(parents=True,exist_ok=True)
        write_json(folder/'navigation-failure.json',{'observed_pages':observed,'popup_count':len(opened),
                                                  'confirmation_click_count':1})
        raise ToolError('PRODUCT_FORM_UNCONFIRMED','已确认类目，但没有确认到本商品的填写页。已记录跳转现场，没有再次点击确认。')
    finally:page.remove_listener('popup',popup)



def capture_fill_failure(page, *, goods_id=None, stage=None, error=None):
    """User-run diagnostics for the new form; no cookies or browser storage."""
    folder = diagnostic_folder(Path(__file__).resolve().parent / "data/merchant-step1")
    try:
        folder.mkdir(parents=True,exist_ok=True)
        evidence = page.evaluate("""()=>{
          const root=document.querySelector('#goods_create')||document;
          return {path:location.pathname,ready:document.readyState,visibility:document.visibilityState,
          focused:document.hasFocus(),
          categoryLabels:Array.from(document.querySelectorAll('.c-name')).filter(el=>el.getClientRects().length)
            .slice(0,180).map(el=>({name:el.innerText,id:el.closest('li')?.id,
              group:el.closest('.staple-category-container')?.querySelector('.staple-name')?.innerText})),
          categoryGroups:Array.from(document.querySelectorAll('.staple-category-container')).map(el=>({
            heading:el.querySelector('.staple-name')?.innerText,html:el.outerHTML.slice(0,16000)})).slice(0,20),
          specifications:Array.from(root.querySelectorAll('.goods-spec-row')).map(row=>({
            type:row.querySelector('input[placeholder^="规格类型"]')?.value,
            values:Array.from(row.querySelectorAll('input[placeholder="请输入规格名称"]')).map(el=>el.value)
          })),
          headers:Array.from(root.querySelectorAll('[data-testid="beast-core-table-middle-thead"] th')).map(el=>el.innerText),
          renderedRows:Array.from(root.querySelectorAll('[data-testid="beast-core-table-middle-tbody"]>tr')).slice(0,80).map(row=>({
            text:row.innerText,fields:Array.from(row.querySelectorAll('input')).map(el=>({value:el.value,type:el.type}))
          }))
        }}""")
        evidence.update(goods_id=goods_id,stage=stage,error_code=getattr(error,'code',type(error).__name__),
                        error_message=str(error) if error else None)
        write_json(folder / 'fill-failure.json', evidence)
        page.screenshot(path=str(folder / 'fill-failure.png'), timeout=5000)
        print(f"已记录停止时的规格、表格和截图：{folder / 'fill-failure.json'}", flush=True)
    except (PlaywrightError, OSError, ValueError) as error:
        print(f"未能记录填写现场：{error}", flush=True)


def _run_step(browser, prepared, progress=None, *, images_only=False, image_limit=None, list_page=None, state=None):
    page = select_page(browser) if list_page is None else list_page
    state['page']=page

    def checkpoint(stage,message):
        state['stage']=stage
        if progress:
            progress({'status':'opening_product','goods_id':prepared['goods_id'],'current_stage':stage,
                      'message':message,'draft_saved':False,'publish_clicked':False})

    page.set_default_timeout(20000)
    checkpoint('merchant_list','打开本商品的商品列表页。')
    print("1. 在原 Chrome 打开商品列表。", flush=True)
    response = page.goto(GOODS_LIST, wait_until="domcontentloaded", timeout=30000)
    if response and response.status in (401, 403, 429):
        raise ToolError("MERCHANT_ACCESS_STOPPED", "页面返回登录、权限或访问限制；已停止，没有重试点击。")
    if not is_merchant_path(page.url, "/goods/goods_list"):
        raise ToolError("MERCHANT_LIST_NOT_READY", "页面没有停在商品列表，可能需要登录；本次没有点击。")

    # Match the actual button role, excluding the similarly named sidebar link.
    button = page.get_by_role("button", name="发布新商品", exact=True)
    button.wait_for(state="visible", timeout=20000)
    if button.count() != 1:
        raise ToolError("MERCHANT_BUTTON_AMBIGUOUS", "找到多个“发布新商品”按钮，停止点击。")
    original_pages = list(page.context.pages)
    checkpoint('new_product','点击发布新商品，等待类目页。')
    print("2. 点击一次“发布新商品”。", flush=True)
    button.click(timeout=20000)

    # Handle both in-tab navigation and a new tab, without touching other tabs.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        candidates = [candidate for candidate in page.context.pages
                      if (candidate is page or candidate not in original_pages)
                      and is_merchant_path(candidate.url, "/goods/category")]
        if len(candidates) == 1:
            state['page']=candidates[0]
            candidates[0].wait_for_load_state("domcontentloaded", timeout=15000)
            print("3. 检查可选的品质退款率弹窗，最多等待5秒。", flush=True)
            checkpoint('quality_notice','检查可选的品质提示。')
            quality_notice = dismiss_quality_notice(candidates[0])
            checkpoint('category_select','选择本商品的手机保护套/壳类目。')
            selection, form_page = choose_phone_case_category(candidates[0],
                on_form_wait=lambda:checkpoint('product_form','确认类目后，等待本商品的填写页。'))
            state['page']=form_page
            base = {**selection, "button": "发布新商品", "new_product_button_click_count": 1,
                    "quality_notice": quality_notice, "draft_saved": False, "publish_clicked": False,
                    "checked_at": now()}

            def filled_progress(report):
                if progress:
                    progress({**base, "status": report["status"], "fill": report,
                              "product_fields_filled": bool(report.get("completed")),
                              "all_required_fields_complete": False})

            filled = fill_product(form_page, prepared, progress=filled_progress, images_only=images_only, image_limit=image_limit)
            return {**base, "status": filled["status"], "fill": filled,
                    "product_fields_filled": bool(filled.get("completed")),
                    "all_required_fields_complete": False}
        if len(candidates) > 1:
            raise ToolError("MERCHANT_DESTINATION_AMBIGUOUS", "点击后出现多个类目页面，已停止后续操作。")
        page.wait_for_timeout(200)
    raise ToolError("MERCHANT_TRANSITION_UNCONFIRMED", "已点击一次，但没有确认进入类目选择页。请查看 Chrome；程序不会自动再点。")


def run_step(browser, prepared, progress=None, *, images_only=False, image_limit=None, list_page=None, evidence_dir=None):
    folder=Path(evidence_dir) if evidence_dir else Path(__file__).resolve().parent/'data/merchant-step1'
    state={};latest={}

    def emit(report):
        latest.clear();latest.update(report);latest['evidence_dir']=str(folder)
        if progress:progress(dict(latest))

    with diagnostic_scope(folder):
        try:
            result=_run_step(browser,prepared,progress=emit,images_only=images_only,
                             image_limit=image_limit,list_page=list_page,state=state)
            return {**result,'evidence_dir':str(folder)}
        except Exception as error:
            fill=latest.get('fill',latest)
            if state.get('page') is not None:
                capture_fill_failure(state['page'],goods_id=prepared['goods_id'],
                                     stage=fill.get('current_stage',state.get('stage')),error=error)
            if not latest.get('fill'):
                latest.update(status='not_completed',error_code=getattr(error,'code',type(error).__name__),
                              error_message=str(error))
            if latest and progress:progress(dict(latest))
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description="连接原 Chrome，新建手机壳商品并填写已采集字段，最后不保存、不上架。")
    parser.add_argument("--cdp-url", default="chrome", help="原 Chrome 已开放的本机连接地址，默认使用 Chrome 原生连接。")
    parser.add_argument("--goods-id", default="998202043947", help="本机已采集的来源商品ID。")
    parser.add_argument("--store-name", default="曼哈顿3C数码", help="与本机授权记录一致的目标店铺名称。")
    parser.add_argument("--data", type=Path, default=Path(__file__).resolve().parent / "data")
    parser.add_argument("--images-only", action="store_true", help="只验证主图、标题和详情图，结束后不继续填写规格价格。")
    parser.add_argument("--attributes-only", action="store_true", help="只在已填写商品页补属性，不重新上传图片或改写SKU。")
    parser.add_argument("--image-limit", type=int, help="图片测试中每组最多选几张，默认不限制。")
    args = parser.parse_args(argv)
    if args.attributes_only and args.images_only:
        parser.error("--attributes-only 不能和 --images-only 同时使用。")
    if args.image_limit is not None and (not args.images_only or not 1 <= args.image_limit <= 10):
        parser.error("--image-limit 必须搭配 --images-only，且为1至10。")
    result_path = Path(__file__).resolve().parent / "data/merchant-step1/result.json"
    latest_report = {}

    def progress(report):
        latest_report.clear()
        latest_report.update(report)
        write_json(result_path, report)

    try:
        prepared = prepare_product(args.data, args.goods_id, args.store_name)
        if args.attributes_only:
            print('本轮只补商品属性，保留已完成的图片、规格、价格和库存，不保存、不上架。', flush=True)
        elif args.images_only:
            print(f"本轮仅测试图片流程，每组图片数量：{args.image_limit or '全部'}；不会继续填写规格和价格。", flush=True)
        else:
            print(f"本轮完整填写：{len(prepared['main_urls'])}张主图、{len(prepared['detail_urls'])}张详情图、"
                  f"标题、{len(prepared['product']['skus'])}条SKU的规格/拼单价/单买价/库存。最后不保存、不上架。", flush=True)
        print(f"使用已采集商品 {args.goods_id}，{len(prepared['product']['skus'])}条SKU；已核对本机授权和图片文件。", flush=True)
        print("连接你已经打开的 Chrome；使用现有登录，不另开浏览器资料。", flush=True)
        with connected_browser(args.cdp_url) as browser:
            if not args.images_only:
                refresh_attributes(browser, args.data, args.goods_id)
                prepared = prepare_product(args.data, args.goods_id, args.store_name)
            if args.attributes_only:
                def attribute_progress(report):
                    progress({'status': report['status'], 'mode': 'attributes_only',
                              'goods_id': args.goods_id, 'fill': report, 'checked_at': now(),
                              'draft_saved': False, 'publish_clicked': False,
                              'product_fields_filled': True, 'all_required_fields_complete': False})

                attributes = run_attribute_step(browser, prepared, progress=attribute_progress)
                result = {'status': attributes['status'], 'mode': 'attributes_only',
                          'goods_id': args.goods_id, 'fill': attributes, 'checked_at': now(),
                          'draft_saved': False, 'publish_clicked': False,
                          'product_fields_filled': True, 'all_required_fields_complete': False}
            else:
                result = run_step(browser, prepared, progress=progress, images_only=args.images_only, image_limit=args.image_limit)
        write_json(result_path, result)
        print("本轮停在商品填写页，供你检查。没有点击保存草稿或提交并上架。", flush=True)
        print("结果文件：", result_path, flush=True)
        return 0
    except (ToolError, PlaywrightError, OSError, ValueError) as error:
        code = getattr(error, "code", "STEP1_ERROR")
        write_json(result_path, {**latest_report, "status": "not_completed", "code": code, "error_message": str(error),
                                 "draft_saved": False, "publish_clicked": False, "checked_at": now()})
        print(f"本轮未完成：{error}", flush=True)
        print("程序已停止后续操作；页面可能已部分填写，但未点击保存草稿或提交并上架。", flush=True)
        return 1


class Tee:
    def __init__(self, console, log):
        self.console, self.log = console, log

    def write(self, text):
        self.log.write(text)
        self.log.flush()
        self.console.write(text)
        self.console.flush()
        return len(text)

    def flush(self):
        self.log.flush()
        self.console.flush()


def logged_main():
    log_path = Path(__file__).resolve().parent / "data/merchant-step1/run.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", buffering=1) as log:
        with redirect_stdout(Tee(sys.stdout, log)), redirect_stderr(Tee(sys.stderr, log)):
            print(f"开始运行：{now()}；日志：{log_path}", flush=True)
            try:
                return main()
            except KeyboardInterrupt:
                print("用户中断运行，已保留最后填写阶段和上传进度。", flush=True)
                return 130
            except Exception:
                traceback.print_exc()
                raise


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(logged_main())
