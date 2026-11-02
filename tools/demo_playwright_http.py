r"""Run a disposable local HTTP demo. No Chrome or merchant account is accessed.

Run from the project directory:
    .\.venv\Scripts\python.exe tools\demo_playwright_http.py
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    # This fake draft exists only in memory, and disappears when the demo ends.
    drafts = {}
    received = []

    class DemoHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, value):
            body = json.dumps(value, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path != '/drafts':
                return self.respond(404, {'error': 'not found'})
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            received.append({'method': 'POST', 'path': self.path, 'body': payload})
            drafts['demo-001'] = {'id': 'demo-001', 'status': 'draft', **payload}
            self.respond(201, drafts['demo-001'])

        def do_GET(self):
            received.append({'method': 'GET', 'path': self.path})
            draft = drafts.get(self.path.removeprefix('/drafts/'))
            if not self.path.startswith('/drafts/') or draft is None:
                return self.respond(404, {'error': 'not found'})
            self.respond(200, draft)

    server = ThreadingHTTPServer(('127.0.0.1', 0), DemoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f'http://127.0.0.1:{server.server_port}'
    product = {
        'title': '本地演示商品（非真实商品）',
        'skus': [
            {'spec': '单壳', 'price_cents': 500, 'stock': 20},
            {'spec': '单壳+挂绳A', 'price_cents': 700, 'stock': 30},
        ],
    }

    try:
        print('本地 HTTP 演示；不启动浏览器，不连接拼多多，不写入商品数据库。')
        with sync_playwright() as pw:
            request = pw.request.new_context(base_url=base_url, timeout=5000)
            try:
                saved = request.post('/drafts', data=product)
                assert saved.status == 201, saved.text()
                draft_id = saved.json()['id']
                print(f'POST {base_url}/drafts -> HTTP {saved.status}')
                print('服务端收到的数据：')
                print(json.dumps(received[0]['body'], ensure_ascii=False, indent=2))

                reopened = request.get(f'/drafts/{draft_id}')
                assert reopened.status == 200, reopened.text()
                actual = reopened.json()
                assert actual['title'] == product['title']
                assert actual['skus'] == product['skus']
                assert actual['status'] == 'draft'
                print(f'GET {base_url}/drafts/{draft_id} -> HTTP {reopened.status}')
                print('回读结果：标题、两条 SKU 的价格和库存全部一致。')
                print('这里只证明 Playwright 能直接发 HTTP 请求，不代表真实店铺已接通或同样快。')
            finally:
                request.dispose()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == '__main__':
    main()
