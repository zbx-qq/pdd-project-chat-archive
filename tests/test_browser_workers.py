"""Connection reuse in fixed threads; fake clients or disposable local Chromium."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from pdd_tool.browser_workers import BrowserWorkers
from pdd_tool.core import ToolError, dumps, parse_link
from tests.test_web import product


class FakeBrowser:
    contexts = []
    def __init__(self):
        self.owner = threading.get_ident()
        self.connected = True
        self.close_calls = 0
    def is_connected(self):
        assert threading.get_ident() == self.owner
        return self.connected
    def new_browser_cdp_session(self):
        from unittest.mock import MagicMock
        assert threading.get_ident() == self.owner
        return MagicMock()
    def close(self):
        self.close_calls += 1


class BrowserWorkerTests(unittest.TestCase):
    def test_disconnected_collector_stops_before_recording_or_opening_source(self):
        from unittest.mock import MagicMock
        from pdd_tool.batch_browser import ExistingChromeCollector
        store=MagicMock();adapter=ExistingChromeCollector(store)
        adapter.browser=MagicMock();adapter.browser.is_connected.return_value=False
        adapter.window=MagicMock()
        with self.assertRaises(ToolError) as error:
            adapter.collect('https://mobile.yangkeduo.com/goods.html?goods_id=998001','fixture')
        self.assertEqual(error.exception.code,'CDP_CONNECTION_FAILED')
        store.add_link.assert_not_called();adapter.window.new_page.assert_not_called()

    def test_five_slots_reuse_connections_across_batches_and_disconnect_on_owner_threads(self):
        opened, closed = [], []
        lock = threading.Lock()
        @contextmanager
        def connector(endpoint):
            browser = FakeBrowser()
            with lock: opened.append(browser)
            try: yield browser
            finally:
                self.assertEqual(threading.get_ident(),browser.owner)
                with lock: closed.append(browser)
        pool=BrowserWorkers(5,connector)
        try:
            for _ in range(3):
                barrier=threading.Barrier(5)
                def task():
                    with pool.connection('chrome') as browser:
                        barrier.wait(timeout=5)
                        return id(browser),threading.get_ident()
                result=[f.result(timeout=10) for f in [pool.submit(i,task) for i in range(5)]]
                if not opened: self.fail('Fixture did not create clients')
                self.assertEqual(len(opened),5)
                self.assertEqual(len({r[1] for r in result}),5)
                self.assertFalse(closed)
                if _==0: initial=result
                else: self.assertEqual(result,initial)
        finally: pool.close()
        self.assertEqual(len(closed),5)
        self.assertTrue(all(b.close_calls==0 for b in opened))
        self.assertTrue(all(not w.thread.is_alive() for w in pool.workers.values()))

    def test_connection_failure_is_not_replayed_and_next_explicit_task_can_connect(self):
        attempts=[]
        @contextmanager
        def connector(endpoint):
            attempts.append(endpoint)
            if len(attempts)==1:raise ToolError('CDP_CONNECTION_FAILED','fixture authorization refused')
            yield FakeBrowser()
        pool=BrowserWorkers(1,connector)
        def task():
            with pool.connection('chrome') as browser:return browser.is_connected()
        try:
            with self.assertRaises(ToolError):pool.submit(0,task).result(timeout=5)
            self.assertEqual(len(attempts),1)
            self.assertTrue(pool.submit(0,task).result(timeout=5))
            self.assertEqual(len(attempts),2)
        finally:pool.close()

    def test_disconnected_client_reconnects_only_when_next_task_borrows(self):
        opened,closed=[],[]
        @contextmanager
        def connector(endpoint):
            browser=FakeBrowser();opened.append(browser)
            try:yield browser
            finally:closed.append(browser)
        pool=BrowserWorkers(1,connector)
        def task(disconnect=False):
            with pool.connection('chrome') as browser:
                if disconnect:browser.connected=False
                return id(browser)
        try:
            first=pool.submit(0,lambda:task(True)).result(timeout=5)
            self.assertEqual(len(opened),1)
            second=pool.submit(0,task).result(timeout=5)
            self.assertNotEqual(first,second)
            self.assertEqual(len(opened),2)
            self.assertEqual(len(closed),1)
        finally:pool.close()

    def test_borrow_outside_owner_is_rejected_without_connecting(self):
        from unittest.mock import MagicMock
        connector=MagicMock()
        pool=BrowserWorkers(1,connector)
        try:
            with self.assertRaises(RuntimeError),pool.connection('chrome'):pass
            connector.assert_not_called()
        finally:pool.close()


class BrowserWorkerIntegrationTests(unittest.TestCase):
    def test_h5_merchant_and_collection_batches_share_five_long_lived_local_clients(self):
        from playwright.sync_api import sync_playwright
        from pdd_tool.web_service import WebService
        from pdd_tool.merchant_batch import ExistingChromeMerchant
        from pdd_tool.batch_browser import ExistingChromeCollector
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        with tempfile.TemporaryDirectory() as folder,sync_playwright() as pw:
            root=Path(folder);config=root/'config.json'
            config.write_text(dumps({'merchant':{'expected_store_name':'fixture'},'image_hosts':['img.pddpic.com']}),encoding='utf-8')
            service=WebService(root,config,start_worker=False)
            errors=[]
            item_error=service._item_error
            def diagnose(store,item,error):
                import traceback
                errors.append(traceback.format_exc())
                item_error(store,item,error)
            service._item_error=diagnose
            ids=[str(998001+i) for i in range(5)]
            with service.store() as store:
                for goods in ids:
                    data=product(goods);data['category_id']='3045';store.save_product(data,folder)
                    store.authorize(goods,'fixture','synthetic only','test')
            context=pw.chromium.launch_persistent_context(str(root/'chrome-profile'),channel='chromium',
                        headless=True,args=[f'--remote-debugging-port={port}'])
            browser=context.browser
            context.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',body='<title>local fixture only</title>'))
            original=context.new_page();original.goto('https://mms.pinduoduo.com/fixture')
            source=context.new_page();source.goto('https://mobile.yangkeduo.com/fixture')
            context.add_cookies([{'name':'fixture_login','value':'local-only','domain':'example.test','path':'/'}])
            opened=[];closed=[];calls=Counter();lock=threading.Lock();barrier=threading.Barrier(5)
            @contextmanager
            def connector(endpoint):
                self.assertEqual(endpoint,'chrome')
                owner=threading.get_ident()
                with sync_playwright() as own:
                    client=own.chromium.connect_over_cdp(f'http://127.0.0.1:{port}',no_defaults=True)
                    with lock:opened.append(owner)
                    try:yield client
                    finally:
                        self.assertEqual(owner,threading.get_ident())
                        with lock:closed.append(owner)
            service.browser_workers.connector=connector
            def merchant(adapter,mode,plan,*,progress,guard):
                guard();barrier.wait(timeout=15)
                page=adapter.window.new_page()
                page.set_content('<input id="title"><script>window.saved=false;window.published=false</script>')
                page.locator('#title').fill(plan['goods_id'])
                self.assertEqual(page.locator('#title').input_value(),plan['goods_id'])
                self.assertTrue(any(c['name']=='fixture_login' for c in adapter.window.raw_context.cookies(['https://example.test'])))
                self.assertFalse(page.evaluate('saved||published'))
                with lock:calls[('fill',plan['goods_id'])]+=1
                return {'fill':{'pending':[]}}
            def collect(adapter,url,source):
                barrier.wait(timeout=15)
                goods=parse_link(url)['goods_id'];page=adapter.window.new_page()
                page.set_content('<title>collected local fixture</title>');page.close()
                data=product(goods);data['category_id']='3045';adapter.store.save_product(data,folder)
                with lock:calls[('collect',goods)]+=1
                return data
            def run(job):
                with ThreadPoolExecutor(1) as runner:
                    future=runner.submit(service.run_job,job)
                    deadline=time.monotonic()+40
                    while not future.done() and time.monotonic()<deadline:original.wait_for_timeout(25)
                    if not future.done():browser.close()
                    future.result(timeout=5)
                record=next(j for j in service.state()['jobs'] if j['id']==job)
                self.assertTrue(all(i['state'] in {'filled','collected'} for i in record['items']),(record,errors))
            try:
                with patch.object(ExistingChromeMerchant,'perform',new=merchant), \
                     patch.object(ExistingChromeCollector,'collect',new=collect), \
                     patch('pdd_tool.batch_browser.discover_chrome_endpoint',return_value='chrome'), \
                     patch.object(service.chrome,'require_endpoint',return_value='chrome'):
                    for _ in range(2):
                        preview=service.preview_merchant(ids,'fill')
                        run(service.commit_merchant(preview['preview_id'],True)['job_id'])
                        self.assertEqual(len(opened),5)
                        self.assertFalse(closed)
                    run(service.collect(['https://mobile.yangkeduo.com/goods.html?goods_id='+g for g in ids])['job_id'])
                    self.assertEqual(len(opened),5)
                    self.assertFalse(closed)
                self.assertTrue(all(calls[('fill',g)]==2 and calls[('collect',g)]==1 for g in ids))
                service.close()
                self.assertEqual(len(closed),5)
                self.assertTrue(browser.is_connected())
                self.assertEqual(original.title(),'local fixture only')
                self.assertTrue(any(c['name']=='fixture_login' for c in context.cookies(['https://example.test'])))
            finally:service.close();browser.close()
