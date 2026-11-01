"""Local H5 application service: durable batch jobs, edits and reviewed drafts."""
from __future__ import annotations

import contextlib
import copy
import heapq
import json
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

from .batch_browser import ExistingChromeCollector, STOP_CODES
from .browser_workers import BrowserWorkers
from .core import Store, ToolError, cents, digest, dumps, edit_product, missing_fields, now, parse_link, read_json, write_json
from .merchant_batch import ExistingChromeMerchant
from .retry_queue import RetryLater, RETRY_DELAYS, retryable_fill

MAX_BATCH = 10
MAX_WINDOWS = 5

MERCHANT_STOPS = STOP_CODES | {'MERCHANT_ACCESS_STOPPED', 'DRAFT_LIST_ACCESS_STOPPED',
    'DRAFT_REOPEN_ACCESS_STOPPED', 'DRAFT_STORE_MISMATCH', 'FILL_STORE_MISMATCH', 'JOB_CANCELLED',
    'BATCH_STOPPED', 'WINDOW_CREATE_FAILED', 'MERCHANT_CONTEXT_AMBIGUOUS',
    'LICENSE_REQUIRED', 'LICENSE_EXPIRED', 'LICENSE_INVALID'}


SCHEMA = '''
CREATE TABLE IF NOT EXISTS web_jobs (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, meta_json TEXT NOT NULL,
 cancel_requested INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS web_items (
 id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES web_jobs(id), position INTEGER NOT NULL,
 input TEXT NOT NULL, goods_id TEXT, state TEXT NOT NULL, code TEXT, message TEXT NOT NULL DEFAULT '',
 result_json TEXT NOT NULL DEFAULT '{}', attempt_count INTEGER NOT NULL DEFAULT 0, retry_at REAL);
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
        raise ToolError('SELECTION_REQUIRED', '请勾选1至10个商品。')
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
    names={'merchant_list':'打开商品列表','new_product':'打开类目选择页','quality_notice':'检查品质提示',
           'category_select':'选择商品类目','product_form':'等待本商品的填写页',
           'check_blank_form':'检查目标店铺与空白表单','main_images':'上传主图','title':'填写标题',
           'detail_images':'上传详情图','review_settings':'填写属性和发货设置','specifications':'填写规格',
           'sku_images':'上传并核验规格图片','skus':'填写并核对价格库存','stopped_for_review':'填写结束，等待检查',
           'download_images':'下载商品图片','submitting':'已派发一次保存，正在查找草稿',
           'saved_unverified':'已找到草稿，正在重新打开核验','verified':'草稿核验通过'}
    message=names.get(fill.get('current_stage') or fill.get('status'),fill.get('message') or '正在处理商品。')
    skus=fill.get('current_skus') or {}
    if fill.get('current_stage')=='skus' and skus:
        message+=f'：填写{skus.get("filled_count",0)}，核对{skus.get("readback_count",0)}/{skus.get("expected_count",0)}条'
        if skus.get('phase')=='relocating':message+='（表格刷新，正在重新定位）'
    upload=fill.get('current_upload') or {}
    if fill.get('current_stage') in ('main_images','detail_images') and upload:
        message+=f'：预览{upload.get("preview_count",0)}/{upload.get("expected_count",0)}张'
    elapsed=fill.get('stage_elapsed_seconds')
    if elapsed is not None:message+=f' · 本步骤{int(elapsed)}秒'
    if report.get('attempt_number',1)>1:message+=f' · 第{report["attempt_number"]}次尝试'
    return message


def spec_price_rules(rules):
    entries=rules.get('spec_prices',[])
    if not isinstance(entries,list) or len(entries)>5000:
        raise ToolError('EDIT_SPEC_PRICE_INVALID','按规格改价的条数不正确。')
    seen=set()
    for entry in entries:
        if (not isinstance(entry,dict) or set(entry)-{'goods_id','dimension','value','group_price','single_price'}
            or any(not isinstance(entry.get(k),str) or not entry[k].strip() or len(entry[k])>1000
                   for k in ('goods_id','dimension','value'))
            or not re.fullmatch(r'[1-9]\d{0,24}',entry['goods_id'])
            or not any(entry.get(k) is not None for k in ('group_price','single_price'))):
            raise ToolError('EDIT_SPEC_PRICE_INVALID','请选择商品的实际规格，并至少填写一种价格。')
        identity=(entry['goods_id'],entry['dimension'],entry['value'])
        if identity in seen:
            raise ToolError('EDIT_SPEC_PRICE_CONFLICT','同一商品的同一规格重复设置了价格。')
        seen.add(identity)
        for field in ('group_price','single_price'):
            if entry.get(field) is not None:cents(entry[field])
    if entries and any(rules.get(field) is not None for field in ('group_price','single_price')):
        raise ToolError('EDIT_PRICE_MODE_CONFLICT','统一改价和按规格改价请选择其中一种。')
    return entries


def price_change_summary(before, after, rules):
    changes=[]
    rename=rules.get('rename',{})
    def price_range(rows,field):
        values=[s.get(field,s.get('price_cents') if field=='group_price_cents' else None) for s in rows]
        values=[v for v in values if type(v) is int]
        return [min(values),max(values)] if values else None
    for entry in rules.get('spec_prices',[]):
        if entry['goods_id']!=before['goods_id']:continue
        dimension,value=entry['dimension'],entry['value']
        old=[s for s in before['skus'] if s['specs'].get(dimension)==value]
        new=[s for s in after['skus'] if s['specs'].get(dimension)==rename.get(value,value)]
        changes.append({'dimension':dimension,'value':rename.get(value,value),'sku_count':len(new),
                        **{f'{when}_{field}':price_range(rows,field+'_cents')
                           for when,rows in [('before',old),('after',new)]
                           for field in ('group_price','single_price')}})
    return changes


def apply_rules(base, rules):
    if not isinstance(rules,dict):
        raise ToolError('EDIT_RULES_INVALID','修改规则格式不正确。')
    allowed={'title_enabled','template','limit','prefix','suffix','models','dimension','group_price','single_price','stock','rename','new_image','spec_prices'}
    if set(rules)-allowed:
        raise ToolError('EDIT_RULES_INVALID','包含不支持的修改项。')
    prices_by_spec=spec_price_rules(rules)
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
    written={}
    for entry in prices_by_spec:
        if entry['goods_id']!=base['goods_id']:continue
        dimension,value=entry['dimension'],entry['value']
        if not any(s['specs'].get(dimension)==value for s in base['skus']):
            raise ToolError('EDIT_SPEC_PRICE_NOT_FOUND',f'商品中已找不到“{dimension}：{value}”，请重新打开修改窗口。')
        for index,sku in enumerate(edited['skus']):
            if sku['specs'].get(dimension)!=rename.get(value,value):continue
            for field in ('group_price','single_price'):
                if entry.get(field) is None:continue
                amount=cents(entry[field])
                identity=(index,field)
                if identity in written and written[identity]!=amount:
                    raise ToolError('EDIT_SPEC_PRICE_CONFLICT','同一SKU被不同规格规则设置了不同价格，请只按一种规格改价。')
                written[identity]=amount
                sku[field+'_cents']=amount
                if field=='group_price':sku['price_cents']=amount
    # Source spec IDs for a new model must not retain the old model's value ID.
    for sku in edited['skus']:
        if sku.get('is_new') and sku.get('source_spec_ids',{}).get(rules.get('dimension') or '型号'):
            sku['source_spec_ids'][rules.get('dimension') or '型号']['value_id']=None
    edited['missing']=missing_fields(edited)
    return edited


class WebService:
    def __init__(self, data, config=None, *, collector_factory=ExistingChromeCollector,
                 merchant_factory=ExistingChromeMerchant, start_worker=True, license_manager=None):
        self.data=Path(data).resolve()
        from .dedicated_chrome import DedicatedChrome
        self.chrome=DedicatedChrome(self.data)
        self.config_path=Path(config).resolve() if config else self.data.parent/'config.local.json'
        self.license_manager=license_manager
        self.collector_factory=collector_factory
        self.merchant_factory=merchant_factory
        self.browser_workers=BrowserWorkers(MAX_WINDOWS)
        self.queue=queue.Queue()
        self.stopping=threading.Event()
        with self.store() as store:
            store.db.executescript(SCHEMA)
            columns={r['name'] for r in store.db.execute('PRAGMA table_info(web_items)')}
            for name,definition in [('attempt_count','INTEGER NOT NULL DEFAULT 0'),('retry_at','REAL')]:
                if name not in columns:store.db.execute(f'ALTER TABLE web_items ADD COLUMN {name} {definition}')
            store.db.execute("UPDATE web_jobs SET state='interrupted',updated_at=? WHERE state IN ('queued','running')",(now(),))
            store.db.execute("UPDATE web_items SET state='interrupted',retry_at=NULL,code='SERVER_RESTARTED',message='服务重启，未自动重试。' WHERE state IN ('queued','running','retry_wait')")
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

    def license_status(self):
        return self.license_manager.status() if self.license_manager else {
            'active':True,'can_issue':False,'expires_at':None,'code':'LICENSE_DEVELOPMENT','message':'开发环境'}

    def require_license(self):
        if self.license_manager:self.license_manager.require()

    def configure_shop(self,name):
        self.require_license()
        if not isinstance(name,str) or not name.strip() or len(name.strip())>100:
            raise ToolError('INVALID_STORE','请填写目标店铺名称。')
        profile=self.profile()
        profile.setdefault('merchant',{})['expected_store_name']=name.strip()
        profile.setdefault('image_hosts',['img.pddpic.com'])
        from .licensing import atomic_json
        atomic_json(self.config_path,profile)
        return {'message':'目标店铺已保存。'}

    def capabilities(self):
        profile=self.profile()
        merchant=profile.get('merchant',{})
        name=merchant.get('expected_store_name') or ''
        ready=isinstance(name,str) and bool(name.strip())
        return {'max_batch':MAX_BATCH,'max_windows':MAX_WINDOWS,'collect':True,'batch_edit':True,'merchant_fill':ready,'draft_ready':ready,
                'draft_message':'已接入专用Chrome填写、检查及保存回读。保存回读仍待实店验证；默认可先只填写。'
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
        return {'products':products,'drafts':drafts,'jobs':jobs,'capabilities':self.capabilities(),'license':self.license_status(),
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
        self.require_license()
        if not inputs or len(inputs)>MAX_BATCH:
            raise ToolError('BATCH_LIMIT','每批最多处理10件商品。')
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

    def collect(self,urls):
        self.require_license()
        if isinstance(urls,str):urls=[u for u in re.split(r'[\s，,；;]+',urls.strip()) if u]
        if not isinstance(urls,list) or not urls or len(urls)>MAX_BATCH:
            raise ToolError('LINK_LIMIT','每批请输入1至10条商品链接。')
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
        return self._create_job('collect',items,{})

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
        return self.collect(urls)

    def preview_edits(self,ids,rules):
        self.require_license()
        ids=selected_ids(ids);records=[];errors=[]
        if not isinstance(rules,dict):raise ToolError('EDIT_RULES_INVALID','修改规则格式不正确。')
        if any(entry['goods_id'] not in ids for entry in spec_price_rules(rules)):
            raise ToolError('EDIT_SPEC_PRICE_SCOPE','规格改价中有未勾选的商品，请重新打开修改窗口。')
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
                'after_skus':len(r['after']['skus']),'missing':r['after']['missing'],
                'spec_price_changes':price_change_summary(r['before'],r['after'],rules)} for r in records], 'errors':errors}

    def _preview(self,store,preview_id,kind):
        row=store.db.execute('SELECT * FROM web_previews WHERE id=?',(preview_id,)).fetchone()
        if not row or row['kind']!=kind or row['state']!='pending' or row['expires']<time.time():
            raise ToolError('PREVIEW_EXPIRED','预览已过期或已经使用，请重新预览。')
        return json.loads(row['payload_json'])

    def apply_edits(self,preview_id):
        self.require_license()
        with self.store() as store:
            store.db.execute('BEGIN IMMEDIATE')
            try:
                records=self._preview(store,preview_id,'edit')
                if not records:raise ToolError('NO_VALID_EDITS','没有可以应用的修改。')
                selected_ids([record['goods_id'] for record in records])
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
        self.require_license()
        ids=selected_ids(ids)
        with self.store() as store:
            with store.db:
                for goods_id in ids:store.db.execute('UPDATE products SET edited_json=NULL WHERE goods_id=?',(goods_id,))
        return {'reset':len(ids)}

    def delete_products(self, ids, confirmed=False):
        self.require_license()
        ids=selected_ids(ids)
        if confirmed is not True:
            raise ToolError('CONFIRMATION_REQUIRED','请先确认删除所选本地商品。')
        marks=','.join('?' for _ in ids)
        with self.store() as store:
            store.db.execute('BEGIN IMMEDIATE')
            try:
                deleted=[r['goods_id'] for r in store.db.execute(f'SELECT goods_id FROM products WHERE goods_id IN ({marks})',ids)]
                if deleted:
                    collecting=store.db.execute("SELECT 1 FROM web_jobs WHERE kind='collect' AND state IN ('queued','running') LIMIT 1").fetchone()
                    busy=store.db.execute(f'''SELECT i.goods_id FROM web_items i JOIN web_jobs j ON j.id=i.job_id
                        WHERE j.state IN ('queued','running') AND i.state IN ('queued','running','retry_wait')
                        AND i.goods_id IN ({marks}) LIMIT 1''',ids).fetchone()
                    if collecting:
                        raise ToolError('PRODUCT_DELETE_BUSY','正在采集商品，请等采集任务结束后再删除。')
                    if busy:
                        raise ToolError('PRODUCT_DELETE_BUSY',f'商品{busy["goods_id"]}还在任务中，本批没有删除，请等任务结束。')
                    # Invalidate previews even if an identical product is later
                    # collected again. Historical draft locks remain durable.
                    for row in store.db.execute("SELECT id,payload_json FROM web_previews WHERE state='pending'").fetchall():
                        payload=json.loads(row['payload_json'])
                        records=payload if isinstance(payload,list) else payload.get('plans',[])
                        if any(r.get('goods_id') in deleted for r in records):
                            store.db.execute("UPDATE web_previews SET state='invalidated' WHERE id=?",(row['id'],))
                    store.db.execute(f'DELETE FROM products WHERE goods_id IN ({marks})',ids)
                store.db.commit()
            except BaseException:
                store.db.rollback();raise
            if deleted:store.event('web-delete-products','DELETED_LOCAL',goods_ids=deleted)
        return {'deleted':len(deleted),'goods_ids':deleted,'remote_modified':False}

    def _merchant_revision(self,store,goods_id):
        row=store.db.execute('SELECT source_hash,edited_json FROM products WHERE goods_id=?',(goods_id,)).fetchone()
        if not row:raise ToolError('PRODUCT_NOT_FOUND','商品不存在。')
        rights=store.db.execute('SELECT * FROM rights WHERE goods_id=?',(goods_id,)).fetchone()
        return digest([row['source_hash'],row['edited_json'],dict(rights) if rights else None,
                       self.capabilities()['store_name'],self.profile().get('image_hosts',[])])

    def preview_merchant(self,ids,mode,authorize=False):
        self.require_license()
        from .merchant_fill import prepare_product
        from .merchant_review import review_plan
        if mode not in {'fill','save'}:raise ToolError('MERCHANT_MODE_INVALID','请选择填写或保存草稿。')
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
                    if existing:raise ToolError('DRAFT_ALREADY_ATTEMPTED','已有草稿或保存尝试，请到商家后台核对，不重复创建。')
                    prepared=prepare_product(self.data,goods_id,capability['store_name'],edited=True,require_assets=False)
                    if prepared['missing_asset_urls'] and not self.profile().get('image_hosts'):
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
                                      'save':'已有填写页就检查后保存；没有则先填写。每条只保存一次，再重新打开核验。'}[mode]}

    def preview_drafts(self,ids,shipping='',dispatch=''):
        return self.preview_merchant(ids,'save')

    def commit_merchant(self,preview_id,confirmed):
        self.require_license()
        if confirmed is not True:raise ToolError('CONFIRMATION_REQUIRED','请先核对本批商品和操作。')
        with self.store() as store:
            store.db.execute('BEGIN IMMEDIATE')
            try:
                preview=self._preview(store,preview_id,'merchant');plans=preview['plans'];mode=preview['mode']
                if mode not in {'fill','save'}:raise ToolError('MERCHANT_MODE_INVALID','该操作已移除，请刷新工作台。')
                if not plans:raise ToolError('NO_READY_DRAFTS','当前没有通过本机预检的商品，未提交。')
                selected_ids([plan['goods_id'] for plan in plans])
                for plan in plans:
                    if self._merchant_revision(store,plan['goods_id'])!=plan['revision']:
                        raise ToolError('MERCHANT_PREVIEW_STALE','预览后商品、授权或店铺设置发生变化，请重新预检；本批未开始。')
                job_id=uuid.uuid4().hex
                kind={'fill':'merchant_fill','save':'draft'}[mode]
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

    def _item(self,store,item_id,state,*,goods_id=None,code=None,message='',result=None):
        store.db.execute('UPDATE web_items SET state=?,goods_id=COALESCE(?,goods_id),code=?,message=?,result_json=? WHERE id=?',
                         (state,goods_id,code,message,dumps(result or {}),item_id));store.db.commit()

    def _cancelled(self,store,job_id):
        return (self.stopping.is_set() or not self.license_status()['active']
                or bool(store.db.execute('SELECT cancel_requested FROM web_jobs WHERE id=?',(job_id,)).fetchone()[0]))

    def _job_cancelled(self,job_id):
        with self.store() as store:return self._cancelled(store,job_id)

    def run_job(self,job_id):
        with self.store() as store:
            job=store.db.execute('SELECT * FROM web_jobs WHERE id=?',(job_id,)).fetchone()
            if not job or job['state']!='queued':return
            meta=json.loads(job['meta_json'])
            store.db.execute("UPDATE web_jobs SET state='running',updated_at=? WHERE id=?",(now(),job_id));store.db.commit()
            try:
                self.require_license()
                if self._cancelled(store,job_id):return
                items=[dict(r) for r in store.db.execute("SELECT * FROM web_items WHERE job_id=? AND state='queued' ORDER BY position",(job_id,))]
                if items and job['kind']=='collect':
                    self._run_collect(store,job,items,meta)
                elif items:
                    self._run_merchant(store,job,items,meta)
            except Exception as error:
                code=getattr(error,'code',type(error).__name__)
                message=str(error) if isinstance(error,ToolError) else '操作停止，错误类型：'+type(error).__name__
                store.db.execute("UPDATE web_items SET state=?,code=?,message=? WHERE job_id=? AND state IN ('queued','running','retry_wait')",
                                 ('cancelled' if code=='JOB_CANCELLED' else 'blocked',code,message,job_id));store.db.commit()
            finally:
                cancelled=self._cancelled(store,job_id)
                if cancelled:
                    store.db.execute("UPDATE web_items SET state='cancelled',retry_at=NULL,message='任务已停止，已完成的数据保留。' WHERE job_id=? AND state IN ('queued','retry_wait')",(job_id,))
                errors=store.db.execute("SELECT COUNT(*) FROM web_items WHERE job_id=? AND state IN ('failed','blocked','interrupted','needs_review')",(job_id,)).fetchone()[0]
                state='cancelled' if cancelled else 'completed_with_errors' if errors else 'completed'
                store.db.execute('UPDATE web_jobs SET state=?,updated_at=? WHERE id=?',(state,now(),job_id));store.db.commit()

    def _item_error(self,store,item,error):
        row=store.db.execute('SELECT result_json FROM web_items WHERE id=?',(item['id'],)).fetchone()
        result=json.loads(row['result_json']) if row else {}
        message=str(error) if isinstance(error,ToolError) else '操作失败，错误类型：'+type(error).__name__
        fill=result.get('fill',result)
        if type(error).__name__=='TimeoutError' and fill.get('current_stage'):
            message=merchant_progress_message(result)+'时等待超时，任务已停止。'
        self._item(store,item['id'],'cancelled' if getattr(error,'code',None)=='JOB_CANCELLED' else 'blocked' if getattr(error,'code',None) in MERCHANT_STOPS else 'failed',
                   code=getattr(error,'code',type(error).__name__),
                   message=message, result=result)

    def _parallel(self, items, worker, cancelled):
        """Admit at most five items. A vacancy admits one next queued item.

        Playwright connections and SQLite handles are created inside worker,
        never shared across executor threads. Fatal errors stop admission first;
        already dispatched saves may finish their read-only verification.
        """
        stop=threading.Event(); errors=[]; condition=threading.Condition()
        pending=[(0.0,index,item) for index,item in enumerate(items)]
        heapq.heapify(pending)
        sequence=len(items);inflight=0

        def run_slot():
            nonlocal sequence,inflight
            resources={}
            with contextlib.ExitStack() as stack:
                while True:
                    with condition:
                        while True:
                            if stop.is_set():return
                            if cancelled():stop.set();condition.notify_all();return
                            if pending and pending[0][0]<=time.monotonic():
                                _,_,item=heapq.heappop(pending);inflight+=1;break
                            if not pending and inflight==0:return
                            delay=max(0,pending[0][0]-time.monotonic()) if pending else .1
                            condition.wait(timeout=min(delay,.1))
                    try:
                        retry=worker(item,stop,stack,resources)
                        with condition:
                            if isinstance(retry,RetryLater) and not stop.is_set():
                                heapq.heappush(pending,(time.monotonic()+retry.delay,sequence,retry.item));sequence+=1
                    except Exception as error:
                        with condition:
                            if not errors:errors.append(error)
                            elif getattr(errors[0],'code',None)=='BATCH_STOPPED':errors[0]=error
                            stop.set()
                        return
                    finally:
                        with condition:inflight-=1;condition.notify_all()
        futures=[self.browser_workers.submit(index,run_slot) for index in range(min(MAX_WINDOWS,len(items)))]
        for future in futures:future.result()
        if errors:raise errors[0]

    def _run_collect(self,coordinator,job,items,meta):
        seen=set(); seen_lock=threading.Lock()
        def worker(item,stop,stack,resources):
            if 'store' not in resources:resources['store']=stack.enter_context(self.store())
            store=resources['store']
            if self._cancelled(store,job['id']) or stop.is_set():return
            known=store.db.execute('SELECT goods_id,source FROM links WHERE original_url=?',(item['input'],)).fetchone()
            with seen_lock:
                if known and known['goods_id'] in seen:
                    self._item(store,item['id'],'skipped',goods_id=known['goods_id'],message='同批链接指向已采集商品，已合并。')
                    return
            self._item(store,item['id'],'running',message='正在读取商品。')
            try:
                if 'collector' not in resources:
                    options={'browser_connection':self.browser_workers.connection,'guard':self.require_license,'endpoint_provider':self.chrome.require_endpoint} if self.collector_factory is ExistingChromeCollector else {}
                    resources['collector']=stack.enter_context(self.collector_factory(store,**options))
                collector=resources['collector']
                if self._cancelled(store,job['id']) or stop.is_set():
                    raise ToolError('JOB_CANCELLED' if self._cancelled(store,job['id']) else 'BATCH_STOPPED','后续采集已停止。')
                # Preserve legacy labels without requiring users to choose one.
                product=collector.collect(item['input'],known['source'] if known else 'external')
                self.require_license()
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
        if mode not in {'fill','save'}:raise ToolError('MERCHANT_MODE_INVALID','该操作已移除，请刷新工作台。')
        def worker(item,stop,stack,resources):
            if 'store' not in resources:resources['store']=stack.enter_context(self.store())
            store=resources['store']
            if self._cancelled(store,job['id']) or stop.is_set():return
            previous=store.db.execute('SELECT attempt_count,result_json FROM web_items WHERE id=?',(item['id'],)).fetchone()
            attempt=previous['attempt_count']+1
            history=json.loads(previous['result_json']).get('retry_history',[])
            attempt_started=time.monotonic()
            store.db.execute('UPDATE web_items SET attempt_count=?,retry_at=NULL WHERE id=?',(attempt,item['id']));store.db.commit()
            clicked=False
            self._item(store,item['id'],'running',message={'fill':'正在填写到商家后台，不保存。',
                'save':'正在准备商品并保存草稿。'}[mode],
                result={'attempt_number':attempt,'max_attempts':3 if mode=='fill' else 1,'retry_history':history})

            def guard():
                self.require_license()
                if self._cancelled(store,job['id']):raise ToolError('JOB_CANCELLED','已停止后续操作；没有再次点击保存。')
                if stop.is_set():raise ToolError('BATCH_STOPPED','本批已停止接收新商品。')
                plan=plans[item['goods_id']]
                if plan['store_name']!=self.capabilities()['store_name']:
                    raise ToolError('MERCHANT_PREVIEW_STALE','目标店铺已变化，本批停止。')
                if self._merchant_revision(store,item['goods_id'])!=plan['revision']:
                    raise ToolError('MERCHANT_PREVIEW_STALE','商品或设置在排队/填写期间发生变化，本条停止，没有继续保存。')

            def progress(report):
                nonlocal clicked
                clicked=clicked or bool(report.get('save_click_dispatched'))
                if not clicked:guard()
                report={**report,'attempt_number':attempt,'max_attempts':3 if mode=='fill' else 1,
                        'attempt_elapsed_seconds':round(time.monotonic()-attempt_started,1),'retry_history':history}
                message=merchant_progress_message(report)
                self._item(store,item['id'],'running',message=message,result=report)
                write_json(self.data/'web-merchant'/job['id']/f'{item["goods_id"]}.json',report)
            try:
                guard()
                if 'merchant' not in resources:
                    options={'browser_connection':self.browser_workers.connection,'operation_guard':self.require_license,'endpoint_provider':self.chrome.require_endpoint} if self.merchant_factory is ExistingChromeMerchant else {}
                    resources['merchant']=stack.enter_context(self.merchant_factory(store,capability['store_name'],self.profile().get('image_hosts',[]),**options))
                merchant=resources['merchant']
                guard()
                result=merchant.perform(mode,plans[item['goods_id']],progress=progress,guard=guard)
                result={**result,'attempt_number':attempt,'max_attempts':3 if mode=='fill' else 1,
                        'attempt_elapsed_seconds':round(time.monotonic()-attempt_started,1),'retry_history':history}
                fill=result.get('fill',result)
                if mode=='fill':
                    pending=fill.get('pending',[])
                    state='needs_review' if pending else 'filled'
                    message=f'已填写，{len(pending)}项待检查；尚未保存。' if pending else '已填写，尚未保存。'
                else:
                    state='verified' if result['verified'] else 'failed'
                    message='后台草稿重新打开核验一致。' if result['verified'] else '后台草稿回读有差异，后续任务停止。'
                message+=f' · 本次{result["attempt_elapsed_seconds"]}秒'
                self._item(store,item['id'],state,result=result,message=message)
                if mode=='save' and not result['verified']:
                    raise ToolError('VERIFICATION_FAILED','回读不一致，本批后续操作已停止。')
            except Exception as error:
                fatal=mode=='save' or getattr(error,'code',None) in MERCHANT_STOPS
                if fatal:stop.set()
                if (mode=='fill' and not fatal and not clicked and attempt<=len(RETRY_DELAYS)
                    and retryable_fill(error) and not self._cancelled(store,job['id']) and not stop.is_set()):
                    # Do not expose a temporary 'failed' state before requeueing:
                    # deletion must continue to see this product as busy.
                    row=store.db.execute('SELECT result_json FROM web_items WHERE id=?',(item['id'],)).fetchone()
                    report=json.loads(row['result_json']);fill=report.get('fill',report)
                    entry={'attempt':attempt,'code':getattr(error,'code',type(error).__name__),
                           'stage':fill.get('current_stage'),'evidence_dir':report.get('evidence_dir'),
                           'elapsed_seconds':round(time.monotonic()-attempt_started,1),'finished_at':now()}
                    report['retry_history']=[*history,entry]
                    delay=RETRY_DELAYS[attempt-1];due=time.time()+delay
                    report.update(next_retry_at=due,last_error_code=entry['code'])
                    if 'merchant' in resources and hasattr(resources['merchant'],'discard_failed_fill'):
                        resources['merchant'].discard_failed_fill()
                    self._item(store,item['id'],'retry_wait',code=entry['code'],
                               message=f'{merchant_progress_message(report)}失败，{delay}秒后第{attempt}次重试（最多2次）。',result=report)
                    store.db.execute('UPDATE web_items SET retry_at=? WHERE id=?',(due,item['id']));store.db.commit()
                    write_json(self.data/'web-merchant'/job['id']/f'{item["goods_id"]}.json',report)
                    return RetryLater(item,delay)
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
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join()
        self.browser_workers.close()
