import { expect, test } from '@playwright/test';
import type { APIRequestContext } from '@playwright/test';

import { API, auth, loadFixtures } from './support/fixtures';

/**
 * ⑦ 空间邀请：复制链接 → 点链接 → 登录 → 接受 → 空间立刻可用。
 *
 * 这条链路原来只被后端单测覆盖（``test_identity.py`` 的 ``/invitations/accept``），
 * 前端 ``/accept-invitation`` 路由和「复制接受链接」的复制内容都没人端到端跑过；
 * 而 A 线合并时这段恰恰是丢过又被恢复的（见 ``docs/KNOWN_LIMITATIONS.md`` 修复记录）。
 *
 * 断言重点：
 *   1. 未登录点邀请链接时**不会丢 token**（``next`` 里带回本页，登录后自动跳回）；
 *   2. 接受成功后空间真的进了会话（``/auth/me`` 能看到新空间），不是只弹个 toast；
 *   3. 失败路径有明确文案：token 二次使用、邮箱不一致，都不能静默成功。
 */

const fx = loadFixtures();
const INVITEE = { email: fx.users.teacher.email, password: fx.password };

async function login(request: APIRequestContext, email: string, password: string): Promise<string> {
  const response = await request.post(`${API}/identity/auth/login`, { data: { email, password } });
  expect(response.ok(), `登录 ${email} 失败：${response.status()} ${await response.text()}`).toBe(true);
  return (await response.json()).access_token as string;
}

/** 让 owner（middle 账号）新建一个空间，并发出一个邀请；返回空间 ID 与邀请 token。 */
async function createSpaceAndInvite(
  request: APIRequestContext,
  inviteeEmail: string,
): Promise<{ spaceId: string; spaceName: string; token: string }> {
  const ownerLogin = await login(request, fx.users.middle.email, fx.password);
  const spaceName = `邀请验收空间 ${Date.now()}`;
  const created = await request.post(`${API}/identity/spaces`, {
    data: { name: spaceName, stage_tag: 'middle', kind: 'individual' },
    headers: auth(ownerLogin),
  });
  expect(created.status(), await created.text()).toBe(201);
  const spaceId = (await created.json()).space_id as string;

  const switched = await request.post(`${API}/identity/auth/switch-space`, {
    data: { space_id: spaceId },
    headers: auth(ownerLogin),
  });
  expect(switched.status(), await switched.text()).toBe(200);

  const invited = await request.post(`${API}/identity/spaces/${spaceId}/invite`, {
    data: { email: inviteeEmail, role: 'teacher' },
    headers: auth((await switched.json()).access_token as string),
  });
  expect(invited.status(), await invited.text()).toBe(201);
  const invitation = await invited.json();
  // 测试环境没配 SMTP：接口必须如实回报「没发信」，前端据此提示复制链接。
  expect(invitation.email_sent, '未配置 SMTP 时 email_sent 必须是 false').toBe(false);
  return { spaceId, spaceName, token: invitation.token as string };
}

test('点邀请链接 → 登录 → 接受，空间立即进会话', async ({ page }) => {
  const { spaceId, spaceName, token } = await createSpaceAndInvite(page.request, INVITEE.email);

  // ---- 1. 未登录打开链接：引导登录，且 token 不丢
  await page.goto(`/accept-invitation?token=${encodeURIComponent(token)}`);
  await expect(page.getByRole('heading', { name: '接受空间邀请' })).toBeVisible();
  const loginLink = page.getByRole('link', { name: '去登录' });
  await expect(loginLink).toBeVisible();
  const href = await loginLink.getAttribute('href');
  expect(href, '登录链接必须带回 next，否则 token 会丢').toContain('next=');

  // ---- 2. 登录后自动回到邀请页，token 已预填
  await loginLink.click();
  await expect(page).toHaveURL(/\/login\?next=/);
  await page.getByLabel('邮箱').fill(INVITEE.email);
  await page.getByLabel('密码').fill(INVITEE.password);
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await expect(page, '登录后应自动回到邀请页而不是停在首页').toHaveURL(/\/accept-invitation\?token=/);
  await expect(page.locator('#invite-token')).toHaveValue(token);

  // ---- 3. 接受邀请
  await page.getByRole('button', { name: '接受邀请' }).click();
  await expect(page.getByRole('heading', { name: '已加入空间' })).toBeVisible();
  await expect(page.getByRole('link', { name: '进入今日任务' })).toBeVisible();

  // ---- 4. 空间真的进了会话（不只是前端塞了个卡片）
  const inviteeLogin = await login(page.request, INVITEE.email, INVITEE.password);
  const me = await page.request.get(`${API}/identity/auth/me`, { headers: auth(inviteeLogin) });
  expect(me.ok()).toBe(true);
  const spaces = ((await me.json()).spaces ?? []) as Array<{
    space?: { space_id?: string; name?: string };
    role?: string;
  }>;
  expect(
    spaces.some((entry) => entry.space?.space_id === spaceId || entry.space?.name === spaceName),
    `新空间未进 /auth/me：${JSON.stringify(spaces)}`,
  ).toBe(true);
});

test('同一个 token 二次使用会被拒绝，不会重复入组', async ({ page }) => {
  const { token } = await createSpaceAndInvite(page.request, INVITEE.email);
  const inviteeLogin = await login(page.request, INVITEE.email, INVITEE.password);

  const first = await page.request.post(`${API}/identity/invitations/accept`, {
    data: { token },
    headers: auth(inviteeLogin),
  });
  expect(first.status(), await first.text()).toBe(200);

  const second = await page.request.post(`${API}/identity/invitations/accept`, {
    data: { token },
    headers: auth(inviteeLogin),
  });
  expect(second.ok()).toBe(false);
  const body = (await second.json()) as { error?: { code?: string } };
  expect(['invitation_not_found', 'invitation_expired']).toContain(body.error?.code);
});

test('邮箱不一致时拒绝，并把原因显示在页面上', async ({ page }) => {
  // 邀请一个不存在的人，再用 teacher 的账号去接受 → 必须明确报错
  const { token } = await createSpaceAndInvite(page.request, 'nobody-invited@example.com');

  await page.goto(`/accept-invitation?token=${encodeURIComponent(token)}`);
  await page.getByRole('link', { name: '去登录' }).click();
  await page.getByLabel('邮箱').fill(INVITEE.email);
  await page.getByLabel('密码').fill(INVITEE.password);
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await expect(page).toHaveURL(/\/accept-invitation\?token=/);

  await page.getByRole('button', { name: '接受邀请' }).click();
  const alert = page.locator('[role="alert"]').first();
  await expect(alert).toBeVisible();
  await expect(alert).toContainText('邮箱');
  await expect(page.getByRole('heading', { name: '已加入空间' })).toHaveCount(0);
});