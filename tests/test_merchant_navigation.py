"""Local HTTP fixtures and disposable Chromium only; never attach user Chrome."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, Page

import merchant_step1
from pdd_tool.chrome_windows import ChromeWindow
from pdd_tool.core import ToolError
from pdd_tool.merchant_fill import build_specs, fill_sku_table


LIST = '''<button type="button" onclick="location.href='/goods/category'">发布新商品</button>'''
CATEGORY = '''<div data-testid="beast-core-modal-inner" id="notice">
 <div class="mall-quality-modal">您店铺的品质退款率数据偏高！</div>
 <button type="button" onclick="document.querySelector('#notice').remove()">我知道了</button></div>
 <div class="staple-category-container"><div class="staple-name-container"><div class="staple-name active">其他分组</div></div>
 <ul class="level-one-container"><li id="other2933"><div class="c-name">3C数码配件</div></li></ul></div>
 <div class="staple-category-container"><div class="staple-name-container"><div class="staple-name active">数码电器</div></div>
 <ul class="level-one-container"><li id="selectedCate2933" onclick="document.querySelector('#second').hidden=false"><div class="c-name">3C数码配件</div></li></ul></div>
 <ul id="second" hidden><li class="content-cat" id="selectedCate2946" onclick="document.querySelector('#third').hidden=false"><div class="c-name">手机配件</div></li></ul>
 <ul id="third" hidden><li class="content-cat" id="selectedCate3045" onclick="this.classList.add('selected')"><div class="c-name">手机保护套/壳</div></li></ul>
 <button type="button" data-e2e-id="e2e-publish-button" onclick="window.open('/goods/create','_blank','noopener')">确认发布该类商品</button>'''
FORM = '''<div id="goods_create"><input placeholder="商品标题组成：测试">
 <div class="goods-spec"><button type="button" onclick="addSpec()">添加规格类型(0/2)</button></div>
 <div id="options" hidden><div role="option" onclick="choose('颜色')">颜色</div><div role="option" onclick="choose('型号')">型号</div></div>
 <table><thead data-testid="beast-core-table-middle-thead"><tr><th>颜色</th><th>型号</th><th>*库存</th><th>*拼单价(元)</th><th>*单买价(元)</th></tr></thead>
 <tbody data-testid="beast-core-table-middle-tbody"></tbody></table>
 <button type="button" onclick="window.saved=true">保存草稿</button><button type="button" onclick="window.published=true">提交并上架</button></div>
 <style>input{width:180px}td{height:42px}@keyframes nudge{from{transform:translateY(-1px)}to{transform:translateY(1px)}}
 input[placeholder^="规格类型"]{animation:nudge .25s linear infinite alternate}</style>
 <script>let selected;window.records={};window.saved=false;window.published=false;
 function choose(name){selected.value=name;document.querySelector('#options').hidden=true}
 function addValue(container){const input=document.createElement('input');input.placeholder='请输入规格名称';
 input.onblur=()=>{if(input.value&&input===container.lastElementChild)addValue(container);render()};container.append(input)}
 function addSpec(){const row=document.createElement('div');row.className='goods-spec-row';const input=document.createElement('input');
 input.readOnly=true;input.placeholder='规格类型'+(document.querySelectorAll('.goods-spec-row').length+1);
 input.onclick=()=>{selected=input;document.querySelector('#options').hidden=false};row.append(input);
 const values=document.createElement('div');values.className='values';row.append(values);addValue(values);document.querySelector('.goods-spec').append(row)}
 function render(){const rows=[...document.querySelectorAll('.goods-spec-row')];if(rows.length!==2)return;
 const values=rows.map(row=>[...row.querySelectorAll('[placeholder="请输入规格名称"]')].map(el=>el.value).filter(Boolean));
 document.querySelector('tbody').innerHTML=values[0].flatMap(s=>values[1].map(m=>{const key=s+'|'+m;
 records[key]??={stock:'',group:'',single:''};const r=records[key];return `<tr><td>${s}</td><td>${m}</td>`+
 ['stock','group','single'].map(field=>`<td><input type="text" data-key="${key}" data-field="${field}" value="${r[field]}"></td>`).join('')+'</tr>'})).join('')}
 document.addEventListener('input',event=>{const e=event.target;if(e.dataset.key)records[e.dataset.key][e.dataset.field]=e.value});</script>'''


class NavigationBatchTests(unittest.TestCase):
    def setUp(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path=urlsplit(self.path).path
                body=LIST if path=='/goods/goods_list' else CATEGORY if path=='/goods/category' else FORM
                body=body.encode('utf-8');self.send_response(200)
                self.send_header('Content-Type','text/html; charset=utf-8')
                self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            def log_message(self,*args):pass
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.base=f'http://127.0.0.1:{self.server.server_port}'
        self.temp=tempfile.TemporaryDirectory()

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.temp.cleanup()

    def fixture_path(self,url,path=None):
        parts=urlsplit(url)
        return (parts.scheme=='http' and parts.hostname=='127.0.0.1' and parts.port==self.server.server_port
                and (path is None or parts.path.rstrip('/')==path))

    def test_five_windows_choose_scoped_category_find_noopener_form_and_fill_distinct_skus(self):
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        seen=[];seen_lock=threading.Lock()

        def fill(page,prepared,progress,**kwargs):
            self.assertTrue(page.evaluate('window.opener===null'))
            page.locator('[placeholder^="商品标题组成"]').fill(prepared['product']['title'])
            dimensions={'颜色':['A','B'],'型号':['M1','M2']}
            build_specs(page,dimensions)
            rows=[{'specs':{'颜色':s,'型号':m},'stock':prepared['number']*100+i,
                   'group_price_cents':prepared['number']*1000+i,'single_price_cents':prepared['number']*2000+i}
                  for i,(s,m) in enumerate((s,m) for s in ['A','B'] for m in ['M1','M2'])]
            report=fill_sku_table(page,{'dimensions':dimensions,'product':{'skus':rows}})
            self.assertEqual(report['readback_count'],4)
            actual=page.evaluate('records')
            for row in rows:
                value=actual[row['specs']['颜色']+'|'+row['specs']['型号']]
                self.assertEqual(int(value['stock']),row['stock'])
                self.assertEqual(round(float(value['group'])*100),row['group_price_cents'])
                self.assertEqual(round(float(value['single'])*100),row['single_price_cents'])
            self.assertFalse(page.evaluate('saved||published'))
            with seen_lock:seen.append(page.locator('[placeholder^="商品标题组成"]').input_value())
            return {'status':'known_fields_filled_without_saving','completed':{'skus':report},'pending':[],
                    'current_stage':'stopped_for_review','draft_saved':False,'publish_clicked':False}

        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel='chromium',headless=True,args=[f'--remote-debugging-port={port}'])
            context=browser.new_context();original=context.new_page();original.set_content('<title>original fixture</title>')
            barrier=threading.Barrier(5)
            def worker(number):
                with sync_playwright() as own:
                    connection=own.chromium.connect_over_cdp(f'http://127.0.0.1:{port}',no_defaults=True)
                    ctx=next(c for c in connection.contexts if any(p.title()=='original fixture' for p in c.pages))
                    scope=ChromeWindow(connection,ctx)
                    try:
                        listing=scope.new_page();barrier.wait(timeout=20)
                        result=merchant_step1.run_step(scope.browser,{'goods_id':str(999000+number),'number':number,
                            'product':{'title':f'fixture-product-{number}'}},list_page=listing,
                            evidence_dir=Path(self.temp.name)/str(number))
                        self.assertFalse(result['draft_saved']);self.assertFalse(result['publish_clicked'])
                        self.assertEqual(len(scope.pages()),3)
                        return scope.window_id
                    finally:scope.close(keep_pages=False)
            try:
                with patch.object(merchant_step1,'GOODS_LIST',self.base+'/goods/goods_list'), \
                     patch.object(merchant_step1,'is_merchant_path',side_effect=self.fixture_path), \
                     patch.object(Page,'opener',return_value=None), \
                     patch.object(merchant_step1,'fill_product',side_effect=fill):
                    with ThreadPoolExecutor(max_workers=5) as pool:
                        futures=[pool.submit(worker,i) for i in range(1,6)]
                        # The fixture's launching Playwright client also sees
                        # newly created targets. Pump its event loop while the
                        # worker clients navigate, instead of freezing it in a
                        # blocking Future.result(). User Chrome has no such
                        # fixture-owner client in production.
                        deadline=time.monotonic()+120
                        while not all(f.done() for f in futures):
                            if time.monotonic()>deadline:
                                browser.close()
                                self.fail('Fixture batch exceeded its deadline')
                            original.wait_for_timeout(50)
                        windows=[f.result() for f in futures]
                self.assertEqual(len(set(windows)),5)
                self.assertEqual(sorted(seen),[f'fixture-product-{i}' for i in range(1,6)])
                self.assertEqual(original.title(),'original fixture')
                self.assertEqual(len(context.pages),1)
            finally:browser.close()

    def test_category_failure_has_its_own_evidence_and_correct_stage(self):
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                context=browser.new_context()
                with patch.object(merchant_step1,'GOODS_LIST',self.base+'/goods/goods_list'), \
                     patch.object(merchant_step1,'is_merchant_path',side_effect=self.fixture_path), \
                     patch.object(merchant_step1,'choose_phone_case_category',side_effect=ToolError('CATEGORY_FIXTURE','fixture stop')):
                    for goods_id in ['999001','999002']:
                        folder=Path(self.temp.name)/goods_id;reports=[]
                        with self.assertRaises(ToolError):
                            merchant_step1.run_step(browser,{'goods_id':goods_id},progress=reports.append,
                                list_page=context.new_page(),evidence_dir=folder)
                        evidence=json.loads((folder/'fill-failure.json').read_text(encoding='utf-8'))
                        self.assertEqual(evidence['goods_id'],goods_id)
                        self.assertEqual(evidence['stage'],'category_select')
                        self.assertEqual(reports[-1]['current_stage'],'category_select')
                        self.assertEqual(reports[-1]['evidence_dir'],str(folder))
                        self.assertTrue((folder/'fill-failure.png').is_file())
            finally:browser.close()

    def test_active_heading_with_collapsed_children_is_expanded_once(self):
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            page=browser.new_page()
            try:
                page.goto(self.base+'/goods/category')
                page.locator('#notice').evaluate('el=>el.remove()')
                page.evaluate('''()=>{
                  window.headingClicks=0;
                  const group=[...document.querySelectorAll('.staple-category-container')][1];
                  const children=group.querySelector('.level-one-container');children.hidden=true;
                  group.querySelector('.staple-name').onclick=()=>{
                    window.headingClicks++;setTimeout(()=>children.hidden=false,400);
                  };
                }''')
                with patch.object(merchant_step1,'is_merchant_path',side_effect=self.fixture_path):
                    result,form=merchant_step1.choose_phone_case_category(page)
                self.assertEqual(page.evaluate('headingClicks'),1)
                self.assertEqual(result['status'],'product_form_opened')
                self.assertFalse(form.evaluate('saved||published'))
            finally:browser.close()

    def test_category_uses_ids_and_selected_state_with_clicks_one_second_apart(self):
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            page=browser.new_page()
            try:
                page.goto(self.base+'/goods/category')
                page.locator('#notice').evaluate('el=>el.remove()')
                page.evaluate('''()=>{
                  window.categoryClicks=[];
                  document.addEventListener('click',event=>{
                    const el=event.target.closest('.staple-name,.c-name,button');
                    if(el)categoryClicks.push({name:el.textContent.trim(),at:performance.now()});
                  },true);
                  const group=[...document.querySelectorAll('.staple-category-container')][1];
                  const children=group.querySelector('.level-one-container');children.hidden=true;
                  group.querySelector('.staple-name').onclick=()=>{children.hidden=!children.hidden};
                  children.insertAdjacentHTML('beforeend','<li id="decoy-first"><div class="c-name">3C数码配件</div></li>');
                  document.body.insertAdjacentHTML('beforeend','<li class="content-cat" id="decoy-second"><div class="c-name">手机配件</div></li><li class="content-cat" id="decoy-third"><div class="c-name">手机保护套/壳</div></li>');
                }''')
                with patch.object(merchant_step1,'is_merchant_path',side_effect=self.fixture_path):
                    result,form=merchant_step1.choose_phone_case_category(page)
                clicks=page.evaluate('categoryClicks')
                self.assertEqual([c['name'] for c in clicks],merchant_step1.CATEGORY_PATH+['确认发布该类商品'])
                for before,after in zip(clicks,clicks[1:]):
                    self.assertGreaterEqual(after['at']-before['at'],950)
                self.assertGreaterEqual(page.evaluate('performance.now()')-clicks[-1]['at'],950)
                self.assertTrue(page.locator('#selectedCate3045').evaluate('el=>el.classList.contains("selected")'))
                self.assertEqual(result['status'],'product_form_opened')
                self.assertFalse(form.evaluate('saved||published'))
            finally:browser.close()

    def test_expanded_category_heading_is_not_clicked_again(self):
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            page=browser.new_page()
            try:
                page.goto(self.base+'/goods/category')
                page.locator('#notice').evaluate('el=>el.remove()')
                page.evaluate('''()=>{
                  window.headingClicks=0;
                  const group=[...document.querySelectorAll('.staple-category-container')][1];
                  const children=group.querySelector('.level-one-container');
                  group.querySelector('.staple-name').onclick=()=>{
                    window.headingClicks++;children.hidden=!children.hidden;
                  };
                }''')
                with patch.object(merchant_step1,'is_merchant_path',side_effect=self.fixture_path):
                    result,form=merchant_step1.choose_phone_case_category(page)
                self.assertEqual(page.evaluate('headingClicks'),0)
                self.assertEqual(result['status'],'product_form_opened')
                self.assertFalse(form.evaluate('saved||published'))
            finally:browser.close()

    def test_retry_new_page_does_not_wait_for_launcher_link_to_be_stable_or_visible(self):
        from pdd_tool.merchant_batch import ExistingChromeMerchant
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            context=browser.new_context();original=context.new_page();original.set_content('<title>untouched</title>')
            scope=ChromeWindow(browser,context)
            try:
                failed=scope.new_page();completed=scope.new_page()
                completed.set_content('<input id="retained" value="completed product">')
                launcher=scope.launcher;window_id=scope.window_id
                launcher.set_default_timeout(400)
                launcher.add_style_tag(content='''@keyframes move{from{transform:translateX(0)}to{transform:translateX(20px)}}
                    #new-page{display:inline-block;animation:move .2s infinite alternate linear}''')
                adapter=ExistingChromeMerchant(None,'fixture',[])
                adapter.failed_pages=[failed]
                adapter.discard_failed_fill()
                for hidden in [False,True]:
                    launcher.locator('#new-page').evaluate('(el,hidden)=>el.hidden=hidden',hidden)
                    with patch.object(Page,'bring_to_front',side_effect=AssertionError('Unexpected foreground switch')):
                        retry=scope.new_page()
                    self.assertFalse(retry.is_closed())
                    self.assertIs(scope.launcher,launcher)
                    self.assertEqual(scope.window_id,window_id)
                    self.assertEqual(completed.locator('#retained').input_value(),'completed product')
                    retry.close()
                self.assertTrue(failed.is_closed())
                self.assertEqual(original.title(),'untouched')
            finally:scope.close(keep_pages=False);browser.close()

    def test_owned_native_window_is_a_fallback_when_opener_metadata_is_missing(self):
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            context=browser.new_context();original=context.new_page();original.set_content('<title>untouched</title>')
            first,second=ChromeWindow(browser,context),ChromeWindow(browser,context)
            target_info=ChromeWindow._target_info

            def without_opener(scope,page):
                return {k:v for k,v in target_info(scope,page).items() if k!='openerId'}

            try:
                with patch.object(Page,'opener',return_value=None),patch.object(ChromeWindow,'_target_info',new=without_opener):
                    a,b=first.new_page(),second.new_page()
                    # Simulate a new page not yet discovered by the task, while
                    # retaining its established target claim for that owner.
                    first.known.pop(id(a.raw));second.known.pop(id(b.raw))
                    self.assertEqual({p.raw for p in first.pages()},{first.launcher,a.raw})
                    self.assertEqual({p.raw for p in second.pages()},{second.launcher,b.raw})
                    self.assertNotEqual(first.window_id,second.window_id)
            finally:
                second.close(keep_pages=False);first.close(keep_pages=False)
                self.assertEqual(original.title(),'untouched')
                browser.close()
