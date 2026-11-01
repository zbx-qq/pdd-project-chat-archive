"""Verify a relocated delivery with no Conda/Python environment on PATH."""
from datetime import datetime, timezone
from pathlib import Path
import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request


sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

def check(directory, chrome_executable=None):
    root = Path(directory).resolve()
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(('CONDA', 'PYTHON'))}
    windows = Path(os.environ['SystemRoot'])
    environment['PATH'] = os.pathsep.join([str(windows / 'System32'), str(windows)])
    environment['LOCALAPPDATA'] = str(root / 'qa-localappdata')
    environment['TEMP'] = environment['TMP'] = str(root / 'qa-temp')
    Path(environment['TEMP']).mkdir(exist_ok=True)
    processes, logs = [], []
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start(exe, arguments):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        log = (root / f'{exe.stem}-qa.log').open('w', encoding='utf-8')
        logs.append(log)
        process = subprocess.Popen([str(exe), '--port', str(port), '--no-open', *arguments],
                                   cwd=root, env=environment, stdout=log, stderr=log,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        processes.append(process)
        url = f'http://127.0.0.1:{port}'
        deadline = time.monotonic() + 35
        while True:
            if process.poll() is not None:
                raise RuntimeError(f'{exe.name} exited before startup; see {exe.stem}-qa.log')
            try:
                with opener.open(url, timeout=1) as response:
                    html = response.read().decode()
                break
            except (OSError, urllib.error.URLError):
                if time.monotonic() > deadline:
                    raise RuntimeError(f'{exe.name} startup timed out')
                time.sleep(.2)
        token = re.search(r'name="pdd-session" content="([^"]+)"', html)[1]

        def request(path, body=None, binary=False):
            headers = {'X-PDD-Token': token}
            if body is not None:
                headers['Content-Type'] = 'application/json'
            request = urllib.request.Request(url + path, headers=headers,
                                             data=None if body is None else json.dumps(body).encode())
            with opener.open(request, timeout=20) as response:
                return response.read() if binary else json.load(response)
        return request

    def stop(process):
        if process.poll() is None:
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            process.wait(timeout=10)

    try:
        admin = start(root / 'admin' / 'PddAdmin.exe', [])
        status = admin('/api/license/status')
        assert status['can_issue'] and status['package_ready']
        package = admin('/api/license/download', binary=True)
        assert hashlib.sha256(package).digest() == hashlib.sha256((root / 'buyer' / 'PddWorkbench.exe').read_bytes()).digest()
        buyer_data = root / 'buyer' / 'data'
        buyer = start(root / 'buyer' / 'PddWorkbench.exe', ['--data', str(buyer_data)])
        assert not buyer('/api/license/status')['active']
        try:
            buyer('/api/collect', {'urls': ['https://mobile.yangkeduo.com/goods.html?goods_id=999003']})
        except urllib.error.HTTPError as error:
            assert error.code == 403
            error.close()
        else:
            raise AssertionError('Unlicensed buyer accepted collection')
        expiry = datetime.fromtimestamp(time.time() + 3, timezone.utc).isoformat()
        code = admin('/api/license/issue', {'expires_at': expiry})['code']
        assert buyer('/api/license/activate', {'code': code})['active']
        buyer('/api/license/shop', {'store_name': '离线交付验证店铺'})
        deadline = time.monotonic() + 8
        while buyer('/api/license/status')['active']:
            assert time.monotonic() < deadline
            time.sleep(.2)
        expiry = datetime.fromtimestamp(time.time() + 120, timezone.utc).isoformat()
        code = admin('/api/license/issue', {'expires_at': expiry})['code']
        assert buyer('/api/license/activate', {'code': code})['active']
        assert not buyer('/api/license/status')['can_issue']
        try:
            buyer('/api/license/issue', {'expires_at': expiry})
        except urllib.error.HTTPError as error:
            assert error.code == 400
            error.close()
        else:
            raise AssertionError('Buyer gained issuer capability')
        stop(processes[-1])
        buyer = start(root / 'buyer' / 'PddWorkbench.exe', ['--data', str(buyer_data)])
        assert buyer('/api/license/status')['active']
        assert not buyer('/api/state')['jobs']
        if chrome_executable:
            # Only the disposable relocated package is modified or given a browser profile.
            for data in (root / 'admin' / 'data', buyer_data):
                config = data / 'config.local.json'
                profile = json.loads(config.read_text(encoding='utf-8')) if config.exists() else {}
                profile['browser_executable'] = str(Path(chrome_executable).resolve())
                config.write_text(json.dumps(profile), encoding='utf-8')
            from playwright.sync_api import sync_playwright
            from pdd_tool.dedicated_chrome import DedicatedChrome
            opened = []
            try:
                for request, data in ((admin, root / 'admin' / 'data'), (buyer, buyer_data)):
                    result = request('/api/browser/settings', {})
                    assert result['connected'] and not result['reused']
                    assert request('/api/browser/settings', {})['reused']
                    endpoint = DedicatedChrome(data).require_endpoint()
                    opened.append(endpoint)
                    with sync_playwright() as pw:
                        browser = pw.chromium.connect_over_cdp(endpoint, no_defaults=True)
                        assert len(browser.contexts) == 1
                        context = browser.contexts[0]
                        context.add_cookies([{'name':'delivery_fixture', 'value':'persisted', 'domain':'example.test', 'path':'/', 'expires':time.time()+3600}])
                        page = context.new_page()
                        page.set_content('<title>Local delivery fixture</title><input id="fixture">')
                        page.locator('#fixture').fill('connected')
                        assert page.locator('#fixture').input_value() == 'connected'
                        page.close()
                assert opened[0] != opened[1]
                endpoint = opened.pop()
                with sync_playwright() as pw:
                    browser = pw.chromium.connect_over_cdp(endpoint, no_defaults=True)
                    browser.new_browser_cdp_session().send('Browser.close')
                deadline = time.monotonic()+10
                while DedicatedChrome(buyer_data).endpoint():
                    assert time.monotonic()<deadline
                    time.sleep(.2)
                assert buyer('/api/browser/settings', {})['connected']
                endpoint = DedicatedChrome(buyer_data).require_endpoint()
                opened.append(endpoint)
                with sync_playwright() as pw:
                    browser = pw.chromium.connect_over_cdp(endpoint, no_defaults=True)
                    assert any(c['name']=='delivery_fixture' and c['value']=='persisted' for c in browser.contexts[0].cookies(['https://example.test']))
                print('PASS: packaged one-click Chrome launch, repeat-click reuse, admin/buyer profile isolation, CDP input and persistent synthetic login cookie across browser restart.', flush=True)
            finally:
                for endpoint in opened:
                    try:
                        with sync_playwright() as pw:
                            browser = pw.chromium.connect_over_cdp(endpoint, timeout=3000, no_defaults=True)
                            browser.new_browser_cdp_session().send('Browser.close')
                    except Exception:
                        pass
        assert not list((root / 'buyer').rglob('*private*'))
        assert not (Path(environment['LOCALAPPDATA']) / 'PddWorkbench').exists()
        print('PASS: relocated admin/buyer start without Python/Conda; seller download, activation, expiry, renewal, restart persistence and buyer isolation; no merchant writes.', flush=True)
    finally:
        for process in reversed(processes):
            stop(process)
        for log in logs:
            log.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory')
    parser.add_argument('--chrome-executable')
    args=parser.parse_args()
    check(args.directory,args.chrome_executable)
