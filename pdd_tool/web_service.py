"""Local H5 application service: durable batch jobs, edits and reviewed drafts."""
from __future__ import annotations

import contextlib
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

from .batch_browser import ExistingChromeCollector, STOP_CODES
from .core import Store, ToolError, cents, digest, dumps, edit_product, missing_fields, now, parse_link, read_json, write_json
from .merchant_batch import ExistingChromeMerchant

MAX_BATCH = 50
MAX_WINDOWS = 5

MERCHANT_STOPS = STOP_CODES | {'MERCHANT_ACCESS_STOPPED', 'DRAFT_LIST_ACCESS_STOPPED',
    'DRAFT_REOPEN_ACCESS_STOPPED', 'DRAFT_STORE_MISMATCH', 'FILL_STORE_MISMATCH', 'JOB_CANCELLED',
    'BATCH_STOPPED', 'WINDOW_CREATE_FAILED', 'MERCHANT_CONTEXT_AMBIGUOUS'}


SCHEMA = '''
CREATE TABLE IF NOT EXISTS web_jobs (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, meta_json TEXT NOT NULL,
 cancel_requested INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS web_items (
 id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES web_jobs(id), position INTEGER NOT NULL,
 input TEXT NOT NULL, goods_id TEXT, state TEXT NOT NULL, code TEXT, message TEXT NOT NULL DEFAULT '',
 result_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS web_previews (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, expires REAL NOT NULL, payload_json TEXT NOT NULL);
'''


def clean_link(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise ToolError('INVALID_LINK', '商品链接格式不正确。')
    value = value.strip().strip('，。；,;')
    link = parse_link(value)
    # Retain the actual product/share identifiers, omit tracking/person identifiers.
    query = {key:value for key,value in [('goods_id',link['goods_id']),('ps',link['share_code'])] if value}
    parts = urlsplit(value)
    return urlunsplit(('https','mobile.yangkeduo.com',parts.path,urlencode(query),''))


def selected_ids(values):
    if not isinstance(values, list) or not values or len(values) > MAX_BATCH:
        raise ToolError('SELECTION_REQUIRED', '请勾选1至50个商品。')
    if any(not isinstance(value,str) or not re.fullmatch(r'[1-9]\d{0,24}',value) for value in values):
        raise ToolError('INVALID_GOODS_ID','选中的商品ID不合法。')
    return list(dict.fromkeys(values))


def product_card(row):
    original = json.loads(row['source_json'])
    product = json.loads(row['edited_json']) if row['edited_json'] else original
    skus = product.get('skus') or []
    def prices(key):
        values = [sku[key] for sku in skus if type(sku.get(key)) is int]
        return [min(values),max(values)] if values else None
    return {'goods_id':row['goods_id'], 'title':product.get('title'),
            'original_title':original.get('title'), 'image':(product.get('main_images') or [None])[0],
            'sku_count':len(skus), 'edited':bool(row['edited_json']),
            'group_price_range':prices('group_price_cents') or prices('price_cents'),
            'single_price_range':prices('single_price_cents'),
            'stock_total':sum(sku['stock'] for sku in skus if type(sku.get('stock')) is int),
            'missing_stock_count':sum(sku.get('stock') is None for sku in skus),
            'missing':product.get('missing') or [], 'captured_at':row['captured_at']}


def merchant_progress_message(report):
    fill=report.get('fill',report)
    names={'check_blank_form':'检查目标店铺与空白表单','main_images':'上传主图','title':'填写标题',
           'detail_images':'上传详情图','review_settings':'填写属性和发货设置','specifications':'填写规格',
           'sku_images':'上传并核验规格图片','skus':'填写并核对价格库存','stopped_for_review':'填写结束，等待检查',
           'download_images':'下载商品图片','submitting':'已派发一次保存，正在查找草稿',
           'saved_unverified':'已找到草稿，正在重新打开核验','verified':'草稿核验通过'}
    message=names.get(fill.get('current_stage') or fill.get('status'),fill.get('message') or '正在处理商品。')
    skus=fill.get('current_skus') or {}
    if fill.get('current_stage')=='skus' and skus:
        message+=f'：填写{skus.get("filled_count",0)}，核对{skus.get("readback_count",0)}/{skus.get("expected_count",0)}条'
    upload=fill.get('current_upload') or {}
    if fill.get('current_stage') in ('main_images','detail_images') and upload:
        message+=f'：预览{upload.get("preview_count",0)}/{upload.get("expected_count",0)}张'
    return message


def apply_rules(base, rules):
    if not isinstance(rules,dict):
        raise ToolError('EDIT_RULES_INVALID','修改规则格式不正确。')
    allowed={'title_enabled','template','limit','prefix','suffix','models','dimension','group_price','single_price','stock','rename','new_image'}
    if set(rules)-allowed:
        raise ToolError('EDIT_RULES_INVALID','包含不支持的修改项。')
    limit=rules.get('limit',60)
    if type(limit) is not int or limit not in {30,60}:
        raise ToolError('TITLE_LIMIT','标题长度请选择30或60。')
    models=rules.get('models',[])
    rename=rules.get('rename',{})
    if (not isinstance(models,list) or len(models)>100 or any(not isinstance(m,str) or len(m)>100 for m in models)
        or not isinstance(rename,dict) or any(not isinstance(k,str) or not isinstance(v,str) or not v.strip() for k,v in rename.items())):
        raise ToolError('EDIT_RULES_INVALID','型号或规格替换内容不正确。')
    for key in ['template','prefix','suffix','dimension','new_image']:
        if key in rules and (not isinstance(rules[key],str) or len(rules[key])>1000):
            raise ToolError('EDIT_RULES_INVALID','标题或规格文字不正确。')
    if 'title_enabled' in rules and type(rules['title_enabled']) is not bool:
        raise ToolError('EDIT_RULES_INVALID','标题修改开关格式不正确。')
    price=rules.get('group_price')
    stock=rules.get('stock')
    if price is not None:cents(price)
    if rules.get('single_price') is not None:cents(rules['single_price'])
    if stock is not None and (type(stock) is not int or stock<0):
        raise ToolError('INVALID_STOCK','库存必须是非负整数。')
    new_image=rules.get('new_image') or None
    if new_image:
        p=urlsplit(new_image)
        if p.scheme!='https' or not p.hostname or p.username or p.password:
            raise ToolError('INVALID_IMAGE','新增型号图片需要有效的HTTPS地址。')
    template=(rules.get('template') or '{prefix}{original}{suffix}') if rules.get('title_enabled',False) else '{original}'
    edited=edit_product(base,template=template,limit=limit,
                        values={'prefix':rules.get('prefix',''),'suffix':rules.get('suffix','')},
                        models=models,model_dimension=rules.get('dimension') or '型号',
                        price=price,stock=stock,rename=rename,new_image=new_image)
    if not rules.get('title_enabled',False):
        edited['title']=base['title']
        if 'title_rule' in base:edited['title_rule']=copy.deepcopy(base['title_rule'])
        else:edited.pop('title_rule',None)
    if rules.get('single_price') is not None:
        for sku in edited['skus']:sku['single_price_cents']=cents(rules['single_price'])
    # Source spec IDs for a new model must not retain the old model's value ID.
    for sku in edited['skus']:
        if sku.get('is_new') and sku.get('source_spec_ids',{}).get(rules.get('dimension') or '型号'):
            sku['source_spec_ids'][rules.get('dimension') or '型号']['value_id']=None
    edited['missing']=missing_fields(edited)
    return edited


class WebService:
    def __init__(self, data, config=None, *, collector_factory=ExistingChromeCollector,
                 merchant_factory=ExistingChromeMerchant, start_worker=True):
        self.data=Path(data).resolve()
        self.config_path=Path(config).resolve() if config else self.data.parent/'config.local.json'
        self.collector_factory=collector_factory
        self.merchant_factory=merchant_factory
        self.queue=queue.Queue()
        self.stopping=threading.Event()
        with self.store() as store:
            store.db.executescript(SCHEMA)
            store.db.execute("UPDATE web_jobs SET state='interrupted',updated_at=? WHERE state IN ('queued','running')",(now(),))
            store.db.execute("UPDATE web_items SET state='interrupted',code='SERVER_RESTARTED',message='服务重启，未自动重试。' WHERE state IN ('queued','running')")
            store.db.commit()
        self.thread=None
        if start_worker:
            self.thread=threading.Thread(target=self._worker,name='pdd-batch-worker',daemon=True)
            self.thread.start()

    @contextlib.contextmanager
    def store(self):
        store=Store(self.data)
        try:yield store
        finally:store.close()

    def profile(self):
        return read_json(self.config_path) if self.config_path.is_file() else {}

    def capabilities(self):
        profile=self.profile()
        merchant=profile.get('merchant',{})
        name=merchant.get('expected_store_name') or ''
        ready=isinstance(name,str) and bool(name.strip())
        return {'max_batch':MAX_BATCH,'max_windows':MAX_WINDOWS,'collect':True,'batch_edit':True,'merchant_fill':ready,'draft_ready':ready,
                'draft_message':'已接入原Chrome填写、检查及保存回读。保存回读仍待实店验证；默认可先只填写。'
                                if ready else '草稿保存尚未接通：请先配置目标店铺名称。',
                'store_name':name if ready else '', 'store_id':'browser-shop-name:'+name if ready else '',
                'shipping_templates':[{'id':'preserve','name':'沿用商家页面当前选中的运费模板'}] if ready else [],
                'dispatch_values':['48小时发货及揽收'] if ready else []}

    def state(self):
        with self.store() as store:
            products=[product_card(r) for r in store.db.execute('SELECT * FROM products ORDER BY captured_at DESC')]
            assets={r['goods_id']:r['n'] for r in store.db.execute('SELECT goods_id,COUNT(*) AS n FROM assets GROUP BY goods_id')}
            rights={r['goods_id']:r['store_name'] for r in store.db.execute('SELECT goods_id,store_name FROM rights')}
            for product in products:
                product['downloaded_image_count']=assets.get(product['goods_id'],0)
                product['authorized_store']=rights.get(product['goods_id'],'')
            drafts=[dict(r) for r in store.db.execute('SELECT id,store_id,goods_id,state,remote_id,error,updated_at FROM drafts ORDER BY id DESC')]
            jobs=[]
            for r in store.db.execute('SELECT * FROM web_jobs ORDER BY created_at DESC,rowid DESC LIMIT 30'):
                item=dict(r);metadata=json.loads(item.pop('meta_json'));item['items']=[]
                item['store_name']=(metadata.get('plans') or [{}])[0].get('store_name','')
                for i in store.db.execute('SELECT * FROM web_items WHERE job_id=? ORDER BY position',(r['id'],)):
                    entry=dict(i);entry['result']=json.loads(entry.pop('result_json'));item['items'].append(entry)
                jobs.append(item)
        return {'products':products,'drafts':drafts,'jobs':jobs,'capabilities':self.capabilities(),
                'counts':{'products':len(products),'edited':sum(p['edited'] for p in products),
                          'verified':sum(d['state']=='verified' for d in drafts)}}

    def product(self, goods_id):
        selected_ids([goods_id])
        with self.store() as store:
            row=store.db.execute('SELECT * FROM products WHERE goods_id=?',(goods_id,)).fetchone()
            if not row:raise ToolError('PRODUCT_NOT_FOUND','没有找到该商品。')
            rights=store.db.execute('SELECT store_name FROM rights WHERE goods_id=?',(goods_id,)).fetchone()
            assets=store.db.execute('SELECT COUNT(*) FROM assets WHERE goods_id=?',(goods_id,)).fetchone()[0]
            return {'original':json.loads(row['source_json']),
                    'current':json.loads(row['edited_json'] or row['source_json']), 'edited':bool(row['edited_json']),
                    'authorized_store':rights['store_name'] if rights else '', 'downloaded_image_count':assets}

    def _create_job(self,kind,inputs,meta):
        job_id=uuid.uuid4().hex
        with self.store() as store:
            store.db.execute('INSERT INTO web_jobs(id,kind,state,meta_json,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                             (job_id,kind,'queued',dumps(meta),now(),now()))
            for index,item in enumerate(inputs):
                store.db.execute('INSERT INTO web_items(job_id,position,input,goods_id,state,code,message) VALUES(?,?,?,?,?,?,?)',
                                 (job_id,index,item['input'],item.get('goods_id'),item.get('state','queued'),item.get('code'),item.get('message','')))
            store.db.commit()
        self.queue.put(job_id)
        return {'job_id':job_id,'item_count':len(inputs)}

    def collect(self,urls,source='external'):
        if source not in {'own','external'}:raise ToolError('INVALID_SOURCE','请选择本店或外部商品。')
        if isinstance(urls,str):urls=[u for u in re.split(r'[\s，,；;]+',urls.strip()) if u]
        if not isinstance(urls,list) or not urls or len(urls)>MAX_BATCH:
            raise ToolError('LINK_LIMIT','每批请输入1至50条商品链接。')
        items=[];seen=set()
        for value in urls:
            try:
                clean=clean_link(value)
                duplicate=clean in seen;seen.add(clean)
                items.append({'input':clean,'state':'skipped' if duplicate else 'queued',
                              'message':'同批重复链接，已跳过。' if duplicate else ''})
            except (ToolError,ValueError) as error:
                items.append({'input':'无效链接','state':'failed','code':getattr(error,'code','INVALID_LINK'),
                              'message':str(error) if isinstance(error,ToolError) else '商品链接格式不正确。'})
        return self._create_job('collect',items,{'source':source})

    def cancel(self,job_id):
        with self.store() as store:
            row=store.db.execute('SELECT kind,state FROM web_jobs WHERE id=?',(job_id,)).fetchone()
            if not row:raise ToolError('JOB_NOT_FOUND','任务不存在。')
            store.db.execute('UPDATE web_jobs SET cancel_requested=1,updated_at=? WHERE id=?',(now(),job_id));store.db.commit()
        return {'requested':True,'message':'将在当前商品操作结束后停止；已完成的结果会保留。'}

    def retry(self,job_id):
        with self.store() as store:
            row=store.db.execute('SELECT * FROM web_jobs WHERE id=?',(job_id,)).fetchone()
            if not row or row['kind']!='collect':
                raise ToolError('RETRY_NOT_ALLOWED','只能重试失败的采集；草稿结果不明时不能自动重建。')
            if row['state'] in {'running','queued'}:raise ToolError('JOB_RUNNING','请等待任务结束。')
            urls=[r['input'] for r in store.db.execute("SELECT input FROM web_items WHERE job_id=? AND state IN ('failed','blocked','interrupted','cancelled')",(job_id,)) if r['input']!='无效链接']
            if not urls:raise ToolError('NOTHING_TO_RETRY','没有可重试的链接。')
        return self.collect(urls,json.loads(row['meta_json'])['source'])

    def preview_edits(self,ids,rules):
        ids=selected_ids(ids);records=[];errors=[]
        with self.store() as store:
            for goods_id in ids:
                try:
                    row=store.db.execute('SELECT * FROM products WHERE goods_id=?',(goods_id,)).fetchone()
                    if not row:raise ToolError('PRODUCT_NOT_FOUND','商品不存在。')
                    base=json.loads(row['edited_json'] or row['source_json'])
                    edited=apply_rules(base,rules)
                    records.append({'goods_id':goods_id,'revision':digest([row['source_hash'],row['edited_json']]),
                                    'before':base,'after':edited})
                except (ToolError,ValueError) as error:
                    errors.append({'goods_id':goods_id,'code':getattr(error,'code','EDIT_INVALID'), 'message':str(error)})
            preview_id=uuid.uuid4().hex
            store.db.execute('INSERT INTO web_previews VALUES(?,?,?,?,?)',(preview_id,'edit','pending',time.time()+1800,dumps(records)));store.db.commit()
        return {'preview_id':preview_id,'items':[{'goods_id':r['goods_id'],'before_title':r['before']['title'],
                'after_title':r['after']['title'],'before_skus':len(r['before']['skus']),
                'after_skus':len(r['after']['skus']),'missing':r['after']['missing']} for r in records], 'errors':errors}

    def _preview(self,store,preview_id,kind):
        row=store.db.execute('SELECT * FROM web_previews WHERE id=?',(preview_id,)).fetchone()
        if not row or row['kind']!=kind or row['state']!='pending' or row['expires']<time.time():
            raise ToolError('PREVIEW_EXPIRED','预览已过期或已经使用，请重新预览。')
        return json.loads(row['payload_json'])

    def apply_edits(self,preview_id):
        with self.store() as store:
            store.db.execute('BEGIN IMMEDIATE')
            try:
                records=self._preview(store,preview_id,'edit')
                if not records:raise ToolError('NO_VALID_EDITS','没有可以应用的修改。')
                for record in records:
                    row=store.db.execute('SELECT source_hash,edited_json FROM products WHERE goods_id=?',(record['goods_id'],)).fetchone()
                    if not row or digest([row['source_hash'],row['edited_json']])!=record['revision']:
                        raise ToolError('EDIT_STALE','商品在预览后发生变化，请重新预览；本批没有应用修改。')
                for record in records:
                    store.db.execute('UPDATE products SET edited_json=? WHERE goods_id=?',(dumps(record['after']),record['goods_id']))
                store.db.execute("UPDATE web_previews SET state='applied' WHERE id=?",(preview_id,));store.db.commit()
            except BaseException:
                store.db.rollback();raise
            store.event('web-batch-edit','SAVED_LOCAL',goods_ids=[r['goods_id'] for r in records])
        return {'applied':len(records),'goods_ids':[r['goods_id'] for r in records], 'remote_modified':False}

    def reset_edits(self,ids):
        ids=selected_ids(ids)
        with self.store() as store:
            with store.db:
                for goods_id in ids:store.db.execute('UPDATE products SET edited_json=NULL WHERE goods_id=?',(goods_id,))
        return {'reset':len(ids)}

    def _merchant_revision(self,store,goods_id):
        row=store.db.execute('SELECT source_hash,edited_json FROM products WHERE goods_id=?',(goods_id,)).fetchone()
        if not row:raise ToolError('PRODUCT_NOT_FOUND','商品不存在。')
        rights=store.db.execute('SELECT * FROM rights WHERE goods_id=?',(goods_id,)).fetchone()
        return digest([row['source_hash'],row['edited_json'],dict(rights) if rights else None,
                       self.capabilities()['store_name'],self.profile().get('image_hosts',[])])

    def preview_merchant(self,ids,mode,authorize=False):
        from .merchant_fill import prepare_product
        from .merchant_review import review_plan
        if mode not in {'fill','check','save'}:raise ToolError('MERCHANT_MODE_INVALID','请选择填写、检查或保存草稿。')
        if type(authorize) is not bool:raise ToolError('INVALID_INPUT','素材授权选项格式不正确。')
        ids=selected_ids(ids);plans=[];errors=[];capability=self.capabilities()
        with self.store() as store:
            for goods_id in ids:
                try:
                    if not capability['draft_ready']:
                        raise ToolError('DRAFT_ADAPTER_NOT_READY',capability['draft_message'])
                    if authorize:
                        if not store.db.execute('SELECT 1 FROM products WHERE goods_id=?',(goods_id,)).fetchone():
                            raise ToolError('PRODUCT_NOT_FOUND','商品不存在。')
                        rights=store.db.execute('SELECT store_name FROM rights WHERE goods_id=?',(goods_id,)).fetchone()
                        if not rights or rights['store_name']!=capability['store_name']:
                            store.authorize(goods_id,capability['store_name'],'H5中确认所选商品及图片可用于目标店铺','本机用户')
                    existing=store.db.execute('SELECT state FROM drafts WHERE goods_id=? AND store_id=?',(goods_id,capability['store_id'])).fetchone()
                    if mode!='check' and existing:raise ToolError('DRAFT_ALREADY_ATTEMPTED','已有草稿或保存尝试，请点重新核验，不重复创建。')
                    prepared=prepare_product(self.data,goods_id,capability['store_name'],edited=True,require_assets=False)
                    if prepared['missing_asset_urls'] and mode!='check' and not self.profile().get('image_hosts'):
                        raise ToolError('IMAGE_HOSTS_REQUIRED','图片还未缓存，且没有配置可下载的图片域名。')
                    plans.append({'goods_id':goods_id,'store_name':capability['store_name'],'mode':mode,
                                  'product':prepared['product'],'settings':review_plan(prepared),
                                  'missing_image_count':len(prepared['missing_asset_urls']),
                                  'revision':self._merchant_revision(store,goods_id)})
                except ToolError as error:errors.append({'goods_id':goods_id,'code':error.code,'message':str(error)})
            preview_id=uuid.uuid4().hex
            store.db.execute('INSERT INTO web_previews VALUES(?,?,?,?,?)',(preview_id,'merchant','pending',time.time()+1800,dumps({'mode':mode,'plans':plans})));store.db.commit()
        return {'preview_id':preview_id, 'items':plans, 'errors':errors,
                'mode':mode,'message':{'fill':'按当前修改稿批量填写，结束后停在页面，不保存。',
                                      'check':'只检查匹配的已填写页面，不修改、不保存。',
                                      'save':'已有填写页就检查后保存；没有则先填写。每条只保存一次，再重新打开核验。'}[mode]}

    def preview_drafts(self,ids,shipping='',dispatch=''):
        return self.preview_merchant(ids,'save')

    def commit_merchant(self,preview_id,confirmed):
        if confirmed is not True:raise ToolError('CONFIRMATION_REQUIRED','请先核对本批商品和操作。')
        with self.store() as store:
            store.db.execute('BEGIN IMMEDIATE')
            try:
                preview=self._preview(store,preview_id,'merchant');plans=preview['plans'];mode=preview['mode']
                if not plans:raise ToolError('NO_READY_DRAFTS','当前没有通过本机预检的商品，未提交。')
                for plan in plans:
                    if self._merchant_revision(store,plan['goods_id'])!=plan['revision']:
                        raise ToolError('MERCHANT_PREVIEW_STALE','预览后商品、授权或店铺设置发生变化，请重新预检；本批未开始。')
                job_id=uuid.uuid4().hex
                kind={'fill':'merchant_fill','check':'merchant_check','save':'draft'}[mode]
                store.db.execute('INSERT INTO web_jobs(id,kind,state,meta_json,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                                 (job_id,kind,'queued',dumps({'mode':mode,'plans':plans}),now(),now()))
                for index,plan in enumerate(plans):
                    store.db.execute('INSERT INTO web_items(job_id,position,input,goods_id,state) VALUES(?,?,?,?,?)',
                                     (job_id,index,plan['goods_id'],plan['goods_id'],'queued'))
                store.db.execute("UPDATE web_previews SET state='submitted' WHERE id=?",(preview_id,));store.db.commit()
            except BaseException:
                store.db.rollback();raise
        self.queue.put(job_id)
        return {'job_id':job_id,'item_count':len(plans),'mode':mode}

    def commit_drafts(self,preview_id,confirmed):
        with self.store() as store:
            preview=self._preview(store,preview_id,'merchant')
            if preview['mode']!='save':raise ToolError('MERCHANT_MODE_INVALID','这个预览不是保存草稿操作。')
        return self.commit_merchant(preview_id,confirmed)

    def queue_verify(self,ids):
        ids=selected_ids(ids)
        with self.store() as store:
            items=[];plans=[];capability=self.capabilities()
            for goods_id in ids:
                row=store.db.execute('SELECT id,remote_url FROM drafts WHERE goods_id=? AND store_id=? ORDER BY id DESC LIMIT 1',
                                     (goods_id,capability['store_id'])).fetchone()
                row=row if row and row['remote_url'] else None
                items.append({'input':goods_id,'goods_id':goods_id,'state':'queued' if row else 'failed',
                              'code':None if row else 'DRAFT_NOT_FOUND','message':'' if row else '没有已确认的草稿链接；保存结果不明时不能重新创建。'})
                if row:plans.append({'goods_id':goods_id,'local_draft_id':row['id'],'store_name':capability['store_name']})
        return self._create_job('verify',items,{'mode':'verify','plans':plans})

    def _item(self,store,item_id,state,*,goods_id=None,code=None,message='',result=None):
        store.db.execute('UPDATE web_items SET state=?,goods_id=COALESCE(?,goods_id),code=?,message=?,result_json=? WHERE id=?',
                         (state,goods_id,code,message,dumps(result or {}),item_id));store.db.commit()

    def _cancelled(self,store,job_id):
        return self.stopping.is_set() or bool(store.db.execute('SELECT cancel_requested FROM web_jobs WHERE id=?',(job_id,)).fetchone()[0])

    def _job_cancelled(self,job_id):
        with self.store() as store:return self._cancelled(store,job_id)

    def run_job(self,job_id):
        with self.store() as store:
            job=store.db.execute('SELECT * FROM web_jobs WHERE id=?',(job_id,)).fetchone()
            if not job or job['state']!='queued':return
            meta=json.loads(job['meta_json'])
            store.db.execute("UPDATE web_jobs SET state='running',updated_at=? WHERE id=?",(now(),job_id));store.db.commit()
            try:
                if self._cancelled(store,job_id):return
                items=[dict(r) for r in store.db.execute("SELECT * FROM web_items WHERE job_id=? AND state='queued' ORDER BY position",(job_id,))]
                if items and job['kind']=='collect':
                    self._run_collect(store,job,items,meta)
                elif items:
                    self._run_merchant(store,job,items,meta)
            except Exception as error:
                code=getattr(error,'code',type(error).__name__)
                message=str(error) if isinstance(error,ToolError) else '操作停止，错误类型：'+type(error).__name__
                store.db.execute("UPDATE web_items SET state=?,code=?,message=? WHERE job_id=? AND state IN ('queued','running')",
                                 ('cancelled' if code=='JOB_CANCELLED' else 'blocked',code,message,job_id));store.db.commit()
            finally:
                cancelled=self._cancelled(store,job_id)
                if cancelled:
                    store.db.execute("UPDATE web_items SET state='cancelled',message='任务已停止，已完成的数据保留。' WHERE job_id=? AND state='queued'",(job_id,))
                errors=store.db.execute("SELECT COUNT(*) FROM web_items WHERE job_id=? AND state IN ('failed','blocked','interrupted','needs_review')",(job_id,)).fetchone()[0]
                state='cancelled' if cancelled else 'completed_with_errors' if errors else 'completed'
                store.db.execute('UPDATE web_jobs SET state=?,updated_at=? WHERE id=?',(state,now(),job_id));store.db.commit()

    def _item_error(self,store,item,error):
        row=store.db.execute('SELECT result_json FROM web_items WHERE id=?',(item['id'],)).fetchone()
        self._item(store,item['id'],'cancelled' if getattr(error,'code',None)=='JOB_CANCELLED' else 'blocked' if getattr(error,'code',None) in MERCHANT_STOPS else 'failed',
                   code=getattr(error,'code',type(error).__name__),
                   message=str(error) if isinstance(error,ToolError) else '操作失败，错误类型：'+type(error).__name__,
                   result=json.loads(row['result_json']) if row else {})

    def _parallel(self, items, worker, cancelled):
        """Admit at most five items. A vacancy admits one next queued item.

        Playwright connections and SQLite handles are created inside worker,
        never shared across executor threads. Fatal errors stop admission first;
        already dispatched saves may finish their read-only verification.
        """
        stop=threading.Event(); errors=[]; admission=threading.Lock()
        remaining=iter(items)
        def run_slot():
            # One connection/window and one DB handle per executor thread,
            # reused for subsequent items; all created AND closed on that thread.
            resources={}
            with contextlib.ExitStack() as stack:
                while True:
                    with admission:
                        if stop.is_set():return
                        if cancelled():stop.set();return
                        item=next(remaining,None)
                        if item is None:return
                    try:worker(item,stop,stack,resources)
                    except Exception as error:
                        with admission:
                            if not errors:errors.append(error)
                            elif getattr(errors[0],'code',None)=='BATCH_STOPPED':errors[0]=error
                            stop.set()
                        return
        with ThreadPoolExecutor(max_workers=MAX_WINDOWS,thread_name_prefix='pdd-window') as pool:
            futures=[pool.submit(run_slot) for _ in range(min(MAX_WINDOWS,len(items)))]
            for future in futures:future.result()
        if errors:raise errors[0]

    def _run_collect(self,coordinator,job,items,meta):
        seen=set(); seen_lock=threading.Lock()
        def worker(item,stop,stack,resources):
            if 'store' not in resources:resources['store']=stack.enter_context(self.store())
            store=resources['store']
            if self._cancelled(store,job['id']) or stop.is_set():return
            known=store.db.execute('SELECT goods_id FROM links WHERE original_url=?',(item['input'],)).fetchone()
            with seen_lock:
                if known and known['goods_id'] in seen:
                    self._item(store,item['id'],'skipped',goods_id=known['goods_id'],message='同批链接指向已采集商品，已合并。')
                    return
            self._item(store,item['id'],'running',message='正在读取商品。')
            try:
                if 'collector' not in resources:resources['collector']=stack.enter_context(self.collector_factory(store))
                collector=resources['collector']
                if self._cancelled(store,job['id']) or stop.is_set():
                    raise ToolError('JOB_CANCELLED' if self._cancelled(store,job['id']) else 'BATCH_STOPPED','后续采集已停止。')
                product=collector.collect(item['input'],meta['source'])
                goods_id=product['goods_id']
                with seen_lock:
                    duplicate=goods_id in seen;seen.add(goods_id)
                self._item(store,item['id'],'skipped' if duplicate else 'collected',goods_id=goods_id,
                           message='同批分享链接指向已采集商品，已合并。' if duplicate else '商品数据已采集。',
                           result={'sku_count':len(product.get('skus') or [])})
            except Exception as error:
                fatal=getattr(error,'code',None) in STOP_CODES|MERCHANT_STOPS
                if fatal:stop.set()
                self._item_error(store,item,error)
                if fatal:raise
        self._parallel(items,worker,lambda:self._job_cancelled(job['id']))

    def _run_merchant(self,coordinator,job,items,meta):
        capability=self.capabilities()
        if not capability['draft_ready']:raise ToolError('DRAFT_ADAPTER_NOT_READY',capability['draft_message'])
        plans={p['goods_id']:p for p in meta.get('plans',[])}
        mode=meta.get('mode')
        def worker(item,stop,stack,resources):
            if 'store' not in resources:resources['store']=stack.enter_context(self.store())
            store=resources['store']
            if self._cancelled(store,job['id']) or stop.is_set():return
            clicked=False
            self._item(store,item['id'],'running',message={'fill':'正在填写到商家后台，不保存。',
                'check':'正在检查已填写页面。','save':'正在准备商品并保存草稿。','verify':'正在重新打开已记录的草稿。'}.get(mode,'正在操作。'))

            def guard():
                if self._cancelled(store,job['id']):raise ToolError('JOB_CANCELLED','已停止后续操作；没有再次点击保存。')
                if stop.is_set():raise ToolError('BATCH_STOPPED','本批已停止接收新商品。')
                plan=plans[item['goods_id']]
                if plan['store_name']!=self.capabilities()['store_name']:
                    raise ToolError('MERCHANT_PREVIEW_STALE','目标店铺已变化，本批停止。')
                if mode!='verify' and self._merchant_revision(store,item['goods_id'])!=plan['revision']:
                    raise ToolError('MERCHANT_PREVIEW_STALE','商品或设置在排队/填写期间发生变化，本条停止，没有继续保存。')

            def progress(report):
                nonlocal clicked
                clicked=clicked or bool(report.get('save_click_dispatched'))
                if not clicked:guard()
                message=merchant_progress_message(report)
                self._item(store,item['id'],'running',message=message,result=report)
                write_json(self.data/'web-merchant'/job['id']/f'{item["goods_id"]}.json',report)
            try:
                guard()
                if 'merchant' not in resources:
                    resources['merchant']=stack.enter_context(self.merchant_factory(store,capability['store_name'],self.profile().get('image_hosts',[])))
                merchant=resources['merchant']
                guard()
                result=merchant.perform(mode,plans[item['goods_id']],progress=progress,guard=guard)
                fill=result.get('fill',result)
                if mode=='fill':
                    pending=fill.get('pending',[])
                    state='needs_review' if pending else 'filled'
                    message=f'已填写，{len(pending)}项待检查；尚未保存。' if pending else '已填写，尚未保存。'
                elif mode=='check':
                    state='prechecked' if result['status']=='ready_for_draft_save' else 'needs_review'
                    message='当前页面检查通过，尚未保存。' if state=='prechecked' else '当前页面有待处理项，尚未保存。'
                    for problem in result.get('problems',[]):
                        if problem['code'] in MERCHANT_STOPS:raise ToolError(problem['code'],problem['message'])
                else:
                    state='verified' if result['verified'] else 'failed'
                    message='后台草稿重新打开核验一致。' if result['verified'] else '后台草稿回读有差异，后续任务停止。'
                self._item(store,item['id'],state,result=result,message=message)
                if mode in ('save','verify') and not result['verified']:
                    raise ToolError('VERIFICATION_FAILED','回读不一致，本批后续操作已停止。')
            except Exception as error:
                fatal=mode in ('save','verify') or getattr(error,'code',None) in MERCHANT_STOPS
                if fatal:stop.set()
                self._item_error(store,item,error)
                if fatal:
                    raise  # never retry a save or continue after uncertainty

        self._parallel(items,worker,lambda:self._job_cancelled(job['id']))

    def _worker(self):
        while not self.stopping.is_set():
            try:job_id=self.queue.get(timeout=.5)
            except queue.Empty:continue
            try:self.run_job(job_id)
            finally:self.queue.task_done()

    def close(self):
        self.stopping.set()
