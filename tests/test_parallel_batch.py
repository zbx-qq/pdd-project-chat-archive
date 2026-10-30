"""Five-window queues and isolation, using temporary data and local HTML only."""
import copy
import socket
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright, expect

from pdd_tool.chrome_windows import ChromeWindow
from pdd_tool.core import ToolError, dumps
from pdd_tool.ui_guard import ui_transaction
from pdd_tool.merchant_fill import fill_sku_table
from pdd_tool.web_service import WebService, selected_ids
from pdd_tool.web_server import create_server
from tests.test_web import product, FixtureCollector
from tests.test_merchant_adapter import virtual_fixture


class ParallelBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        config=Path(self.temp.name)/'config.json'
        config.write_text(dumps({'merchant':{'expected_store_name':'合成测试店铺'},'image_hosts':['img.pddpic.com']}),encoding='utf-8')
        self.service=WebService(self.temp.name,config,collector_factory=FixtureCollector,start_worker=False)
        self.ids=[str(990001+i) for i in range(51)]
        with self.service.store() as store:
            for goods_id in self.ids:
                p=product(goods_id);p['category_id']='3045'
                store.save_product(p,self.temp.name)
                store.authorize(goods_id,'合成测试店铺','synthetic','test')

    def tearDown(self):
        self.service.close();self.temp.cleanup()

    def test_ten_accepted_eleven_rejected_for_every_entry(self):
        self.assertEqual(selected_ids(self.ids[:10]),self.ids[:10])
        entries=[lambda ids:selected_ids(ids),lambda ids:self.service.preview_edits(ids,{}),
                 self.service.reset_edits,lambda ids:self.service.delete_products(ids,True)]
        entries += [lambda ids,mode=mode:self.service.preview_merchant(ids,mode) for mode in ['fill','save']]
        for entry in entries:
            with self.subTest(entry=entry),self.assertRaises(ToolError):entry(self.ids[:11])
        urls=['https://mobile.yangkeduo.com/goods.html?goods_id='+i for i in self.ids[:11]]
        with self.assertRaises(ToolError):self.service.collect(urls)
        self.assertEqual(self.service.collect(urls[:10])['item_count'],10)
        self.assertEqual(self.service.capabilities()['max_windows'],5)
        self.assertEqual(self.service.capabilities()['max_batch'],10)

    def test_legacy_previews_over_ten_cannot_apply_or_queue(self):
        with patch('pdd_tool.web_service.MAX_BATCH',50):
            edits=self.service.preview_edits(self.ids[:11],{'stock':7})
            merchant=self.service.preview_merchant(self.ids[:11],'fill')
        with self.assertRaises(ToolError):self.service.apply_edits(edits['preview_id'])
        with self.assertRaises(ToolError):self.service.commit_merchant(merchant['preview_id'],True)
        self.assertTrue(self.service.queue.empty())
        with self.service.store() as store:
            self.assertEqual(store.db.execute('SELECT count(*) FROM products WHERE edited_json IS NOT NULL').fetchone()[0],0)
            self.assertEqual(store.db.execute('SELECT count(*) FROM web_jobs').fetchone()[0],0)

    def test_five_running_and_one_vacancy_backfills_without_sharing_threads(self):
        first_five=threading.Event();sixth=threading.Event();release=threading.Event()
        permits=threading.Semaphore(0);lock=threading.Lock()
        seen=[];active=0;peak=0;instances=[]
        class Adapter:
            def __init__(adapter,store,*_):
                adapter.store=store;adapter.thread=threading.get_ident();instances.append(adapter)
            def __enter__(adapter):return adapter
            def __exit__(adapter,*_):
                self.assertEqual(adapter.thread,threading.get_ident())
            def perform(adapter,mode,plan,*,progress,guard):
                nonlocal active,peak
                self.assertEqual(adapter.thread,threading.get_ident())
                guard()
                with lock:
                    active+=1;peak=max(peak,active);seen.append(plan['goods_id']);n=len(seen)
                    if n==5:first_five.set()
                    if n==6:sixth.set()
                if n<=5:
                    if not permits.acquire(timeout=10):raise AssertionError('initial slot stuck')
                elif not release.wait(10):raise AssertionError('backfill stuck')
                with lock:active-=1
                return {'fill':{'pending':[],'goods_id':plan['goods_id']}}
        self.service.merchant_factory=Adapter
        preview=self.service.preview_merchant(self.ids[:10],'fill')
        queued=self.service.commit_merchant(preview['preview_id'],True)
        with ThreadPoolExecutor(max_workers=1) as runner:
            future=runner.submit(self.service.run_job,queued['job_id'])
            try:
                self.assertTrue(first_five.wait(10))
                job=self.service.state()['jobs'][0]
                self.assertEqual(sum(i['state']=='running' for i in job['items']),5)
                self.assertEqual(sum(i['state']=='queued' for i in job['items']),5)
                self.assertFalse(sixth.is_set())
                permits.release()
                self.assertTrue(sixth.wait(10))
                self.assertEqual(len(instances),5)
            finally:
                release.set();permits.release(5)
            future.result(timeout=20)
        self.assertEqual(peak,5)
        self.assertEqual(set(seen),set(self.ids[:10]))
        self.assertEqual(len(seen),10)
        job=self.service.state()['jobs'][0]
        self.assertTrue(all(i['state']=='filled' for i in job['items']))
        for item in job['items']:self.assertEqual(item['goods_id'],item['result']['fill']['goods_id'])

    def test_failure_stops_admission_and_does_not_retry_save(self):
        barrier=threading.Barrier(5);calls=[];lock=threading.Lock()
        class Adapter:
            def __init__(adapter,*_):pass
            def __enter__(adapter):return adapter
            def __exit__(adapter,*_):pass
            def perform(adapter,mode,plan,*,progress,guard):
                guard()
                with lock:calls.append(plan['goods_id'])
                barrier.wait(timeout=10)
                progress({'save_click_dispatched':True,'status':'submitting'})
                raise ToolError('DRAFT_RESULT_UNKNOWN','合成测试保存结果不明')
        self.service.merchant_factory=Adapter
        preview=self.service.preview_merchant(self.ids[:10],'save')
        queued=self.service.commit_merchant(preview['preview_id'],True)
        self.service.run_job(queued['job_id'])
        self.assertEqual(len(calls),5)
        job=self.service.state()['jobs'][0]
        self.assertEqual(sum(i['state']=='blocked' for i in job['items']),5)
        self.assertEqual(sum(i['state']=='failed' for i in job['items']),5)
        self.assertFalse(any(i['state'] in ['running','queued'] for i in job['items']))

    def test_collection_also_uses_five_thread_owned_sessions_for_ten_items(self):
        barrier=threading.Barrier(5);lock=threading.Lock();calls=[];instances=[]
        class Collector(FixtureCollector):
            def __init__(adapter,store):
                super().__init__(store)
                adapter.thread=threading.get_ident();instances.append(adapter)
            def collect(adapter,url,source):
                self.assertEqual(adapter.thread,threading.get_ident())
                with lock:calls.append(url);first=len(calls)<=5
                if first:barrier.wait(timeout=10)
                return super().collect(url,source)
        self.service.collector_factory=Collector
        urls=['https://mobile.yangkeduo.com/goods.html?goods_id='+i for i in self.ids[:10]]
        queued=self.service.collect(urls)
        self.service.run_job(queued['job_id'])
        self.assertEqual(len(instances),5)
        self.assertEqual(len(calls),10)
        items=self.service.state()['jobs'][0]['items']
        self.assertEqual([i['goods_id'] for i in items],self.ids[:10])
        self.assertTrue(all(i['state']=='collected' for i in items))

    def test_cancelling_five_inflight_items_admits_no_sixth(self):
        started=threading.Event();release=threading.Event();lock=threading.Lock();calls=[]
        class Adapter:
            def __init__(adapter,*_):pass
            def __enter__(adapter):return adapter
            def __exit__(adapter,*_):pass
            def perform(adapter,mode,plan,*,progress,guard):
                guard()
                with lock:
                    calls.append(plan['goods_id'])
                    if len(calls)==5:started.set()
                if not release.wait(10):raise AssertionError('fixture release missing')
                guard()
                raise AssertionError('must stop before saving')
        self.service.merchant_factory=Adapter
        preview=self.service.preview_merchant(self.ids[:10],'save')
        queued=self.service.commit_merchant(preview['preview_id'],True)
        with ThreadPoolExecutor(max_workers=1) as runner:
            future=runner.submit(self.service.run_job,queued['job_id'])
            try:
                self.assertTrue(started.wait(10))
                self.service.cancel(queued['job_id'])
            finally:release.set()
            future.result(timeout=15)
        self.assertEqual(len(calls),5)
        self.assertTrue(all(i['state']=='cancelled' for i in self.service.state()['jobs'][0]['items']))

    def test_h5_selects_current_page_only_and_caps_cross_page_selection_at_ten(self):
        server=create_server(self.service,0)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(headless=True)
                try:
                    page=browser.new_page(viewport={'width':1440,'height':1000})
                    page.route('https://**/*',lambda route:route.abort())
                    page.goto(f'http://127.0.0.1:{server.server_port}')
                    expect(page.locator('[data-select]')).to_have_count(10)
                    expect(page.locator('#page-current')).to_have_text('第 1 / 6 页 · 每页10条')
                    page.locator('#select-all').check()
                    expect(page.locator('#selected-count')).to_have_text('已选 10 / 10 件')
                    self.assertEqual(page.locator('[data-select]:checked').count(),10)
                    page.locator('#page-next').click()
                    expect(page.locator('#page-current')).to_have_text('第 2 / 6 页 · 每页10条')
                    self.assertEqual(page.locator('[data-select]:checked').count(),0)
                    page.locator('[data-select]').first.dispatch_event('click')
                    expect(page.locator('#selected-count')).to_have_text('已选 10 / 10 件')
                    expect(page.locator('#toast')).to_contain_text('最多选择10')
                    self.assertEqual(page.locator('[data-select]:checked').count(),0)
                    page.locator('#page-prev').click()
                    unchecked_id=page.locator('[data-select]:checked').first.get_attribute('data-select')
                    page.locator(f'[data-select="{unchecked_id}"]').uncheck()
                    expect(page.locator('#selected-count')).to_have_text('已选 9 / 10 件')
                    page.locator('#page-next').click()
                    next_id=page.locator('[data-select]').first.get_attribute('data-select')
                    page.locator(f'[data-select="{next_id}"]').check()
                    expect(page.locator('#selected-count')).to_have_text('已选 10 / 10 件')
                finally:browser.close()
        finally:server.shutdown();server.server_close();thread.join()

    def test_h5_pagination_refresh_and_delete_last_page_without_search(self):
        server=create_server(self.service,0)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(headless=True)
                try:
                    page=browser.new_page(viewport={'width':1440,'height':1000})
                    page.route('https://**/*',lambda route:route.abort())
                    page.goto(f'http://127.0.0.1:{server.server_port}')
                    expect(page.locator('#search')).to_have_count(0)
                    expect(page.locator('[data-select]')).to_have_count(10)
                    expect(page.locator('#page-prev')).to_be_disabled()
                    page.get_by_role('button',name='第6页',exact=True).click()
                    expect(page.locator('[data-select]')).to_have_count(1)
                    expect(page.locator('#page-next')).to_be_disabled()
                    with page.expect_response(lambda response:'/api/state' in response.url):
                        page.evaluate('refresh()')
                    expect(page.locator('#page-current')).to_have_text('第 6 / 6 页 · 每页10条')
                    page.once('dialog',lambda dialog:dialog.accept())
                    page.locator('[data-delete]').click()
                    expect(page.locator('#page-current')).to_have_text('第 5 / 5 页 · 每页10条')
                    expect(page.locator('[data-select]')).to_have_count(10)
                    expect(page.locator('#page-next')).to_be_disabled()
                    page.get_by_role('button',name='第1页',exact=True).click()
                    expect(page.locator('[data-select]')).to_have_count(10)
                    expect(page.locator('#page-current')).to_have_text('第 1 / 5 页 · 每页10条')
                    expect(page.locator('#page-prev')).to_be_disabled()
                finally:browser.close()
        finally:server.shutdown();server.server_close();thread.join()


class ChromeWindowTests(unittest.TestCase):
    def test_regular_profile_context_and_completed_tabs_are_preserved(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        with tempfile.TemporaryDirectory() as profile,sync_playwright() as pw:
            # A temporary bundled-Chromium profile stands in for a normal
            # signed-in default context; no user profile is read or launched.
            context=pw.chromium.launch_persistent_context(profile,channel='chromium',headless=True,
                        args=[f'--remote-debugging-port={port}'])
            original=context.pages[0];original.set_content('<title>untouched original</title>')
            context.add_cookies([{'name':'fixture','value':'synthetic','domain':'example.test','path':'/'}])
            def worker():
                with sync_playwright() as own_pw:
                    connection=own_pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}',no_defaults=True)
                    own_context=connection.contexts[0]
                    scope=ChromeWindow(connection,own_context)
                    first=scope.new_page();second=scope.new_page()
                    first.set_content('<title>completed fixture</title>')
                    session=own_context.new_cdp_session(first.raw)
                    try:first_id=session.send('Browser.getWindowForTarget')['windowId']
                    finally:session.detach()
                    session=own_context.new_cdp_session(second.raw)
                    try:self.assertEqual(session.send('Browser.getWindowForTarget')['windowId'],first_id)
                    finally:session.detach()
                    self.assertTrue(any(c['name']=='fixture' for c in own_context.cookies()))
                    scope.close(keep_pages=True)
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:pool.submit(worker).result()
                self.assertEqual(original.title(),'untouched original')
                self.assertEqual(len(context.pages),3) # original plus two review tabs
                self.assertTrue(any(p.title()=='completed fixture' for p in context.pages))
            finally:context.close()

    def test_five_local_cdp_windows_share_login_but_isolate_popups_and_inputs(self):
        # A clean headless TEST browser, never the user's installed Chrome.
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel='chromium',headless=True,args=[f'--remote-debugging-port={port}'])
            context=browser.new_context()
            original=context.new_page();original.set_content('<title>original fixture</title>')
            context.add_cookies([{'name':'fixture_session','value':'local-test-only','domain':'example.test','path':'/'}])
            barrier=threading.Barrier(5)
            def worker(number):
                with sync_playwright() as own_pw:
                    connection=own_pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}',no_defaults=True)
                    own_context=next(c for c in connection.contexts if any(p.title()=='original fixture' for p in c.pages))
                    scope=ChromeWindow(connection,own_context)
                    try:
                        page=scope.new_page()
                        page.set_content('<input id=title><input id=price><input type=file id=file><a id=popup target=_blank href="about:blank#child">child</a>')
                        barrier.wait(timeout=15)
                        for _ in range(3):
                            with ui_transaction(page):
                                page.locator('#title').fill(f'product-{number}')
                                page.keyboard.press('Tab')
                                page.locator('#price').fill(str(number*100))
                        self.assertEqual(page.locator('#title').input_value(),f'product-{number}')
                        self.assertEqual(page.locator('#price').input_value(),str(number*100))
                        received=[]
                        page.on('filechooser',lambda chooser:received.append(chooser.page is page))
                        with page.raw.expect_file_chooser(timeout=3000):
                            page.locator('#file').click()
                        self.assertEqual(received,[True])
                        with ui_transaction(page):page.locator('#popup').click()
                        page.wait_for_timeout(100)
                        self.assertEqual(len(scope.pages()),3) # root, own form, own child
                        target=own_context.new_cdp_session(page.raw)
                        try:
                            window_id=target.send('Browser.getWindowForTarget')['windowId']
                            info=target.send('Target.getTargetInfo')['targetInfo']
                        finally:target.detach()
                        cookie_session=connection.new_browser_cdp_session()
                        try:cookies=cookie_session.send('Storage.getCookies',{'browserContextId':info['browserContextId']})['cookies']
                        finally:cookie_session.detach()
                        self.assertTrue(any(c['name']=='fixture_session' for c in cookies))
                        # Reuse this SAME native window for the next product,
                        # and exercise the actual virtual SKU filling function.
                        next_page=scope.new_page()
                        next_page.set_content(virtual_fixture().replace('<thead>','<thead data-testid="beast-core-table-middle-thead">'))
                        rows=[{'specs':{'款式':s,'型号':m},'stock':number*100+i,
                               'group_price_cents':number*1000+i,'single_price_cents':number*2000+i}
                              for i,(s,m) in enumerate((s,m) for s in ['A','B'] for m in ['M1','M2','M3','M4'])]
                        result=fill_sku_table(next_page,{'product':{'skus':rows},'dimensions':{'款式':['A','B'],'型号':['M1','M2','M3','M4']}})
                        self.assertEqual(result['readback_count'],8)
                        session=own_context.new_cdp_session(next_page.raw)
                        try:self.assertEqual(session.send('Browser.getWindowForTarget')['windowId'],window_id)
                        finally:session.detach()
                        records=next_page.evaluate('records')
                        actual={(r['style'],r['model']):r for r in records}
                        for row in rows:
                            r=actual[(row['specs']['款式'],row['specs']['型号'])]
                            self.assertEqual(int(r['stock']),row['stock'])
                            self.assertEqual(round(float(r['group'])*100),row['group_price_cents'])
                            self.assertEqual(round(float(r['single'])*100),row['single_price_cents'])
                        self.assertFalse(next_page.evaluate('saved || published'))
                        return window_id
                    finally:
                        scope.close(keep_pages=False)
                        connection.close() # disconnect test client's connection only
            try:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    windows=list(pool.map(worker,range(1,6)))
                self.assertEqual(len(set(windows)),5)
                self.assertEqual(original.title(),'original fixture')
                self.assertEqual(len(context.pages),1)
            finally:browser.close()
