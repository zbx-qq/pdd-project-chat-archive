"""连接原有本机Chrome，读取已经打开的商品页；不创建独立会话。

运行：
    python pdd_http.py
    python pdd_http.py "https://mobile.yangkeduo.com/goods2.html?ps=H4vTpCfOSU"
    python pdd_http.py --parse-only
    python pdd_http.py --http-only
    python pdd_http.py --http-read
    python pdd_http.py --cdp-url http://127.0.0.1:9222
    python pdd_http.py --session-file data/browser-session-state.json
    python pdd_http.py --browser-read
    python pdd_http.py --open-only

需要Python 3.11+；浏览器模式需要Playwright。项目.venv已经安装依赖。
默认不打开窗口或标签。只有--open-only直接调用普通chrome.exe打开链接。
读取原窗口仍需要可连接接口；不自动用旧会话文件代替。
测试结果留在本机data/pdd_http/；不会修改商品或保存草稿。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from pdd_tool.browser import check_block, evidence
from pdd_tool.browser_attach import existing_product_page, open_local_chrome
from pdd_tool.authenticated_http import discover_chrome_endpoint, fetch_product, load_local_login, wait_for_chrome_endpoint
from pdd_tool.core import Store, ToolError, canonical, id_from_navigation, now, parse_link, write_json
from pdd_tool.http_probe import probe_public_product
from pdd_tool.product_session import READ_PRODUCT_STATE, normalize_product_state


PROJECT = Path(__file__).resolve().parent
DEFAULT_URL = "https://mobile.yangkeduo.com/goods2.html?ps=H4vTpCfOSU"
DEFAULT_CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def link_parameters(value):
    # Tolerate punctuation accidentally copied after a chat link.
    url = value.strip().rstrip("，。；")
    parsed = parse_link(url)
    parts = urlsplit(url)
    query = parse_qs(parts.query, keep_blank_values=True)
    public = {name: values if name in {"goods_id", "ps"} else ["[其他参数值未输出]"]
              for name, values in query.items()}
    return url, {"url": urlunsplit((parts.scheme, parts.netloc, parts.path,
                                    urlencode(public, doseq=True), "")),
                 "path": parts.path, "query_parameters": public,
                 "goods_id_in_url": parsed["goods_id"], "share_code": parsed["share_code"]}


def attached_browser_read(store, url, endpoint):
    """Read only the matching existing tab; do not navigate or touch cookies."""
    target = parse_link(url)
    recorded = store.db.execute('SELECT goods_id FROM links WHERE original_url=?', (url,)).fetchone()
    target_url = canonical(recorded['goods_id']) if not target['goods_id'] and recorded and recorded['goods_id'] else url
    with existing_product_page(endpoint, target_url) as page:
        return capture_existing_page(store, page, url)


def capture_existing_page(store, page, url):
    """Read one already-selected page; reusable without reconnecting Chrome."""
    check_block(page)
    goods_id = id_from_navigation(page.url)
    state = page.evaluate(READ_PRODUCT_STATE)
    directory = evidence(page, store, "pdd-http-existing-browser")
    result = {"mode": "attached_existing_chrome", "status": "page_read",
              "resolved_goods_id": goods_id, "page_title": page.title(),
              "evidence_path": str(directory), "product": None,
              "existing_tab_navigated": False, "existing_browser_closed": False,
              "full_collection_verified": False}
    try:
        target = parse_link(url)
        recorded = store.db.execute('SELECT goods_id FROM links WHERE original_url=?', (url,)).fetchone()
        expected_id = target['goods_id'] or (recorded['goods_id'] if recorded else None) or goods_id
        if expected_id and goods_id and goods_id != expected_id:
            raise ToolError('PRODUCT_ID_MISMATCH', '当前商品页与目标链接不一致，未保存商品。')
        product = normalize_product_state(state, expected_id)
        result.update(product=product, resolved_goods_id=product["goods_id"],
                      status="partial_product_read", missing=product["missing"])
        write_json(directory / "product-candidate.json", product)
        link = store.add_link(url, "external")
        store.save_product(product, directory)
        store.resolve(link["id"], product["goods_id"], "partial", "原Chrome商品页实际读取；候选映射，缺失字段保持为空。")
        summary = summarize_product(product)
        result.update(collection_summary=summary, requested_product_fields_complete=summary['requested_fields_complete'])
        write_json(store.root / f"product-{product['goods_id']}.json", product)
        write_json(store.root / f"summary-{product['goods_id']}.json", summary)
    except ToolError as error:
        result.update(status="product_data_not_verified", reason_code=error.code, reason=str(error))
    return result


def summarize_product(product):
    rows = product.get('skus') or []
    dimensions = {}
    for row in rows:
        for name, value in (row.get('specs') or {}).items():
            dimensions.setdefault(name, set()).add(value)
    missing = []
    for field in ['title', 'main_images', 'detail_images', 'sku_images']:
        if not product.get(field):
            missing.append(field)
    for index, row in enumerate(rows):
        for field in ['source_sku_id', 'specs', 'group_price_cents', 'single_price_cents', 'stock', 'image_url']:
            if row.get(field) is None or row.get(field) == '' or row.get(field) == {}:
                missing.append(f'skus[{index}].{field}')
    if not rows:
        missing.append('skus')
    return {'goods_id':product['goods_id'], 'title':product['title'],
            'main_image_count':len(product.get('main_images') or []),
            'detail_image_count_after_deduplication':len(product.get('detail_images') or []),
            'sku_image_count':len(product.get('sku_images') or []), 'sku_count':len(rows),
            'specification_values':{name:sorted(values) for name,values in dimensions.items()},
            'group_prices_cents':sorted({row['group_price_cents'] for row in rows if row.get('group_price_cents') is not None}),
            'single_prices_cents':sorted({row['single_price_cents'] for row in rows if row.get('single_price_cents') is not None}),
            'page_reported_stock_total':sum(row['stock'] for row in rows if row.get('stock') is not None),
            'out_of_stock_sku_count':sum(row.get('stock') == 0 for row in rows),
            'requested_fields_complete':not missing, 'missing_requested_fields':missing,
            'image_files_downloaded':False, 'merchant_draft_created':False,
            'note':'库存为当前消费者页面报告的quantity；素材记录为图片地址，未下载。商家类目属性适配及草稿验收另计。'}


def parser():
    result = argparse.ArgumentParser(description="本机Python测试：解析商品链接参数并读取实际页面；不发布商品")
    result.add_argument("url", nargs="?", default=DEFAULT_URL, help="不填则测试此前提供的H4vTpCfOSU链接")
    modes = result.add_mutually_exclusive_group()
    modes.add_argument("--parse-only", action="store_true", help="仅读取URL参数，不启动浏览器、不联网")
    modes.add_argument("--http-only", action="store_true", help="普通HTTP单次访问，不带登录状态、不启动浏览器")
    modes.add_argument("--http-read", action="store_true", help="显式选择带原Chrome会话的HTTP读取；默认读取已打开的商品页")
    modes.add_argument("--browser-read", action="store_true", help="读取已连接的原Chrome商品页；绝不另开独立浏览器会话")
    modes.add_argument("--open-only", action="store_true", help="只用普通Chrome打开链接，窗口保留，不尝试采集")
    sources = result.add_mutually_exclusive_group()
    sources.add_argument("--cdp-url", help="原Chrome调试地址或chrome；默认读取已打开的目标商品页")
    sources.add_argument("--session-file", help="指定本地会话JSON文件；不输出Cookie，不读取Chrome加密数据库")
    result.add_argument("--chrome-path", default=DEFAULT_CHROME, help="本机chrome.exe绝对路径")
    result.add_argument("--connect-wait", type=int, default=0, help="等待你在原Chrome开启连接的秒数（0至900）；不重启Chrome")
    return result


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    if (args.parse_only or args.http_only or args.open_only) and (args.cdp_url or args.session_file):
        parser().error("当前模式不读取登录会话，请移除--cdp-url/--session-file。")
    if args.browser_read and args.session_file:
        parser().error("--session-file用于HTTP模式，不能与--browser-read一起使用。")
    try:
        url, parameters = link_parameters(args.url)
        if not 0 <= args.connect_wait <= 900:
            raise ToolError("CONNECT_WAIT_INVALID", "等待连接时间必须在0至900秒之间。")
    except (ToolError, ValueError) as error:
        print(json.dumps({"status": "invalid_input", "reason": str(error)}, ensure_ascii=False, indent=2))
        return 2
    root = PROJECT / "data" / "pdd_http"
    result = {"time": now(), "link_parameters": parameters,
              "manual_cookie_input_required": False, "merchant_modified": False,
              "full_collection_verified": False}
    if args.parse_only:
        result.update(mode="parse_only", status="link_parameters_parsed", network_request_performed=False)
    else:
        # Separate diagnostic SQLite; never register a test as a production product.
        store = Store(root)
        try:
            if args.http_only:
                link = store.add_link(url, "external")
                result.update(mode="plain_http", diagnostic=probe_public_product(store, link["id"]))
                result["status"] = result["diagnostic"]["status"]
            else:
                read_page = not args.http_read and not args.session_file
                result["mode"] = "attached_existing_chrome" if read_page else "authenticated_http"
                result["existing_browser_connected"] = False
                if args.open_only:
                    print("正在通过普通Chrome打开链接，使用Chrome自己的资料；不创建独立会话。", flush=True)
                    result.update(open_local_chrome(args.chrome_path, url))
                if args.open_only:
                    result.update(mode="open_local_chrome", status="local_chrome_open_requested",
                                  note="已请求Chrome打开链接；未连接浏览器，未读取Cookie或采集商品。")
                elif read_page:
                    endpoint = args.cdp_url or (wait_for_chrome_endpoint(args.connect_wait, lambda text: print(text, flush=True))
                                               if args.connect_wait else discover_chrome_endpoint())
                    if not endpoint:
                        raise ToolError("LOCAL_LOGIN_SOURCE_REQUIRED", "已请求普通Chrome打开商品，但当前Chrome没有可连接的调试端口，脚本尚未接上原窗口。")
                    result.update(attached_browser_read(store, url, endpoint))
                    result["existing_browser_connected"] = True
                else:
                    endpoint = args.cdp_url
                    if args.connect_wait and not args.session_file and not endpoint:
                        endpoint = wait_for_chrome_endpoint(args.connect_wait, lambda text: print(text, flush=True))
                    jar, source = load_local_login(url, endpoint=endpoint, state_file=args.session_file)
                    result["existing_browser_connected"] = source == "existing_chrome_cdp"
                    result.update(fetch_product(store, url, jar, source))
        except ToolError as error:
            result.update(status="stopped", reason_code=error.code, reason=str(error))
        finally:
            store.close()
    target = root / f"result-{time.time_ns()}.json"
    write_json(target, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\n测试结果：{target}")
    return 0 if result.get("status") in {"link_parameters_parsed", "partial_product_read",
                                          "local_chrome_open_requested",
                                          "response_received_content_unverified"} else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n测试已由用户停止。")
        raise SystemExit(130)
