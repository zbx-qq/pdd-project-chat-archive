async ({product}) => {
  const form = window.__pddHttpDraftForm;
  const runtime = window.__pddHttpRequire;
  if (!form || !runtime) throw Error('没有取得当前商品编辑页的保存模块。');
  await runtime.e(86);
  const serializer = runtime('gkyT');
  if (typeof serializer.generateAllValues !== 'function' || typeof serializer.saveGoods !== 'function') {
    throw Error('商家页面保存模块版本已变化，已停止。');
  }
  const values = JSON.parse(JSON.stringify(serializer.generateAllValues(
    form.formApi.values, form.props.beastFormApi, form.props.providerValues
  )));
  if (String(values.basic.cat_id) !== String(product.category_id)) throw Error('商品类目与编辑页不一致。');
  if (Number(values.service.is_shop) !== 0) throw Error('当前是已上架商品编辑页，停止。');
  values.basic.goods_name = product.title;
  values.basic.goods_desc = product.title;
  const merchantImage = url => {
    if (!product._merchant_images) return {url, file_id: null}; // capture-only preview
    const image = product._merchant_images[url];
    if (!image?.url) throw Error('商家图片尚未上传完整。');
    return {url: image.url, file_id: image.file_id};
  };
  values.basic.carousel_gallery = product.main_images.map(merchantImage);
  values.basic.detail_gallery = product.detail_images.map(merchantImage);
  values.basic.carousel_video = [];
  values.basic.detail_video = [];

  const pending = [];
  for (const attribute of product.attributes || []) {
    const field = (values.basic.propertys || []).find(p =>
      String(p.ref_pid) === String(attribute.id) || p.name_alias === attribute.name
    );
    if (!field) { pending.push(attribute.name); continue; }
    const options = field.values?.content || [];
    const labels = attribute.values?.length ? attribute.values : [attribute.value];
    const ids = labels.map(label => options.find(o => o.value === label)?.vid);
    if (!ids.length || ids.some(id => id === undefined)) { pending.push(attribute.name); continue; }
    field.value = Array.isArray(field.value) || field.choose_max_num > 1 ? ids : ids[0];
  }

  const dimensions = Object.keys(product.skus[0].specs);
  values.spec.parentSpecArr = dimensions.map(name => ({
    parent_spec_id: product.skus[0].source_spec_ids[name].key_id,
    parent_spec_name: name,
    noteChecked: false
  }));
  values.spec.specRows = dimensions.length;
  values.newSpec.isSpec = false;
  values.sku.tableList = product.skus.map((sku, index) => ({
    id: index, limit_quantity: 0, quantity: 0,
    quantity_delta: sku.stock, quantityType: true,
    multi_price: sku.group_price_cents, price: sku.single_price_cents,
    activity_price: '', out_sku_sn: '', thumb_url: merchantImage(sku.image_url).url,
    thumb_url_file_id: merchantImage(sku.image_url).file_id,
    is_onsale: 1, oversea_sku: {}, weight: '',
    spec: dimensions.map(name => ({
      parent_spec_id: sku.source_spec_ids[name].key_id,
      parent_spec_name: name, spec_id: sku.source_spec_ids[name].value_id,
      v_value: sku.specs[name], isCustomizedSpec: 0
    }))
  }));
  // Work on a copy. Never call form.saveFn or click Save on an empty form.
  // The caller MUST intercept the outgoing draft write before invoking this.
  const preparation = {done: false, error: null};
  window.__pddHttpPreparation = preparation;
  serializer.saveGoods({
    boal: false, btnType: 3, isIntervalAutoSave: false,
    formApi: {values}, beastFormApi: {current: null},
    providerValues: form.props.providerValues
  }).then(() => { preparation.done = true; }, () => {
    preparation.done = true;
    preparation.error = '保存请求准备结束或被本机拦截。';
  });
  return {sku_count: values.sku.tableList.length, pending_attributes: pending};
}
