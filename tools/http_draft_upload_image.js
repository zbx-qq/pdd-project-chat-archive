async params => {
  const upload = async ({base64, name, mime}) => {
  const runtime = window.__pddHttpRequire;
  if (!runtime) throw Error('未取得商家页面的上传模块。');
  // Same modules and endpoints used by this frontend's local-image uploader.
  const http = runtime('gb/g');
  const domains = runtime('zDJg');
  if (typeof http.post !== 'function' || typeof domains.getOtherDomain !== 'function') {
    throw Error('商家图片上传模块版本已变化。');
  }
  const decoded = atob(base64);
  const bytes = Uint8Array.from(decoded, character => character.charCodeAt(0));
  const image = new File([bytes], name, {type: mime});
  const signature = await http.post('/galerie/business/get_signature', {bucket_tag: 'mms-goods-image'});
  if (!signature || typeof signature.signature !== 'string' || !signature.signature) {
    throw Error('商家图片上传凭据未返回，未发送图片。');
  }
  const domain = await domains.getOtherDomain('file');
  const endpoints = await http.post(domain.replace(/\/$/, '') + '/api/galerie/get_endpoint', {bucket_tag: 'mms-goods-image'});
  const endpoint = endpoints?.endpoint;
  const form = new FormData();
  form.append('upload_sign', signature.signature);
  form.append('image', image);
  form.append('pic_operations', JSON.stringify({rules: [{
    rule: 'imageMogr2/format/jpeg/quality/' + (mime === 'image/png' ? '90' : '80') + '|imageView2/2/w/2000/h/2000'
  }]}));
  const uploaded = await http.post('https://' + endpoint + '/v3/store_image', form, {dataType: 'file'});
  if (!uploaded || typeof uploaded.url !== 'string' || !uploaded.url) {
    throw Error('商家图片上传没有返回有效地址。');
  }
  // Register in the merchant's image space, as the native /file/create helper
  // does. Return only the asset identity; never expose the upload credential.
  const fileId = await http.post('/garner/mms/file/create', {
    url: uploaded.url, extension: 'jpeg', name: name.replace(/\.[^.]+$/, '')
  });
  return {url: uploaded.url, file_id: fileId};
  };
  let timer;
  try {
    return await Promise.race([
      upload(params),
      new Promise((resolve, reject) => {
        timer = setTimeout(() => reject(Error('单张商家图片上传超过45秒，未提交草稿；已完成图片保留。')), 45000);
      })
    ]);
  } finally {
    clearTimeout(timer);
  }
}
