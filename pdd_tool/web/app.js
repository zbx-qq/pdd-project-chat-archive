'use strict';
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="pdd-session"]').content;
const selected = new Set();
const MAX_BATCH=50, MAX_WINDOWS=5;
let snapshot = {products:[],jobs:[],drafts:[],capabilities:{}}, editPreview=null, draftPreview=null, detailProduct=null;
let workflowMode='fill', workflowIds=[], workflowRequest=0;
let toastTimer, refreshing=false;
const esc = value => String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const money = cents => cents==null?'—':`¥${(cents/100).toFixed(2)}`;
const priceRange = range => !range?'—':range[0]===range[1]?money(range[0]):`${money(range[0])}–${money(range[1])}`;
const labels = {queued:'等待中',running:'进行中',collected:'已采集',completed:'已完成',completed_with_errors:'部分未完成',failed:'失败',blocked:'已停止',verified:'核验通过',skipped:'已跳过',cancelled:'已取消',interrupted:'已中断',saved_unverified:'待核验',verification_failed:'核验不一致',outcome_unknown:'保存结果待核对',pre_save_failed:'保存前停止',reserved:'待保存',submitting:'保存中'};
Object.assign(labels,{filled:'已填写未保存',prechecked:'页面检查通过',needs_review:'有待处理项'});
const badge = state => `<span class="status ${['collected','completed','verified','filled','prechecked'].includes(state)?'success':['running','queued'].includes(state)?'running':['failed','verification_failed'].includes(state)?'failed':['blocked','outcome_unknown','completed_with_errors','needs_review'].includes(state)?'pending':'neutral'}">${esc(labels[state]||state)}</span>`;
function safeImage(value){try{const url=new URL(value);return url.protocol==='https:'&&url.hostname==='img.pddpic.com'?url.href:null;}catch{return null;}}
function image(value,cls='product-image'){const url=safeImage(value);return url?`<img class="${cls}" src="${esc(url)}" loading="lazy" referrerpolicy="no-referrer" alt="商品图片">`:`<span class="${cls}">▦</span>`;}
function toast(message){$('toast').textContent=message;$('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,6500);}
async function api(path,body){const options={headers:{'X-PDD-Token':token}};if(body!==undefined){options.method='POST';options.headers['Content-Type']='application/json';options.body=JSON.stringify(body);}const response=await fetch(path,options);const value=await response.json();if(!response.ok){if(value.error==='SESSION_REQUIRED')location.reload();throw new Error(value.message||'操作失败，请稍后重试。');}return value;}
async function action(fn){try{await fn();}catch(error){toast(error.message);}}
const chosen = () => {if(!selected.size)throw new Error('请先勾选商品。');if(selected.size>MAX_BATCH)throw new Error('每批最多选择50个商品。');return [...selected];};
function visibleProducts(){const value=$('search').value.trim().toLowerCase();return snapshot.products.filter(p=>!value||p.title?.toLowerCase().includes(value)||p.goods_id.includes(value));}
function renderProducts(){
  const products=visibleProducts(),drafts=new Map(snapshot.drafts.filter(d=>d.store_id===snapshot.capabilities.store_id).reverse().map(d=>[d.goods_id,d]));
  const operations=new Map();
  for(const job of snapshot.jobs){if(job.kind==='collect'||job.store_name!==snapshot.capabilities.store_name)continue;for(const item of job.items)if(item.goods_id&&!operations.has(item.goods_id))operations.set(item.goods_id,item.state);}
  $('product-rows').innerHTML=products.map(p=>`<tr><td><input type="checkbox" data-select="${esc(p.goods_id)}" aria-label="选择商品 ${esc(p.goods_id)}" ${selected.has(p.goods_id)?'checked':''}></td><td><div class="product-cell">${image(p.image)}<div><div class="product-title">${esc(p.title)}</div><div class="goods-id">ID ${esc(p.goods_id)}</div></div></div></td><td><span>${p.sku_count}</span><div class="sub-line">条 SKU</div></td><td><div class="price">${priceRange(p.group_price_range)}</div><div class="sub-line">单买 ${priceRange(p.single_price_range)}</div></td><td>${p.missing_stock_count?'部分缺失':p.stock_total.toLocaleString()}<div class="sub-line">${p.missing_stock_count?`${p.missing_stock_count} 条待补`:'按 SKU 合计'}</div></td><td>${drafts.has(p.goods_id)?badge(drafts.get(p.goods_id).state):`<span class="status ${p.edited?'running':'success'}">${p.edited?'已修改':'已采集'}</span>`}</td><td><button class="text-button" data-detail="${esc(p.goods_id)}">查看详情</button></td></tr>`).join('');
  $('product-rows').querySelectorAll('tr').forEach((row,index)=>{const status=operations.get(products[index].goods_id);if(status)row.children[5].innerHTML=badge(status);});
  $('product-empty').hidden=products.length>0;
  $('product-number').textContent=snapshot.products.length;
  $('selected-count').textContent=`已选 ${selected.size} / ${MAX_BATCH} 件`;
  $('select-all').checked=products.length>0&&(products.every(p=>selected.has(p.goods_id))||(selected.size===MAX_BATCH&&products.some(p=>selected.has(p.goods_id))));
  $('select-all').indeterminate=products.some(p=>selected.has(p.goods_id))&&!$('select-all').checked;
  $('table-total').textContent=`共 ${snapshot.products.length} 件商品${products.length!==snapshot.products.length?`，当前显示 ${products.length} 件`:''}`;
}
function renderJobs(){
  const open=new Set([...$('job-list').querySelectorAll('details[open]')].map(n=>n.dataset.job));
  const resultOpen=new Set([...$('job-list').querySelectorAll('[data-result][open]')].map(n=>n.dataset.result));
  if(!snapshot.jobs.length){$('job-list').innerHTML='<div class="empty small">还没有批量任务</div>';return;}
  $('job-list').innerHTML=snapshot.jobs.map((job,index)=>{
    const finished=job.items.filter(i=>!['running','queued'].includes(i.state)).length;
    const title=({collect:'批量采集',merchant_fill:'批量填写 · 不保存',merchant_check:'检查已填页面',draft:'保存草稿并回读',verify:'重新核验草稿'})[job.kind]||'商品任务';
    const live=['running','queued'].includes(job.state);
    const active=job.items.filter(i=>i.state==='running').length, queued=job.items.filter(i=>i.state==='queued').length;
    return `<details class="job" data-job="${job.id}" ${open.has(job.id)||(index===0&&live)?'open':''}><summary><span class="job-title">${title} <span class="muted">${finished} / ${job.items.length} 件</span></span><span class="job-time">${esc(job.created_at.replace('T',' ').slice(0,19))}</span><span class="progress-bar"><i></i></span>${badge(job.state)}</summary><div class="job-items">${live?`<p class="muted job-concurrency">正在处理 ${active} / ${MAX_WINDOWS} 件 · 排队 ${queued} 件</p>`:''}${job.items.map(item=>`<div class="job-item"><span>${badge(item.state)}</span><div><span>${item.goods_id?`商品 ${esc(item.goods_id)}`:item.input==='无效链接'?'无效链接':`第 ${item.position+1} 条链接`}</span><div class="job-message">${esc(item.message||'等待处理')}</div></div>${item.goods_id?`<button class="text-button" data-detail="${esc(item.goods_id)}">查看商品</button>`:''}</div>`).join('')}<div class="job-actions">${live?`<button class="text-button" data-cancel="${job.id}">停止后续任务</button>`:job.kind==='collect'&&job.items.some(i=>['failed','blocked','interrupted','cancelled'].includes(i.state))?`<button class="text-button" data-retry="${job.id}">重试未完成的采集</button>`:''}</div></div></details>`;
  }).join('');
  const items=snapshot.jobs.flatMap(job=>job.items);
  $('job-list').querySelectorAll('.job-item').forEach((node,index)=>{const item=items[index],result=item.result||{},fill=result.fill||result;
    const pending=[...(fill.pending||[]),...(result.problems||[]).map(p=>p.message)];
    const differences=result.differences||{};
    if(!pending.length&&!Object.keys(differences).length)return;
    node.querySelector('.job-message').insertAdjacentHTML('afterend',`<details class="task-result" data-result="${esc(item.id)}" ${resultOpen.has(String(item.id))?'open':''}><summary>查看待处理项 / 核验差异</summary>${pending.map(p=>`<p>${esc(p)}</p>`).join('')}${Object.entries(differences).map(([key,value])=>`<p>${esc(key)}</p><pre>${esc(JSON.stringify(value,null,2))}</pre>`).join('')}</details>`);
  });
  // CSP disallows inline styles. Set the computed progress as a DOM property.
  $('job-list').querySelectorAll('.progress-bar i').forEach((node,index)=>{const j=snapshot.jobs[index];node.style.width=`${j.items.length?j.items.filter(i=>!['running','queued'].includes(i.state)).length/j.items.length*100:0}%`;});
}
async function refresh(){if(refreshing)return;refreshing=true;try{
  snapshot=await api('/api/state');
  const ids=new Set(snapshot.products.map(p=>p.goods_id));for(const id of selected)if(!ids.has(id))selected.delete(id);
  $('count-products').textContent=snapshot.counts.products;
  $('count-edited').textContent=snapshot.counts.edited;
  $('count-verified').textContent=snapshot.counts.verified;
  $('store-name').textContent=snapshot.capabilities.store_name||'尚未配置目标店铺';
  $('draft-message').textContent=snapshot.capabilities.draft_message;
  $('draft-capability').textContent=snapshot.capabilities.draft_ready?'可填写 / 预检':'待配置店铺';
  $('draft-capability').className=`status ${snapshot.capabilities.draft_ready?'success':'pending'}`;
  $('save-drafts').textContent=snapshot.capabilities.draft_ready?'保存草稿':'保存草稿 · 待接通';
  $('save-drafts').className=`button ${snapshot.capabilities.draft_ready?'primary':''}`;
  renderProducts();renderJobs();
}finally{refreshing=false;}}
function skuTable(product){return `<div class="sku-scroll"><table class="sku-table"><thead><tr><th>规格组合</th><th>拼单价</th><th>单买价</th><th>库存</th><th>SKU</th></tr></thead><tbody>${(product.skus||[]).map(s=>`<tr><td>${esc(Object.entries(s.specs||{}).map(([k,v])=>`${k}：${v}`).join(' / '))}</td><td>${money(s.group_price_cents??s.price_cents)}</td><td>${money(s.single_price_cents)}</td><td>${s.stock==null?'待补':s.stock}</td><td>${s.is_new?'新增组合':esc(s.source_sku_id||'—')}</td></tr>`).join('')}</tbody></table></div>`;}
function gallery(urls){return `<div class="image-strip">${(urls||[]).map(url=>image(url,'')).join('')}</div>`;}
async function showDetail(id){const data=await api(`/api/products/${encodeURIComponent(id)}`);detailProduct=data.current;const p=data.current;
  $('detail-content').innerHTML=`<div class="detail-title">${esc(p.title)}</div><div class="detail-meta"><span>商品 ID ${esc(p.goods_id)}</span><span>${data.edited?'正在查看修改稿':'正在查看采集原值'}</span><span>${(p.skus||[]).length} 条 SKU</span><span>主图 ${(p.main_images||[]).length} 张</span><span>已下载 ${data.downloaded_image_count||0} 条图片</span>${data.authorized_store?`<span>授权店铺 ${esc(data.authorized_store)}</span>`:""}</div>${gallery(p.main_images)}<details><summary>查看原始标题与待补信息</summary><p class="muted">原标题：${esc(data.original.title)}</p><p class="muted">${p.missing?.length?`仍有 ${p.missing.length} 项信息或后台映射待补，保存草稿时会继续预检。`:'已取得当前字段。'}</p></details><section class="detail-section"><h3>SKU 明细</h3>${skuTable(p)}</section><section class="detail-section"><h3>详情图 · ${(p.detail_images||[]).length} 张</h3>${gallery(p.detail_images)}</section><details class="detail-section"><summary>全部图片地址</summary>${['main_images','detail_images','sku_images'].map((key,index)=>`<h4>${['主图','详情图','规格图'][index]}</h4><div class="image-urls">${(p[key]||[]).map(url=>`<p>${esc(url)}</p>`).join('')}</div>`).join('')}</details>`;
  $('detail-dialog').showModal();
}
function readRules(){const rules={title_enabled:$('title-enabled').checked,template:$('template').value,limit:Number($('title-limit').value),prefix:$('prefix').value,suffix:$('suffix').value,models:$('models').value.split(/[\n，,]+/).map(v=>v.trim()).filter(Boolean),dimension:$('dimension').value.trim()||'型号'};
  if($('group-price').value!=='')rules.group_price=$('group-price').value;
  if($('single-price').value!=='')rules.single_price=$('single-price').value;
  if($('stock').value!=='')rules.stock=Number($('stock').value);
  if($('rename-from').value||$('rename-to').value){if(!$('rename-from').value||!$('rename-to').value)throw new Error('规格替换前后的文字都需要填写。');rules.rename={[$('rename-from').value]:$('rename-to').value};}
  if($('new-image').value.trim())rules.new_image=$('new-image').value.trim();
  return rules;
}
function renderErrors(errors){return errors.map(e=>`<div class="error-box"><strong>商品 ${esc(e.goods_id)}</strong>${esc(e.message)}</div>`).join('');}
const workflowText={fill:{title:'批量填写 · 不保存',description:'按本批当前修改稿填写到商家后台，保留页面供检查。',button:'开始批量填写，不保存'},check:{title:'检查已填页面',description:'只读核对对应商品的已填写页面，不重新填写或保存。',button:'开始检查当前页面'},save:{title:'保存草稿并重新打开核验',description:'已有填写页就检查后保存；没有则先填写。每条仅保存一次，不上架。',button:'确认本批内容，仅保存草稿'}};
async function previewDrafts(mode='save'){workflowIds=chosen();workflowMode=mode;const c=snapshot.capabilities;
  const text=workflowText[mode];$('workflow-title').textContent=text.title;$('workflow-description').textContent=text.description;
  $('confirm-drafts').textContent=text.button;$('workflow-footnote').textContent=mode==='save'?'只保存草稿，绝不正式上架':'本次不会保存草稿或上架';
  $('authorize-materials').checked=false;
  $('rights-note').hidden=workflowIds.every(id=>snapshot.products.find(p=>p.goods_id===id)?.authorized_store===c.store_name);
  $('draft-shipping').innerHTML=c.shipping_templates?.length?c.shipping_templates.map(t=>`<option value="${esc(t.id)}">${esc(t.name)}</option>`).join(''):'<option value="">尚未取得店铺运费模板</option>';
  $('draft-dispatch').innerHTML=c.dispatch_values?.length?c.dispatch_values.map(v=>`<option value="${esc(v)}">${esc(v)}</option>`).join(''):'<option value="">尚未取得店铺发货设置</option>';
  $('draft-dialog').showModal();await requestDraftPreview();
}
async function requestDraftPreview(){const ids=chosen();draftPreview=null;$('confirm-drafts').disabled=true;
  const request=++workflowRequest,mode=workflowMode;$('draft-precheck').disabled=true;
  $('draft-content').innerHTML='<p class="muted">正在逐条检查商品、店铺和素材…</p>';
  try{const result=await api('/api/merchant/preview',{goods_ids:workflowIds.length?workflowIds:ids,mode,authorize:$('authorize-materials').checked});
    if(request!==workflowRequest||mode!==workflowMode||!$('draft-dialog').open)return;draftPreview=result;
    $('draft-content').innerHTML=`<p class="muted">${esc(result.message)} 可执行 ${result.items.length} 件，待处理 ${result.errors.length} 件。</p>`+renderErrors(result.errors)+result.items.map((p,index)=>`<details class="preview-box" data-plan="${index}"><summary>${esc(p.product.title)} · ${p.product.skus.length} 条 SKU${p.missing_image_count?` · ${p.missing_image_count} 张图片将在执行时下载`:''}</summary><div class="plan-content"></div></details>`).join('');
    $('draft-content').querySelectorAll('[data-plan]').forEach(node=>node.addEventListener('toggle',()=>{if(!node.open||node.dataset.rendered)return;node.dataset.rendered='1';const p=result.items[Number(node.dataset.plan)];node.querySelector('.plan-content').innerHTML=`<div class="detail-meta"><span>目标店铺 ${esc(p.store_name)}</span><span>沿用页面运费模板</span><span>${esc(p.settings.dispatch_label)}</span><span>参考价拟定 ${money(p.settings.reference_price_cents)}</span></div><p class="muted">${Object.entries(p.settings.attributes).map(([k,v])=>`${esc(k)}：${esc(Array.isArray(v)?v.join('、'):v)}`).join('；')}</p><p class="muted">商品自身品牌：${esc(p.settings.product_brand||'待确认')}</p>${gallery(p.product.main_images)}${skuTable(p.product)}<h4>详情图</h4>${gallery(p.product.detail_images)}`;}));
    $('confirm-drafts').disabled=!result.items.length;
  }finally{if(request===workflowRequest)$('draft-precheck').disabled=false;}
}
$('links').addEventListener('input',()=>{$('link-count').textContent=`${$('links').value.trim().split(/[\s，,；;]+/).filter(Boolean).length} / ${MAX_BATCH} 条链接`;});
$('start-collect').addEventListener('click',()=>action(async()=>{const urls=$('links').value;if(!urls.trim())throw new Error('请先粘贴商品链接。');if(urls.trim().split(/[\s，,；;]+/).filter(Boolean).length>MAX_BATCH)throw new Error('每批最多输入50条商品链接。');$('start-collect').disabled=true;try{const result=await api('/api/collect',{urls,source:$('source').value});toast(`已加入 ${result.item_count} 条链接，正在使用原 Chrome 采集。`);await refresh();$('tasks').scrollIntoView({behavior:'smooth',block:'nearest'});}finally{$('start-collect').disabled=false;}}));
$('search').addEventListener('input',renderProducts);
$('select-all').addEventListener('change',()=>{
  if($('select-all').checked){for(const p of visibleProducts()){if(selected.size>=MAX_BATCH)break;selected.add(p.goods_id);}if(visibleProducts().some(p=>!selected.has(p.goods_id)))toast('每批最多选择50件，已选满。');}
  else{for(const p of visibleProducts())selected.delete(p.goods_id);}
  renderProducts();
});
document.addEventListener('change',event=>{if(event.target.dataset.select){if(event.target.checked){if(selected.size>=MAX_BATCH&&!selected.has(event.target.dataset.select)){event.target.checked=false;toast('每批最多选择50件。');}else selected.add(event.target.dataset.select);}else selected.delete(event.target.dataset.select);renderProducts();}});
document.addEventListener('click',event=>{const button=event.target.closest('button');if(!button)return;
  if(button.dataset.close)$(button.dataset.close).close();
  if(button.dataset.detail)action(()=>showDetail(button.dataset.detail));
  if(button.dataset.cancel)action(async()=>{const r=await api(`/api/jobs/${button.dataset.cancel}/cancel`,{});toast(r.message);await refresh();});
  if(button.dataset.retry)action(async()=>{await api(`/api/jobs/${button.dataset.retry}/retry`,{});toast('已建立新的采集任务。');await refresh();});
});
for(const id of ['connect-browser','browser-nav'])$(id).addEventListener('click',()=>$('browser-dialog').showModal());
$('open-connection-settings').addEventListener('click',()=>action(async()=>{toast((await api('/api/browser/settings',{})).message);}));
$('batch-edit').addEventListener('click',()=>action(async()=>{const ids=chosen();editPreview=null;$('apply-edit').disabled=true;$('edit-preview').hidden=true;$('edit-count').textContent=`· ${ids.length} 件`;$('edit-dialog').showModal();}));
$('edit-form').addEventListener('input',()=>{editPreview=null;$('apply-edit').disabled=true;$('edit-preview').hidden=true;});
$('edit-form').addEventListener('submit',event=>{event.preventDefault();action(async()=>{editPreview=await api('/api/edits/preview',{goods_ids:chosen(),rules:readRules()});$('edit-preview').innerHTML=renderErrors(editPreview.errors)+`<div class="preview-box"><strong>${editPreview.items.length} 件商品可应用修改</strong>${editPreview.items.map(p=>`<div class="preview-item"><div class="old-title">${esc(p.before_title)}</div><div class="new-title">${esc(p.after_title)}</div><p class="muted">SKU ${p.before_skus} → ${p.after_skus}${p.missing.length?` · ${p.missing.length} 项信息或后台映射待补`:''}</p></div>`).join('')}</div>`;$('edit-preview').hidden=false;$('apply-edit').disabled=!editPreview.items.length;$('edit-preview').scrollIntoView({block:'nearest',behavior:'smooth'});});});
$('apply-edit').addEventListener('click',()=>action(async()=>{if(!editPreview)throw new Error('请先预览修改。');$('apply-edit').disabled=true;try{const result=await api('/api/edits/apply',{preview_id:editPreview.preview_id});$('edit-dialog').close();toast(`已保存 ${result.applied} 件商品的本地修改稿。`);editPreview=null;await refresh();}finally{$('apply-edit').disabled=false;}}));
$('reset-edits').addEventListener('click',()=>action(async()=>{const ids=chosen();if(!window.confirm(`恢复这 ${ids.length} 件商品的原始采集值？只会清除本地修改稿。`))return;await api('/api/edits/reset',{goods_ids:ids});toast('已恢复原始采集值。');await refresh();}));
$('save-drafts').addEventListener('click',()=>action(()=>previewDrafts('save')));
$('fill-products').addEventListener('click',()=>action(()=>previewDrafts('fill')));
$('check-products').addEventListener('click',()=>action(()=>previewDrafts('check')));
$('draft-precheck').addEventListener('click',()=>action(requestDraftPreview));
for(const id of ['draft-shipping','draft-dispatch'])$(id).addEventListener('change',()=>{draftPreview=null;$('confirm-drafts').disabled=true;$('draft-content').textContent='设置已变化，请重新预检。';});
$('authorize-materials').addEventListener('change',()=>{++workflowRequest;draftPreview=null;$('confirm-drafts').disabled=true;$('draft-precheck').disabled=false;$('draft-content').textContent='授权选项已变化，请点重新预检。';});
$('confirm-drafts').addEventListener('click',()=>action(async()=>{if(!draftPreview?.items.length)throw new Error('没有通过预检的商品。');$('confirm-drafts').disabled=true;try{const result=await api('/api/merchant/commit',{preview_id:draftPreview.preview_id,confirmed:true});$('draft-dialog').close();toast(result.mode==='save'?'本批草稿已排队，保存后会重新打开核验。':result.mode==='fill'?'批量填写已排队，不保存草稿。':'页面检查已排队，不修改、不保存。');await refresh();$('tasks').scrollIntoView({block:'nearest'});}catch(error){$('confirm-drafts').disabled=false;throw error;}}));
$('verify').addEventListener('click',()=>action(async()=>{await api('/api/verify',{goods_ids:chosen()});toast('已建立回读核验任务。');await refresh();}));
$('export-product').addEventListener('click',()=>{if(!detailProduct)return;const blob=new Blob([JSON.stringify(detailProduct,null,2)],{type:'application/json'});const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download=`商品-${detailProduct.goods_id}.json`;a.click();URL.revokeObjectURL(url);});
action(refresh);setInterval(()=>action(refresh),2000);
