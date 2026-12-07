async (payload) => {
  const {
    api,
    v = '1.0',
    data = {},
    method = 'GET',
    needLogin = false,
    timeoutMs = 15000,
    extraParams = {}
  } = payload;

  if (!window.lib || !window.lib.mtop || typeof window.lib.mtop.request !== 'function') {
    return {
      ok: false,
      error_type: 'NO_MTOP_SDK',
      ret: [],
      data: null,
      error_message: 'window.lib.mtop.request is not available on current page'
    };
  }

  const isPost = String(method).toUpperCase() === 'POST';

  const reqParams = {
    api,
    v,
    data: typeof data === 'string' ? JSON.parse(data) : data,
    type: isPost ? 'POST' : 'GET',
    dataType: isPost ? 'originaljson' : 'jsonp',
    ecode: needLogin ? 1 : 0,
    sessionOption: 'AutoLoginOnly',
    H5Request: true,
    timeout: timeoutMs,
    ...extraParams
  };

  if (needLogin) {
    reqParams.needLogin = true;
    reqParams.LoginRequest = true;
  }

  let timer;
  const timeoutPromise = new Promise((resolve) => {
    timer = setTimeout(() => {
      resolve({
        ok: false,
        error_type: 'TIMEOUT',
        ret: [],
        data: null,
        error_message: `mtop.request timed out after ${timeoutMs}ms`
      });
    }, timeoutMs + 1000);
  });

  const mtopPromise = Promise.resolve()
    .then(() => window.lib.mtop.request(reqParams))
    .then((res) => {
      const ret = Array.isArray(res?.ret) ? res.ret : [];
      const isSuccess = ret.some((r) => String(r).split('::')[0] === 'SUCCESS');
      return {
        ok: isSuccess,
        error_type: isSuccess ? null : 'MTOP_RET_ERROR',
        ret,
        data: res?.data ?? null,
        error_message: isSuccess ? null : ret.join(' | ')
      };
    })
    .catch((err) => {
      const ret = Array.isArray(err?.ret) ? err.ret : [];
      const msg = ret.length > 0
        ? ret.join(' | ')
        : (err?.message || String(err));
      return {
        ok: false,
        error_type: ret.length > 0 ? 'MTOP_RET_ERROR' : 'JS_EXCEPTION',
        ret,
        data: err?.data ?? null,
        error_message: msg
      };
    });

  try {
    return await Promise.race([mtopPromise, timeoutPromise]);
  } finally {
    clearTimeout(timer);
  }
}
