'use strict';
let licenseWasBlocked=false,licenseShown=false,issuedLicense=null;
const licenseButtons=['start-collect','batch-edit','reset-edits','delete-products','fill-products','save-drafts','confirm-drafts','apply-edit','open-connection-settings','save-license-shop'];
function licenseDate(value){return value?new Date(value).toLocaleString('zh-CN',{hour12:false}):'—';}
function renderLicense(value){
  const status=value||{active:true,can_issue:false,message:'开发环境'};
  $('license-status').textContent=status.can_issue?'卖方管理版':status.active?`有效期至 ${licenseDate(status.expires_at)}`:status.message;
  $('license-heading').textContent=status.can_issue?'卖方管理版':status.active?'授权已激活':'授权未生效';
  $('license-expiry').textContent=status.can_issue?'卖方管理版可生成授权码':status.expires_at?licenseDate(status.expires_at):'请输入卖方提供的授权码';
  $('license-message').textContent=status.message;
  $('license-issuer').hidden=!status.can_issue;$('license-activation').hidden=!!status.can_issue;
  $('download-customer-app').disabled=!status.package_ready;
  $('license-package-note').textContent=status.package_ready?'程序只需下载一次；不同客户使用各自的授权码。':'买家程序尚未打包。';
  const blocked=!status.active;
  if(blocked){for(const id of licenseButtons)$(id).disabled=true;}
  else if(licenseWasBlocked){for(const id of licenseButtons)$(id).disabled=false;}
  licenseWasBlocked=blocked;
  if(blocked&&!licenseShown){licenseShown=true;$('license-dialog').showModal();}
  if(document.activeElement!==$('license-shop-name'))$('license-shop-name').value=snapshot.capabilities.store_name||'';
}
$('license-nav').addEventListener('click',()=>{$('license-dialog').showModal();renderLicense(snapshot.license);});
const expiryDefault=new Date(Date.now()+30*24*60*60*1000);
$('license-end').value=new Date(expiryDefault.getTime()-expiryDefault.getTimezoneOffset()*60000).toISOString().slice(0,16);
$('license-activate-form').addEventListener('submit',event=>{event.preventDefault();action(async()=>{
  $('license-activate-button').disabled=true;
  try{await api('/api/license/activate',{code:$('license-code').value.trim()});location.reload();}
  finally{$('license-activate-button').disabled=false;}
});});
$('license-issue-form').addEventListener('submit',event=>{event.preventDefault();action(async()=>{
  const expiry=new Date($('license-end').value);if(!Number.isFinite(expiry.getTime()))throw new Error('请选择到期时间。');
  $('license-issue-button').disabled=true;
  try{issuedLicense=await api('/api/license/issue',{expires_at:expiry.toISOString()});
    $('issued-license-code').value=issuedLicense.code;$('issued-license-summary').textContent=`到期 ${licenseDate(issuedLicense.expires_at)}`;
    $('license-result').hidden=false;toast('授权码已生成，把买家程序和授权码发给客户即可。');
  }finally{$('license-issue-button').disabled=false;}
});});
$('copy-license-code').addEventListener('click',()=>action(async()=>{
  try{await navigator.clipboard.writeText($('issued-license-code').value);toast('授权码已复制。');}
  catch{$('issued-license-code').select();toast('已选中授权码，请按 Ctrl+C 复制。');}
}));
function licenseDownload(blob,name){const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
$('save-license-code').addEventListener('click',()=>{if(!issuedLicense)return;licenseDownload(new Blob([`到期：${licenseDate(issuedLicense.expires_at)}\r\n授权码：\r\n${issuedLicense.code}\r\n`],{type:'text/plain;charset=utf-8'}),'授权码.txt');});
$('download-customer-app').addEventListener('click',()=>action(async()=>{
  $('download-customer-app').disabled=true;toast('正在准备下载买家程序…');
  try{const response=await fetch('/api/license/download',{headers:{'X-PDD-Token':token}});if(!response.ok)throw new Error((await response.json()).message);
    licenseDownload(await response.blob(),'商品工作台.exe');toast('买家程序已下载。');
  }finally{$('download-customer-app').disabled=false;}
}));
$('license-shop-form').addEventListener('submit',event=>{event.preventDefault();action(async()=>{
  await api('/api/license/shop',{store_name:$('license-shop-name').value.trim()});toast('目标店铺已保存。');await refresh();
});});
