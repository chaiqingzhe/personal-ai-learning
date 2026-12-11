import { expect, test } from '@playwright/test';

import { loadFixtures, spaceToken, auth } from './support/fixtures';

/**
 * ⑤ 日志与告警。
 *
 * 「出问题能查」是运维底线：每个错误响应必须带可检索的 ``request_id``，
 * 且响应头与响应体里的 ID 一致（这样前端报错截图 + 服务端日志能对上同一行）。
 * 健康检查同时反映数据库连通性，是发布后第一个要看的指标。
 */
const REQUEST_ID = /^[0-9a-f]{32}$/;

test.describe('日志与告警', () => {
  test('健康检查反映数据库真实连通', async ({ request }) => {
    const response = await request.get('/api/v1/health');
    expect(response.status()).toBe(200);
    const body = await response.json();
    expect(body.status).toBe('ok');
    expect(body.db).toBe('ok');
  });

  test('业务错误带 request_id，且响应头与响应体一致', async ({ request }) => {
    const token = await spaceToken(request, 'middle');

    const response = await request.get(
      '/api/v1/questions/00000000-0000-0000-0000-000000000000',
      { headers: auth(token) },
    );
    expect(response.status()).toBe(404);

    const body = await response.json();
    expect(body.error.code).toBe('question_not_found');
    expect(body.error.request_id).toMatch(REQUEST_ID);
    expect(response.headers()['x-request-id']).toBe(body.error.request_id);
  });

  test('认证失败同样留痕且不泄露账号是否存在', async ({ request }) => {
    const fx = loadFixtures();
    // 每次用不同的未知邮箱：限流按「邮箱 + IP」两维计数，固定邮箱重跑几次就会
    // 被锁成 429，让用例变成检测「上次跑过没」而不是检测泄漏。
    const unknownEmail = `nobody-${Date.now()}@b4.test`;
    const unknown = await request.post('/api/v1/identity/auth/login', {
      data: { email: unknownEmail, password: 'Wr0ng-password!' },
    });
    const wrongPassword = await request.post('/api/v1/identity/auth/login', {
      data: { email: fx.users.middle.email, password: 'Wr0ng-password!' },
    });

    // 失败限流本身是特性：同一 IP 连续砸密码会被 429。这里要验的是
    // 「两种失败对外的样子必须一样」，所以允许 401 或 429，但两者必须一致。
    const allowed = new Set([401, 429]);
    expect(allowed.has(unknown.status()), `未知邮箱返回了 ${unknown.status()}`).toBe(true);
    expect(wrongPassword.status(), '存在/不存在账号的响应码不一致 = 可探测').toBe(unknown.status());

    const a = await unknown.json();
    const b = await wrongPassword.json();
    expect(a.error.request_id).toMatch(REQUEST_ID);
    expect(b.error.request_id).toMatch(REQUEST_ID);
    // 两种情况对外错误码必须相同，否则等于给撞库的人一个「邮箱存在」探测口。
    expect(a.error.code).toBe(b.error.code);
  });
});