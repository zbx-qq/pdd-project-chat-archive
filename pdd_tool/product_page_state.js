() => {
  // Read allowlisted product fields from the already-rendered page. Never
  // serialize the store, account objects, network clients, or rawData wholesale.
  const expected = new URL(location.href).searchParams.get('goods_id');
  const select = (obj, keys) => Object.fromEntries(keys.filter(k => obj && Object.hasOwn(obj, k)).map(k => [k, obj[k]]));
  const asList = value => {
    // The observed MobX observable arrays have [object Array] and indexed
    // elements but Array.isArray is false. Bound the read before copying.
    if (!value || Object.prototype.toString.call(value) !== '[object Array]' ||
        !Number.isSafeInteger(value.length) || value.length < 0 || value.length > 20000) return null;
    return Array.from(value);
  };
  const matches = goods => goods && typeof goods === 'object' &&
    (!expected || String(goods.goodsID ?? goods.goods_id) === expected);
  let init = window.rawData?.store?.initDataObj;
  let goods = matches(init?.goods) ? init.goods : null;
  let source = 'window_raw_data';
  if (!goods && init?.needLogin !== true) {
    // Observed React/MobX page clears window.rawData after hydration. Follow
    // Fiber child/sibling links only; do not walk arbitrary account state.
    const root = document.querySelector('#main')?._reactRootContainer?.current;
    const stack = root ? [root] : [];
    const seen = new Set();
    while (stack.length && seen.size < 5000 && !goods) {
      const fiber = stack.pop();
      if (!fiber || seen.has(fiber)) continue;
      seen.add(fiber);
      const props = fiber.memoizedProps;
      const candidateInit = props?.store?.initDataObj;
      for (const candidate of [candidateInit?.goods, props?.goods]) {
        if (matches(candidate) && (candidate.goodsID || candidate.goods_id)) {
          goods = candidate;
          init = candidateInit || null;
          source = 'react_mobx_rendered_product';
          break;
        }
      }
      if (fiber.sibling) stack.push(fiber.sibling);
      if (fiber.child) stack.push(fiber.child);
    }
  }
  if (!goods) return {need_login:init?.needLogin === true, goods:null};
  const camel = Object.hasOwn(goods, 'goodsID') && Object.hasOwn(goods, 'goodsName');
  const result = select(goods, camel ? ['goodsID','goodsName','catID','minOnSaleGroupPriceInCent'] : ['goods_id','goods_name','category_id']);
  const galleries = camel ? ['topGallery','detailGallery'] : ['gallery','detail_gallery'];
  for (const key of galleries) {
    const images = asList(goods[key]);
    if (images) result[key] = images.map(image =>
      typeof image === 'string' ? image : select(image, ['url','image_url','thumb_url']));
  }
  const skus = asList(goods.skus);
  if (skus) result.skus = skus.map(sku => {
    const row = select(sku, camel ? ['skuId','goodsId','groupPrice','normalPrice','quantity','thumbUrl','isOnsale'] :
      ['sku_id','group_price','normal_price','quantity','thumb_url']);
    const specs = asList(sku.specs);
    if (specs) row.specs = specs.map(spec =>
      select(spec, ['spec_key','spec_value','spec_id','spec_key_id','spec_value_id']));
    return row;
  });
  // Candidate parameter containers, read only below the matched product.
  // Never stringify arbitrary nested values or the complete goods object.
  const parameterKeys=['attributes','goodsProperties','goodsProperty','goods_properties',
    'goods_property','goods_property_list','properties','propertys'];
  const nameKeys=['name','key','property_name','propertyName','pname'];
  const valueKeys=['value','name','value_name','valueName','vvalue','vname'];
  const candidates=[], fields=[];
  for(const key of parameterKeys){
    const value=goods[key];
    if(value==null)continue;
    const list=asList(value);
    fields.push({field:key,type:list?'list':typeof value,count:list?.length??null});
    if(!list)continue;
    const items=[];
    for(const item of list.slice(0,200)){
      if(!item||typeof item!=='object')continue;
      const row=select(item,[...nameKeys,'ref_pid','pid','property_id','propertyId','id']);
      // Explicit scalar allowlist prevents a value object leaking account data.
      for(const k of Object.keys(row))if(!['string','number'].includes(typeof row[k]))delete row[k];
      for(const k of ['values','value','property_value','propertyValue','vvalue','vname']){
        const raw=item[k], values=asList(raw);
        if(typeof raw==='string')row[k]=raw.slice(0,500);
        else if(values)row[k]=values.slice(0,100).map(v=>typeof v==='string'?v.slice(0,500):select(v,valueKeys))
          .map(v=>typeof v==='string'?v:Object.fromEntries(Object.entries(v).filter(([k,x])=>typeof x==='string').map(([k,x])=>[k,x.slice(0,500)])));
      }
      items.push(row);
    }
    candidates.push({source:'goods.'+key,items});
  }
  // Read table/dl rows only inside an explicit product-parameter region.
  // Reviews, recommendation cards and account panels are never scanned.
  const regions=document.querySelectorAll('[data-testid="goods-properties"],[data-testid="goods-parameters"],.goods-properties,.goods-property,.goods-params');
  for(const region of regions){
    const items=[];
    for(const row of region.querySelectorAll('tr')){
      const cells=Array.from(row.children).filter(el=>['TD','TH'].includes(el.tagName));
      if(cells.length===2)items.push({name:cells[0].textContent.trim(),value:cells[1].textContent.trim()});
    }
    for(const dt of region.querySelectorAll('dt')){
      if(dt.nextElementSibling?.tagName==='DD')items.push({name:dt.textContent.trim(),value:dt.nextElementSibling.textContent.trim()});
    }
    if(items.length)candidates.push({source:'product_parameter_dom',items:items.slice(0,200)});
  }
  return {need_login:init?.needLogin === true, goods:result,
          schema:camel ? 'pdd_camel_goods_yuan_v1' : 'pdd_snake_goods_cents_v1',
          page_state_source:source, attribute_candidates:candidates,
          attribute_probe:{fields,parameter_region_count:regions.length,
            related_field_names:Object.keys(goods).filter(key=>/prop|param|attr/i.test(key)).slice(0,100)}};
}
