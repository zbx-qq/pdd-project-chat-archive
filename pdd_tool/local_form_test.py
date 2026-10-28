"""Visible localhost rehearsal only; never opens or operates a merchant site."""
from __future__ import annotations

import argparse
import html
import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .browser_attach import connected_browser
from .core import ToolError, now, read_json, write_json


def prepare(root, goods_id, controls_path):
    root = Path(root).resolve()
    database = root / "products.sqlite3"
    if not database.is_file():
        raise ToolError("LOCAL_PRODUCT_MISSING", "还没有本机商品数据，请先在前台采集。")
    # Read-only: running the rehearsal cannot edit products or reserve a draft.
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT source_json FROM products WHERE goods_id=?", (goods_id,)).fetchone()
    if row is None:
        raise ToolError("LOCAL_PRODUCT_MISSING", "本机没有这条已采集商品。")
    product = json.loads(row[0])
    title = product.get("title")
    contract = read_json(controls_path)
    control = contract.get("form_controls", {}).get("title")
    if not title or not isinstance(control, dict) or not control.get("placeholder"):
        raise ToolError("LOCAL_FORM_MISSING", "商品标题或离线页面标题控件缺失。")
    maximum = control.get("html_max_length")
    if maximum is not None and (type(maximum) is not int or maximum < 1):
        raise ToolError("LOCAL_FORM_INVALID", "离线页面的标题长度设置不合法。")
    if maximum is not None and len(title.encode("utf-16-le")) // 2 > maximum:
        raise ToolError("LOCAL_TITLE_TOO_LONG", "原始标题超过样本输入框的 maxlength；没有自动截断。")
    return {"goods_id": str(goods_id), "title": title, "control": control}


def render(prepared):
    control = prepared["control"]
    maximum = control.get("html_max_length")
    length_attr = f' maxlength="{maximum}"' if maximum is not None else ""
    # Construct a small local test form. Never execute or serve supplied HTML,
    # its scripts, links, embedded images, or merchant endpoints.
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
      <meta name="viewport" content="width=device-width,initial-scale=1">
      <title>本地演练：第一步</title>
      <style>body{{font:17px system-ui;background:#f3f5f8;margin:0;padding:40px}}
      main{{background:white;max-width:900px;margin:auto;padding:32px;border-radius:12px}}
      input{{box-sizing:border-box;width:100%;padding:14px;font:inherit;margin:12px 0}}
      #result{{padding:16px;background:#edf4ff}}small{{color:#596273}}</style>
      <main><h1>第一步：本地标题填写测试</h1>
      <p>这是本机演练页面，不是拼多多商家后台，不会保存店铺草稿。</p>
      <p>商品 ID：{html.escape(prepared['goods_id'])}</p>
      <label for="product-title">商品标题</label>
      <input id="product-title" placeholder="{html.escape(control['placeholder'], quote=True)}"{length_attr}>
      <p id="result">等待 Python 自动填写和回读……</p>
      <small>输入框参数来自你提供的 HTML。通过仅代表本地填写及回读正常。</small>
      </main></html>'''.encode("utf-8")


@contextmanager
def local_page(prepared):
    document = render(prepared)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(document)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(document)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def exercise(page, url, title):
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port
            or parsed.username or parsed.password or parsed.path != "/" or parsed.query or parsed.fragment):
        raise ToolError("LOCAL_TEST_ONLY", "这个演练只允许打开本机测试页。")
    page.route("**/*", lambda route: route.continue_() if route.request.url == url
               and route.request.method == "GET" else route.abort())
    page.goto(url, wait_until="domcontentloaded")
    page.bring_to_front()
    field = page.locator("#product-title")
    field.fill(title)
    field.blur()
    actual = field.input_value()
    if actual != title:
        raise ToolError("LOCAL_READBACK_MISMATCH", "本地输入框回读内容与原始标题不同。")
    page.locator("#result").evaluate("el => {el.textContent='本地填写及回读通过。尚未保存任何店铺草稿。';el.style.background='#e7f6eb';}")
    return {"status": "local_title_fill_and_readback_passed", "expected_title": title,
            "actual_title": actual, "remote_draft_saved": False, "live_validated": False,
            "checked_at": now()}


def main(argv=None):
    base = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="第一步：在原 Chrome 的本机测试页演练标题填写；不访问商家站点。")
    parser.add_argument("--goods-id", default="998202043947")
    parser.add_argument("--data", type=Path, default=base / "data")
    parser.add_argument("--controls", type=Path, default=base / "data/local-form/controls.json")
    parser.add_argument("--cdp-url", default="chrome")
    args = parser.parse_args(argv)
    try:
        prepared = prepare(args.data, args.goods_id, args.controls)
        with local_page(prepared) as url, connected_browser(args.cdp_url) as browser:
            if len(browser.contexts) != 1:
                raise ToolError("LOCAL_CONTEXT_AMBIGUOUS", "原 Chrome 上下文不唯一，未选择其他浏览器或资料。")
            print("仅打开本机演练页：", url, flush=True)
            page = browser.contexts[0].new_page()
            result = exercise(page, url, prepared["title"])
            result["goods_id"] = args.goods_id
            destination = args.data / "local-form/latest-result.json"
            write_json(destination, result)
            print("本地标题填写及回读通过。真实店铺草稿未保存。", flush=True)
            print("结果文件：", destination.resolve(), flush=True)
            try:
                input("请看 Chrome 中的本地演练页。看完后回车结束，原 Chrome 窗口会保留：")
            except EOFError:
                pass
        return 0
    except (ToolError, OSError, ValueError, sqlite3.Error) as error:
        print(f"测试未完成：{error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
