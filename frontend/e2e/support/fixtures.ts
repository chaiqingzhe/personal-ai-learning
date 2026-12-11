import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import type { APIRequestContext, Page } from '@playwright/test';

/**
 * B4 端到端用例的共享夹具。
 *
 * 数据集由 ``backend/scripts/seed_b4_e2e.py`` 生成（真实 PostgreSQL），
 * ID 是 uuid5 派生的固定值，所以用例里可以直接断言。
 */

export type Role = 'teacher' | 'middle' | 'college';

export interface Fixtures {
  password: string;
  users: Record<Role, { id: string; email: string }>;
  spaces: Record<'middle' | 'college', { id: string; name: string }>;
  questions: {
    middle_published: string;
    middle_pending: string;
    college_published: string;
    middle_personal: string;
  };
}

const HERE = dirname(fileURLToPath(import.meta.url));

export function loadFixtures(): Fixtures {
  const path = resolve(HERE, '..', '.fixtures.json');
  return JSON.parse(readFileSync(path, 'utf8')) as Fixtures;
}

export const API = '/api/v1';

/** 登录 → 切空间，拿到带 ``space_id`` 声明的访问令牌。 */
export async function spaceToken(request: APIRequestContext, role: Role): Promise<string> {
  const fx = loadFixtures();
  const spaceId = role === 'college' ? fx.spaces.college.id : fx.spaces.middle.id;

  const login = await request.post(`${API}/identity/auth/login`, {
    data: { email: fx.users[role].email, password: fx.password },
  });
  if (!login.ok()) throw new Error(`login ${role} failed: ${login.status()} ${await login.text()}`);

  const switched = await request.post(`${API}/identity/auth/switch-space`, {
    data: { space_id: spaceId },
    headers: { Authorization: `Bearer ${(await login.json()).access_token}` },
  });
  if (!switched.ok()) throw new Error(`switch-space failed: ${switched.status()} ${await switched.text()}`);
  return (await switched.json()).access_token as string;
}

export function auth(token: string): Record<string, string> {
  return { Authorization: `Bearer ${token}` };
}

/**
 * 让浏览器以某个账号「已登录」状态启动。
 *
 * 直接写前端约定的 localStorage 键（``paigs.session.v1``），省掉每个用例都
 * 走一遍登录表单；登录表单本身由 ``01-entry`` 里的真实交互用例覆盖。
 */
export async function signIn(page: Page, role: Role): Promise<void> {
  const tokens = await spaceToken(page.request, role);
  const session = {
    accessToken: tokens,
    refreshToken: null,
    expiresAt: Date.now() + 15 * 60 * 1000,
    dev: null,
  };
  await page.addInitScript((value) => {
    window.localStorage.setItem('paigs.session.v1', JSON.stringify(value));
  }, session);
}