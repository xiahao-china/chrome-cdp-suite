import assert from 'node:assert/strict';
import { test, before, after } from 'node:test';
import { createServer } from 'node:http';
import type { IncomingMessage, Server, ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  daemonBaseUrl,
  isCdpTransport,
  cdpMtopRequest,
  createCdpFetchLike,
  readDaemonCookie,
} from '../src/core/cdp-transport.js';
import { TaobaoError } from '../src/core/errors.js';
import { MtopClient } from '../src/core/mtop-client.js';

type RouteHandler = (
  req: { method: string; url: string; body: Record<string, unknown> },
  res: ServerResponse,
) => void | Promise<void>;

let server: Server;
let mockUrl = '';
let currentHandler: RouteHandler = (_req, res) => {
  res.writeHead(404, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify({ ok: false, error_message: 'unhandled mock route' }));
};

const origCdpUrl = process.env.TAOBAO_CDP_URL;
const origTransport = process.env.TAOBAO_TRANSPORT;
const origTimeoutPad = process.env.TAOBAO_CDP_TIMEOUT_PAD_MS;
const tempDirs: string[] = [];

function readJsonBody(req: IncomingMessage): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    req.on('data', (chunk: Buffer) => chunks.push(chunk));
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      if (!raw) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(raw) as Record<string, unknown>);
      } catch (err) {
        reject(err);
      }
    });
    req.on('error', reject);
  });
}

function sendJson(res: ServerResponse, status: number, payload: unknown): void {
  const data = Buffer.from(JSON.stringify(payload), 'utf8');
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': String(data.length),
  });
  res.end(data);
}

before(async () => {
  server = createServer((req, res) => {
    void (async () => {
      const body = await readJsonBody(req);
      await currentHandler({ method: req.method || 'GET', url: req.url || '/', body }, res);
    })().catch((err: unknown) => {
      if (!res.headersSent) {
        sendJson(res, 500, { ok: false, error_message: String(err) });
      }
    });
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const addr = server.address() as AddressInfo;
  mockUrl = `http://127.0.0.1:${addr.port}`;
  process.env.TAOBAO_CDP_URL = mockUrl;
  process.env.TAOBAO_CDP_TIMEOUT_PAD_MS = '50';
});

after(async () => {
  if (server) {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
  await Promise.all(tempDirs.map((dir) => rm(dir, { recursive: true, force: true })));
  if (origCdpUrl === undefined) delete process.env.TAOBAO_CDP_URL;
  else process.env.TAOBAO_CDP_URL = origCdpUrl;
  if (origTransport === undefined) delete process.env.TAOBAO_TRANSPORT;
  else process.env.TAOBAO_TRANSPORT = origTransport;
  if (origTimeoutPad === undefined) delete process.env.TAOBAO_CDP_TIMEOUT_PAD_MS;
  else process.env.TAOBAO_CDP_TIMEOUT_PAD_MS = origTimeoutPad;
});

// ── 1. 传输模式切换与地址解析
test('cdp-transport: isCdpTransport 与 daemonBaseUrl 环境变量解析', () => {
  const savedTransport = process.env.TAOBAO_TRANSPORT;
  const savedUrl = process.env.TAOBAO_CDP_URL;
  try {
    delete process.env.TAOBAO_TRANSPORT;
    assert.equal(isCdpTransport(), true, '未设置 TAOBAO_TRANSPORT 时默认走 CDP');
    process.env.TAOBAO_TRANSPORT = 'cdp';
    assert.equal(isCdpTransport(), true);
    process.env.TAOBAO_TRANSPORT = 'http';
    assert.equal(isCdpTransport(), false, 'TAOBAO_TRANSPORT=http 应回退纯 HTTP');

    delete process.env.TAOBAO_CDP_URL;
    assert.equal(daemonBaseUrl(), 'http://127.0.0.1:19222');
    process.env.TAOBAO_CDP_URL = 'http://127.0.0.1:29222///';
    assert.equal(daemonBaseUrl(), 'http://127.0.0.1:29222');
  } finally {
    if (savedTransport === undefined) delete process.env.TAOBAO_TRANSPORT;
    else process.env.TAOBAO_TRANSPORT = savedTransport;
    if (savedUrl === undefined) delete process.env.TAOBAO_CDP_URL;
    else process.env.TAOBAO_CDP_URL = savedUrl;
  }
});

// ── 2. cdpMtopRequest 成功分支（GET / POST / needLogin / 裸 SUCCESS）
test('cdpMtopRequest: 成功透传参数并返回 data（含 ecode=1 升级 needLogin 与裸 SUCCESS）', async () => {
  const received: Record<string, unknown>[] = [];
  currentHandler = (req, res) => {
    assert.equal(req.method, 'POST');
    assert.equal(req.url, '/mtop');
    received.push(req.body);
    sendJson(res, 200, {
      ok: true,
      ret: received.length === 1 ? ['SUCCESS::调用成功'] : ['SUCCESS'],
      data: { items: [{ id: '1001' }], seq: received.length },
      error_type: null,
      error_message: null,
    });
  };

  const res1 = await cdpMtopRequest(
    'mtop.relationrecommend.wirelessrecommend.recommend',
    '2.0',
    { q: '电阻' },
    { method: 'GET', referer: 'https://s.taobao.com/', extraParams: { ecode: '1' } },
    8000,
  );
  assert.deepEqual(res1, { items: [{ id: '1001' }], seq: 1 });
  assert.equal(received[0]?.needLogin, true, 'extraParams.ecode=1 应自动置 needLogin=true');
  assert.equal(received[0]?.referer, 'https://s.taobao.com/');
  assert.equal(received[0]?.method, 'GET');

  const res2 = await cdpMtopRequest(
    'mtop.trade.update.bag',
    '4.0',
    { cartId: '999' },
    { method: 'POST', extraParams: { needLogin: 'true' } },
  );
  assert.deepEqual(res2, { items: [{ id: '1001' }], seq: 2 });
  assert.equal(received[1]?.needLogin, true);
  assert.equal(received[1]?.method, 'POST');
});

// ── 3. cdpMtopRequest 风控 RGV587 / 登录态过期 / 令牌异常 / 通道异常
test('cdpMtopRequest: RGV587 与滑块风控映射为 RISK_CONTROL', async () => {
  for (const retCode of [
    'RGV587::哎哟喂,被挤爆啦,请稍后重试!',
    'FAIL_SYS_USER_VALIDATE::需要校验',
    'ANTI_CREEP::拦截',
  ]) {
    currentHandler = (_req, res) => {
      sendJson(res, 200, {
        ok: false,
        ret: [retCode],
        data: null,
        error_type: 'MTOP_RET_ERROR',
        error_message: retCode,
      });
    };
    await assert.rejects(
      () => cdpMtopRequest('mtop.test.risk', '1.0', {}),
      (err: unknown) => {
        assert.ok(err instanceof TaobaoError);
        assert.equal(err.code, 'RISK_CONTROL');
        assert.match(err.message, /风控/);
        return true;
      },
    );
  }
});

test('cdpMtopRequest: 登录态失效映射为 AUTH_REQUIRED', async () => {
  for (const retCode of [
    'FAIL_SYS_SESSION_EXPIRED::Session过期',
    'NOT_LOGIN::未登录',
    'FAIL_SYS_LOGIN_REQUIRED::请登录',
  ]) {
    currentHandler = (_req, res) => {
      sendJson(res, 200, {
        ok: false,
        ret: [retCode],
        data: null,
        error_type: 'MTOP_RET_ERROR',
        error_message: retCode,
      });
    };
    await assert.rejects(
      () => cdpMtopRequest('mtop.trade.query.bag', '5.0', {}),
      (err: unknown) => {
        assert.ok(err instanceof TaobaoError);
        assert.equal(err.code, 'AUTH_REQUIRED');
        assert.match(err.message, /登录态失效/);
        return true;
      },
    );
  }
});

test('cdpMtopRequest: 令牌异常映射为 NETWORK_ERROR 且带 tokenRetry=true', async () => {
  currentHandler = (_req, res) => {
    sendJson(res, 200, {
      ok: false,
      ret: ['FAIL_SYS_TOKEN_EXOIRED::令牌过期'],
      data: null,
      error_type: 'MTOP_RET_ERROR',
      error_message: 'FAIL_SYS_TOKEN_EXOIRED::令牌过期',
    });
  };
  await assert.rejects(
    () => cdpMtopRequest('mtop.test.token', '1.0', {}),
    (err: unknown) => {
      assert.ok(err instanceof TaobaoError);
      assert.equal(err.code, 'NETWORK_ERROR');
      const details = err.details as { tokenRetry?: boolean; ret?: string[] } | null;
      assert.equal(details?.tokenRetry, true);
      assert.deepEqual(details?.ret, ['FAIL_SYS_TOKEN_EXOIRED::令牌过期']);
      return true;
    },
  );
});

test('MtopClient + cdpMtopRequest: tokenRetry 时 GET 自动重试 1 次，POST 不重试防重复写入', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'tb-cdp-retry-'));
  tempDirs.push(dir);
  const savedTransport = process.env.TAOBAO_TRANSPORT;
  process.env.TAOBAO_TRANSPORT = 'cdp';
  try {
    let getCalls = 0;
    currentHandler = (_req, res) => {
      getCalls += 1;
      if (getCalls === 1) {
        sendJson(res, 200, {
          ok: false,
          ret: ['FAIL_SYS_TOKEN_EXOIRED::令牌过期'],
          data: null,
          error_type: 'MTOP_RET_ERROR',
          error_message: 'token expired',
        });
        return;
      }
      sendJson(res, 200, {
        ok: true,
        ret: ['SUCCESS::调用成功'],
        data: { retried: true },
        error_type: null,
        error_message: null,
      });
    };

    const client = new MtopClient({ runtimeDir: dir, timeoutMs: 2000 });
    const okData = await client.request('mtop.test.get', '1.0', { k: 1 }, { method: 'GET' });
    assert.deepEqual(okData, { retried: true });
    assert.equal(getCalls, 2, 'GET 遇到 tokenRetry 应自动重试一次');

    let postCalls = 0;
    currentHandler = (_req, res) => {
      postCalls += 1;
      sendJson(res, 200, {
        ok: false,
        ret: ['FAIL_SYS_TOKEN_EXOIRED::令牌过期'],
        data: null,
        error_type: 'MTOP_RET_ERROR',
        error_message: 'token expired',
      });
    };
    await assert.rejects(
      () => client.request('mtop.trade.update.bag', '4.0', { cartId: '1' }, { method: 'POST' }),
      (err: unknown) => err instanceof TaobaoError && err.code === 'NETWORK_ERROR',
    );
    assert.equal(postCalls, 1, 'POST 写操作遇到 tokenRetry 绝不自动重试');
  } finally {
    if (savedTransport === undefined) delete process.env.TAOBAO_TRANSPORT;
    else process.env.TAOBAO_TRANSPORT = savedTransport;
  }
});

test('cdpMtopRequest: 守护进程通道异常、业务 MTOP_ERROR 与 HTTP 500 分类准确', async () => {
  currentHandler = (_req, res) => {
    sendJson(res, 200, {
      ok: false,
      ret: [],
      data: null,
      error_type: 'NO_MTOP_SDK',
      error_message: 'window.lib.mtop.request is not available',
    });
  };
  await assert.rejects(
    () => cdpMtopRequest('mtop.test.nosdk', '1.0', {}),
    (err: unknown) => {
      assert.ok(err instanceof TaobaoError);
      assert.equal(err.code, 'NETWORK_ERROR');
      assert.equal((err.details as { errorType?: string } | null)?.errorType, 'NO_MTOP_SDK');
      return true;
    },
  );

  currentHandler = (_req, res) => {
    sendJson(res, 200, {
      ok: false,
      ret: ['FAIL_BIZ_ITEM_OFF_SHELF::商品已下架'],
      data: null,
      error_type: 'MTOP_RET_ERROR',
      error_message: 'FAIL_BIZ_ITEM_OFF_SHELF::商品已下架',
    });
  };
  await assert.rejects(
    () => cdpMtopRequest('mtop.test.biz', '1.0', {}),
    (err: unknown) => err instanceof TaobaoError && err.code === 'MTOP_ERROR',
  );

  currentHandler = (_req, res) => {
    res.writeHead(500, { 'Content-Type': 'text/plain' });
    res.end('daemon internal failure');
  };
  await assert.rejects(
    () => cdpMtopRequest('mtop.test.http500', '1.0', {}),
    (err: unknown) => err instanceof TaobaoError && err.code === 'NETWORK_ERROR' && /HTTP 500/.test(err.message),
  );
});

// ── 4. cdpFetch (createCdpFetchLike): page 模式、xhr 模式、raw bytes、失败分支
test('cdpFetch: page 模式与 xhr 模式分流、base64 字节还原与 x-final-url 合成', async () => {
  const cdpFetch = createCdpFetchLike();

  // page 模式：GET + Accept: text/html 且无 body
  let lastReq: Record<string, unknown> = {};
  currentHandler = (req, res) => {
    assert.equal(req.url, '/fetch');
    lastReq = req.body;
    sendJson(res, 200, {
      ok: true,
      status: 200,
      finalUrl: 'https://shop123.taobao.com/search.htm?redirected=1',
      bodyText: '<html><body>店铺首页</body></html>',
      alreadyDecoded: true,
      headers: { 'Content-Type': 'text/html; charset=utf-8' },
    });
  };
  const pageResp = await cdpFetch('https://shop123.taobao.com/', {
    method: 'GET',
    headers: { Accept: 'text/html,application/xhtml+xml' },
  });
  assert.equal(lastReq.mode, 'page');
  assert.equal(pageResp.ok, true);
  assert.equal(pageResp.status, 200);
  assert.equal((pageResp as { alreadyDecoded?: boolean }).alreadyDecoded, true);
  assert.equal(await pageResp.text?.(), '<html><body>店铺首页</body></html>');
  assert.equal(pageResp.headers.get?.('x-final-url'), 'https://shop123.taobao.com/search.htm?redirected=1');
  assert.equal(pageResp.headers.get?.('content-type'), 'text/html; charset=utf-8');
  assert.deepEqual(pageResp.headers.getSetCookie(), []);

  // xhr 模式：POST + body，回传 raw bytes (bodyB64)
  const rawBytes = Uint8Array.from([0x00, 0x01, 0xfe, 0xff, 0x41, 0x42]);
  currentHandler = (req, res) => {
    lastReq = req.body;
    sendJson(res, 200, {
      ok: true,
      status: 200,
      finalUrl: 'https://www.taobao.com/api/post_sample',
      bodyB64: Buffer.from(rawBytes).toString('base64'),
      alreadyDecoded: false,
      headers: { 'X-Custom-Header': 'ok' },
    });
  };
  const xhrResp = await cdpFetch('https://www.taobao.com/api/post_sample', {
    method: 'POST',
    headers: { Accept: 'text/html' },
    body: 'item_id=123',
  });
  assert.equal(lastReq.mode, 'xhr', '带 body 的 POST 必须走 xhr 模式');
  assert.equal((xhrResp as { alreadyDecoded?: boolean }).alreadyDecoded, false);
  const buf = await xhrResp.arrayBuffer?.();
  assert.ok(buf);
  assert.deepEqual(new Uint8Array(buf), rawBytes);
  assert.equal(xhrResp.headers.get?.('x-custom-header'), 'ok');
  assert.equal(xhrResp.headers.get?.('x-final-url'), null, '未重定向时不合成 x-final-url');

  // 失败分支
  currentHandler = (_req, res) => {
    sendJson(res, 200, { ok: false, status: 0, finalUrl: '', headers: {}, error_message: 'goto failed: net::ERR_ABORTED' });
  };
  await assert.rejects(
    () => cdpFetch('https://www.taobao.com/', { headers: { Accept: 'application/json' } }),
    (err: unknown) => err instanceof TaobaoError && err.code === 'NETWORK_ERROR' && /goto failed/.test(err.message),
  );
});

test('cdpFetch: asynSearch.htm 即使带 Accept: text/html 也强制走 xhr 模式', async () => {
  const cdpFetch = createCdpFetchLike();
  let lastReq: Record<string, unknown> = {};
  const gbkJsonpBytes = Buffer.from('\r\n\r\njsonp1("<div>ok</div>")', 'utf8');
  currentHandler = (req, res) => {
    assert.equal(req.url, '/fetch');
    lastReq = req.body;
    sendJson(res, 200, {
      ok: true,
      status: 200,
      finalUrl: String(req.body.url || ''),
      bodyB64: gbkJsonpBytes.toString('base64'),
      alreadyDecoded: false,
      headers: { 'Content-Type': 'text/html; charset=GBK' },
    });
  };

  const resp = await cdpFetch(
    'https://shop131282813.taobao.com/i/asynSearch.htm?_ksTS=1_1&callback=jsonp1&wid=24706531953',
    {
      method: 'GET',
      headers: { Accept: 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8' },
    },
  );
  assert.equal(lastReq.mode, 'xhr', 'asynSearch.htm 必须路由为 xhr 而非 page');
  assert.equal((resp as { alreadyDecoded?: boolean }).alreadyDecoded, false);
  const buf = await resp.arrayBuffer?.();
  assert.ok(buf);
  assert.deepEqual(Buffer.from(buf), gbkJsonpBytes);
});

// ── 5. readDaemonCookie
test('readDaemonCookie: 提取指定 Cookie 键，缺失或失败返回 null', async () => {
  currentHandler = (req, res) => {
    assert.equal(req.url, '/cookie');
    assert.equal(req.body.domain, 'taobao');
    sendJson(res, 200, { ok: true, domain: 'taobao', cookie: 'cna=abc; _tb_token_=tok_987654; unb=123' });
  };
  assert.equal(await readDaemonCookie('_tb_token_', 'taobao'), 'tok_987654');
  assert.equal(await readDaemonCookie('missing_key', 'taobao'), null);

  currentHandler = (_req, res) => {
    sendJson(res, 200, { ok: false, error_message: 'disconnected' });
  };
  assert.equal(await readDaemonCookie('_tb_token_', 'taobao'), null);
});

// ── 6. 客户端超时、取消中断（预取消 + 请求中取消）
test('cdpMtopRequest: 客户端请求超时抛出 NETWORK_ERROR 并附排障提示', async () => {
  currentHandler = async (_req, res) => {
    await new Promise((resolve) => setTimeout(resolve, 400));
    if (!res.writableEnded) {
      sendJson(res, 200, { ok: true, ret: ['SUCCESS'], data: {}, error_type: null, error_message: null });
    }
  };
  await assert.rejects(
    () => cdpMtopRequest('mtop.test.slow', '1.0', {}, {}, 80),
    (err: unknown) => {
      assert.ok(err instanceof TaobaoError);
      assert.equal(err.code, 'NETWORK_ERROR');
      assert.match(err.message, /超时/);
      assert.match(err.message, /--status/);
      return true;
    },
  );
});

test('cdpMtopRequest: AbortSignal 预取消与请求中取消均抛出 CANCELLED', async () => {
  // 预取消
  const preAborted = new AbortController();
  preAborted.abort();
  await assert.rejects(
    () => cdpMtopRequest('mtop.test.abort', '1.0', {}, { signal: preAborted.signal }, 2000),
    (err: unknown) => err instanceof TaobaoError && err.code === 'CANCELLED',
  );

  // 请求中取消
  currentHandler = async (_req, res) => {
    await new Promise((resolve) => setTimeout(resolve, 400));
    if (!res.writableEnded) {
      sendJson(res, 200, { ok: true, ret: ['SUCCESS'], data: {}, error_type: null, error_message: null });
    }
  };
  const midFlight = new AbortController();
  setTimeout(() => midFlight.abort(), 50);
  await assert.rejects(
    () => cdpMtopRequest('mtop.test.abort2', '1.0', {}, { signal: midFlight.signal }, 2000),
    (err: unknown) => err instanceof TaobaoError && err.code === 'CANCELLED',
  );
});

// ── 7. daemon 未启动友好提示
test('cdpMtopRequest: daemon 未启动时给出启动命令、--status/--stop 与 HTTP 回退提示', async () => {
  // 申请一个空闲端口并立即关闭，确保连接被拒绝
  const closedServer = createServer();
  await new Promise<void>((resolve) => closedServer.listen(0, '127.0.0.1', resolve));
  const deadPort = (closedServer.address() as AddressInfo).port;
  await new Promise<void>((resolve) => closedServer.close(() => resolve()));

  const prevUrl = process.env.TAOBAO_CDP_URL;
  process.env.TAOBAO_CDP_URL = `http://127.0.0.1:${deadPort}`;
  try {
    await assert.rejects(
      () => cdpMtopRequest('mtop.test.offline', '1.0', {}, {}, 2000),
      (err: unknown) => {
        assert.ok(err instanceof TaobaoError);
        assert.equal(err.code, 'NETWORK_ERROR');
        assert.match(err.message, /cdp_daemon\.py/);
        assert.match(err.message, /--status/);
        assert.match(err.message, /--stop/);
        assert.match(err.message, /TAOBAO_TRANSPORT=http/);
        return true;
      },
    );
  } finally {
    process.env.TAOBAO_CDP_URL = prevUrl;
  }
});
