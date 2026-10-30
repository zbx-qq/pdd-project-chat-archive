"""Durable no-save retries on synthetic adapters, never a merchant connection."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from pdd_tool.core import ToolError,dumps
from pdd_tool.web_service import WebService
from tests.test_web import product


class FillRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        config=Path(self.temp.name)/'config.json'
        config.write_text(dumps({'merchant':{'expected_store_name':'fixture'},'image_hosts':['img.pddpic.com']}),encoding='utf-8')
        self.service=WebService(self.temp.name,config,start_worker=False)
        self.ids=[str(998001+i) for i in range(8)]
        with self.service.store() as store:
            for goods_id in self.ids:
                p=product(goods_id);p['category_id']='3045';store.save_product(p,self.temp.name)
                store.authorize(goods_id,'fixture','fixture','test')

    def tearDown(self):
        self.service.close();self.temp.cleanup()

    def queue(self,mode='fill',ids=None):
        preview=self.service.preview_merchant(ids or self.ids,mode)
        return self.service.commit_merchant(preview['preview_id'],True)['job_id']

    def job(self,job_id):return next(j for j in self.service.state()['jobs'] if j['id']==job_id)

    def adapter(self,hook):
        class Adapter:
            def __init__(own,store,*args):own.store=store
            def __enter__(own):return own
            def __exit__(own,*args):pass
            def perform(own,mode,plan,*,progress,guard):
                guard();progress({'current_stage':'skus','current_skus':{'filled_count':1,'expected_count':2}})
                return hook(own,mode,plan,progress,guard)
        return Adapter

    def test_cooldown_gives_other_items_slots_then_only_failed_item_retries(self):
        calls=[];lock=threading.Lock()
        def hook(adapter,mode,plan,*args):
            with lock:calls.append(plan['goods_id']);n=calls.count(plan['goods_id'])
            if plan['goods_id']==self.ids[0] and n==1:raise ToolError('FILL_SKU_CHANGED','fixture refresh')
            return {'fill':{'pending':[]}}
        self.service.merchant_factory=self.adapter(hook)
        job=self.queue()
        with patch('pdd_tool.web_service.RETRY_DELAYS',(.15,.2)):
            self.service.run_job(job)
        counts=Counter(calls)
        self.assertEqual(counts[self.ids[0]],2)
        self.assertTrue(all(counts[i]==1 for i in self.ids[1:]))
        self.assertGreater(calls.index(self.ids[0],1),5)
        first=self.job(job)['items'][0]
        self.assertEqual(first['state'],'filled');self.assertEqual(first['attempt_count'],2)
        self.assertEqual(len(first['result']['retry_history']),1)

    def test_exhausts_exactly_three_attempts_and_preserves_failures(self):
        calls=[]
        def hook(adapter,mode,plan,*args):
            calls.append(plan['goods_id']);raise ToolError('PRODUCT_FORM_UNCONFIRMED','fixture transition')
        self.service.merchant_factory=self.adapter(hook)
        job=self.queue(ids=self.ids[:1])
        with patch('pdd_tool.web_service.RETRY_DELAYS',(.01,.01)):self.service.run_job(job)
        item=self.job(job)['items'][0]
        self.assertEqual(len(calls),3);self.assertEqual(item['attempt_count'],3)
        self.assertEqual(item['state'],'failed');self.assertEqual(len(item['result']['retry_history']),2)
        self.assertIsNone(item['retry_at'])

    def test_validation_errors_never_retry(self):
        calls=[]
        def hook(adapter,mode,plan,*args):
            calls.append(1);raise ToolError('FILL_SPEC_CONFLICT','fixture duplicate')
        self.service.merchant_factory=self.adapter(hook)
        job=self.queue(ids=self.ids[:1]);self.service.run_job(job)
        self.assertEqual(len(calls),1)

    def test_cancel_during_cooldown_prevents_retry_and_delete_stays_blocked(self):
        calls=[]
        def hook(adapter,mode,plan,*args):
            calls.append(1);raise ToolError('FILL_UPLOAD_TIMEOUT','fixture timeout')
        self.service.merchant_factory=self.adapter(hook)
        job=self.queue(ids=self.ids[:1])
        with patch('pdd_tool.web_service.RETRY_DELAYS',(3,3)),ThreadPoolExecutor(1) as pool:
            future=pool.submit(self.service.run_job,job)
            deadline=time.monotonic()+5
            while self.job(job)['items'][0]['state']!='retry_wait' and time.monotonic()<deadline:time.sleep(.01)
            self.assertEqual(self.job(job)['items'][0]['state'],'retry_wait')
            with self.assertRaises(ToolError):self.service.delete_products(self.ids[:1],True)
            self.service.cancel(job);future.result(timeout=3)
        self.assertEqual(len(calls),1);self.assertEqual(self.job(job)['items'][0]['state'],'cancelled')

    def test_edit_during_cooldown_invalidates_old_plan_before_second_fill(self):
        calls=[]
        def hook(adapter,mode,plan,*args):
            calls.append(1)
            row=adapter.store.product(plan['goods_id']);row['title']='changed fixture'
            adapter.store.save_product(row,self.temp.name)
            raise ToolError('FILL_SKU_CHANGED','fixture refresh')
        self.service.merchant_factory=self.adapter(hook)
        job=self.queue(ids=self.ids[:1])
        with patch('pdd_tool.web_service.RETRY_DELAYS',(.01,.01)):self.service.run_job(job)
        self.assertEqual(len(calls),1)
        self.assertEqual(self.job(job)['items'][0]['code'],'MERCHANT_PREVIEW_STALE')

    def test_save_mode_does_not_retry_even_transient_errors(self):
        calls=[]
        def hook(adapter,mode,plan,progress,guard):
            calls.append(1);progress({'save_click_dispatched':True});raise ToolError('FILL_UPLOAD_TIMEOUT','fixture')
        self.service.merchant_factory=self.adapter(hook)
        job=self.queue('save',self.ids[:1]);self.service.run_job(job)
        self.assertEqual(len(calls),1);self.assertEqual(self.job(job)['items'][0]['attempt_count'],1)

    def test_restart_preserves_attempt_count_but_does_not_replay_waiting_retry(self):
        job=self.queue(ids=self.ids[:1])
        with self.service.store() as store:
            store.db.execute("UPDATE web_jobs SET state='running' WHERE id=?",(job,))
            store.db.execute("UPDATE web_items SET state='retry_wait',attempt_count=2,retry_at=? WHERE job_id=?",(time.time()+30,job))
            store.db.commit()
        self.service.close()
        self.service=WebService(self.temp.name,self.service.config_path,start_worker=False)
        item=self.job(job)['items'][0]
        self.assertEqual(item['state'],'interrupted')
        self.assertEqual(item['attempt_count'],2);self.assertIsNone(item['retry_at'])
        self.assertTrue(self.service.queue.empty())

    def test_h5_manual_retry_previews_only_failed_products_and_shows_timing(self):
        from playwright.sync_api import sync_playwright,expect
        from pdd_tool.web_server import create_server
        job=self.service._create_job('merchant_fill',[
            {'input':self.ids[0],'goods_id':self.ids[0],'state':'failed'},
            {'input':self.ids[1],'goods_id':self.ids[1],'state':'filled'},
            {'input':self.ids[2],'goods_id':self.ids[2],'state':'needs_review'}],{'plans':[{'store_name':'fixture'}]})['job_id']
        with self.service.store() as store:
            store.db.execute("UPDATE web_jobs SET state='completed_with_errors' WHERE id=?",(job,))
            store.db.execute('UPDATE web_items SET result_json=? WHERE job_id=? AND goods_id=?',
                (dumps({'fill':{'stage_seconds':{'skus':4.5}},'retry_history':[{'attempt':1,'stage':'skus','elapsed_seconds':5}]}),job,self.ids[0]))
            store.db.commit()
        server=create_server(self.service,0)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base=f'http://127.0.0.1:{server.server_port}';requests=[]
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(headless=True)
                try:
                    page=browser.new_page()
                    page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(base+'/') else route.abort())
                    page.on('request',lambda request:requests.append(json.loads(request.post_data)) if request.url==base+'/api/merchant/preview' else None)
                    page.goto(base)
                    page.locator('.job > summary').click()
                    expect(page.get_by_role('button',name='重试失败商品',exact=True)).to_be_visible()
                    page.locator('.task-result summary').first.click()
                    expect(page.locator('.task-result').first).to_contain_text('价格与库存：4.5秒')
                    page.get_by_role('button',name='重试失败商品',exact=True).click()
                    expect(page.locator('#draft-dialog')).to_be_visible()
                    expect(page.locator('#draft-content')).to_contain_text(self.ids[0])
                    self.assertEqual(requests[-1]['goods_ids'],self.ids[:1])
                    self.assertEqual(requests[-1]['mode'],'fill')
                finally:browser.close()
        finally:server.shutdown();server.server_close();thread.join()

    def test_retry_reuses_thread_owned_cdp_windows_with_other_clients_idle(self):
        import socket
        from playwright.sync_api import sync_playwright
        from pdd_tool.chrome_windows import ChromeWindow
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        counts=Counter();lock=threading.Lock()
        class Adapter:
            def __init__(own,*args):pass
            def __enter__(own):
                own.pw=sync_playwright().start()
                own.browser=own.pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}',no_defaults=True)
                ctx=next(c for c in own.browser.contexts if any(p.url=='about:blank#retry-owner' for p in c.pages))
                own.scope=ChromeWindow(own.browser,ctx)
                return own
            def __exit__(own,*args):
                try:own.scope.close(keep_pages=False)
                finally:own.pw.stop()
            def discard_failed_fill(own):own.last.close()
            def perform(own,mode,plan,*,progress,guard):
                guard();own.last=own.scope.new_page();own.last.set_content('<input id="quantity">')
                own.last.locator('#quantity').fill(plan['goods_id'])
                self.assertEqual(own.last.locator('#quantity').input_value(),plan['goods_id'])
                progress({'current_stage':'skus'})
                with lock:counts[plan['goods_id']]+=1;attempt=counts[plan['goods_id']]
                if plan['goods_id']==self.ids[0] and attempt==1:raise ToolError('FILL_SKU_CHANGED','fixture refresh')
                return {'fill':{'pending':[]}}
        self.service.merchant_factory=Adapter
        job=self.queue()
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True,args=[f'--remote-debugging-port={port}'])
            original=browser.new_context().new_page();original.goto('about:blank#retry-owner')
            try:
                with patch('pdd_tool.web_service.RETRY_DELAYS',(.1,.1)),ThreadPoolExecutor(1) as pool:
                    future=pool.submit(self.service.run_job,job)
                    deadline=time.monotonic()+25
                    while not future.done() and time.monotonic()<deadline:original.wait_for_timeout(25)
                    if not future.done():browser.close()
                    future.result(timeout=5)
                self.assertEqual(counts[self.ids[0]],2)
                self.assertTrue(all(counts[i]==1 for i in self.ids[1:]))
                self.assertTrue(all(i['state']=='filled' for i in self.job(job)['items']))
            finally:browser.close()


class PageIsolationTests(unittest.TestCase):
    def test_independent_page_transactions_overlap_and_do_not_bring_windows_forward(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from pdd_tool.chrome_windows import FocusPage
        owner=SimpleNamespace(page_locks={})
        raw=[MagicMock(),MagicMock()]
        pages=[FocusPage(p,owner) for p in raw]
        barrier=threading.Barrier(2)
        def operation(page):
            with page.ui_transaction():barrier.wait(timeout=2)
        with ThreadPoolExecutor(2) as pool:list(pool.map(operation,pages))
        for page in raw:page.bring_to_front.assert_not_called()
