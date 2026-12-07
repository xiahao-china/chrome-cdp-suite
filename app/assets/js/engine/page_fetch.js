async ({url, method, headers, body, omitCreds}) => {
  const opt = {
    method: method || 'GET',
    headers: headers || {},
    credentials: omitCreds ? 'omit' : 'include',
  };
  if (body != null && String(opt.method).toUpperCase() !== 'GET') {
    opt.body = body;
  }
  try {
    const resp = await fetch(url, opt);
    const hdrs = {};
    resp.headers.forEach((v, k) => { hdrs[k] = v; });
    const buf = await resp.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let bin = '';
    for (let i = 0; i < bytes.length; i += 8192) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
    }
    const bodyB64 = btoa(bin);
    return {
      ok: true,
      status: resp.status,
      headers: hdrs,
      bodyB64,
      finalUrl: resp.url || url,
    };
  } catch (e) {
    return { ok: false, status: 0, error: String(e) };
  }
}
