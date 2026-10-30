"""Offline 1/3/5-window SKU timing. No user Chrome or platform traffic."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import socket
import time
from unittest.mock import patch

from playwright.sync_api import sync_playwright,Page
from pdd_tool.chrome_windows import ChromeWindow
from pdd_tool.merchant_fill import fill_sku_table
from tests.test_merchant_adapter import virtual_fixture


def benchmark(windows):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True,args=[f'--remote-debugging-port={port}'])
        context=browser.new_context();original=context.new_page();original.set_content('<title>benchmark owner</title>')
        def worker(number):
            with sync_playwright() as own:
                client=own.chromium.connect_over_cdp(f'http://127.0.0.1:{port}',no_defaults=True)
                ctx=next(c for c in client.contexts if any(p.title()=='benchmark owner' for p in c.pages))
                scope=ChromeWindow(client,ctx)
                try:
                    page=scope.new_page()
                    styles=[f'S{i}' for i in range(14)];models=[f'M{i}' for i in range(15)]
                    rows=[{'specs':{'款式':s,'型号':m},'stock':number*1000+i,
                           'group_price_cents':number*10000+i,'single_price_cents':number*20000+i}
                          for i,(s,m) in enumerate((s,m) for s in styles for m in models)]
                    records=[{'style':r['specs']['款式'],'model':r['specs']['型号'],'stock':'','group':'','single':''} for r in reversed(rows)]
                    html=virtual_fixture().replace('<thead>','<thead data-testid="beast-core-table-middle-thead">')
                    html=re.sub(r'window.records = [^\n]+',lambda _: 'window.records = '+json.dumps(records)+';',html)
                    page.set_content(html)
                    reports=[];started=time.monotonic()
                    report=fill_sku_table(page,{'dimensions':{'款式':styles,'型号':models},'product':{'skus':rows}},progress=reports.append)
                    elapsed=time.monotonic()-started
                    actual={(r['style'],r['model']):r for r in page.evaluate('records')}
                    for r in rows:
                        a=actual[(r['specs']['款式'],r['specs']['型号'])]
                        assert int(a['stock'])==r['stock']
                        assert round(float(a['group'])*100)==r['group_price_cents']
                        assert round(float(a['single'])*100)==r['single_price_cents']
                    assert not page.evaluate('saved||published')
                    return {'window':number,'sku_count':len(rows),'seconds':round(elapsed,2),'report':report,'metrics':reports[-1]}
                finally:scope.close(keep_pages=False)
        try:
            started=time.monotonic()
            with patch.object(Page,'bring_to_front',side_effect=AssertionError('Unexpected foreground switch')):
                with ThreadPoolExecutor(windows) as pool:
                    futures=[pool.submit(worker,i+1) for i in range(windows)]
                    deadline=time.monotonic()+300
                    while not all(f.done() for f in futures):
                        if time.monotonic()>deadline:
                            browser.close();raise TimeoutError('Offline benchmark deadline')
                        original.wait_for_timeout(25)
                    results=[f.result() for f in futures]
            return {'windows':windows,'wall_seconds':round(time.monotonic()-started,2),
                    'total_skus':210*windows,'results':results,'verified':True,'platform_requests':False}
        finally:browser.close()


if __name__=='__main__':
    import sys
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    results=[]
    for windows in [1,3,5]:
        result=benchmark(windows);results.append(result)
        print('BENCHMARK',json.dumps(result,ensure_ascii=False),flush=True)
        path=Path('data/parallel-sku-benchmark.json');path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
