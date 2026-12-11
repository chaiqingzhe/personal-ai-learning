import { expect, test } from '@playwright/test';

import { loadFixtures } from './support/fixtures';

/**
 * ① 入口 JS 冒烟。
 *
 * 任务书要求「入口 JS 冒烟」：产物能加载、首屏能渲染、未捕获异常为零。
 * 这里不关心业务，只回答一个问题——**把包发出去，用户会不会看到白屏**。
 */
test.describe('入口 JS 冒烟', () => {
  test('首页可加载且无未捕获异常', async ({ page }) => {
    const pageErrors: string[] = [];
    page.on('pageerror', (error) => pageErrors.push(String(error)));

    const response = await page.goto('/', { waitUntil: 'networkidle' });
    expect(response?.status()).toBe(200);

    // 首屏必须真的渲染出内容（React 挂载成功）。
    const rootHtml = await page.locator('#root').innerHTML();
    expect(rootHtml.length).toBeGreaterThan(0);

    // 入口脚本确实执行过：至少有一个 <script type="module"> 资源被加载。
    const scriptCount = await page.evaluate(() =>
      performance.getEntriesByType('resource').filter((entry) => {
        const name = entry.name;
        return name.includes('/src/') || name.includes('/assets/') || name.endsWith('.js');
      }).length,
    );
    expect(scriptCount).toBeGreaterThan(0);

    expect(pageErrors, `未捕获异常：\n${pageErrors.join('\n')}`).toEqual([]);
  });

  test('关键路由都能挂载（不是空白页）', async ({ page }) => {
    for (const path of ['/login', '/questions', '/practice', '/dashboard']) {
      const response = await page.goto(path, { waitUntil: 'domcontentloaded' });
      expect(response?.status(), `${path} 未返回 200`).toBe(200);
      const html = await page.locator('#root').innerHTML();
      expect(html.length, `${path} 渲染为空`).toBeGreaterThan(0);
      // 路由兜底页面的标题是「找不到」，出现即说明路由没注册。
      await expect(page.locator('body')).not.toContainText('页面不存在');
    }
  });

  test('登录表单是真实交互（邮箱 + 密码 + 提交）', async ({ page }) => {
    const fx = loadFixtures();
    await page.goto('/login', { waitUntil: 'domcontentloaded' });

    await page.locator('input[type="email"]').fill(fx.users.middle.email);
    await page.locator('input[type="password"]').first().fill(fx.password);
    await page.locator('button[type="submit"]').first().click();

    // 登录成功后会写入会话令牌；失败也会给出可见的错误提示（不静默）。
    await expect
      .poll(
        async () =>
          page.evaluate(() => {
            const raw = window.localStorage.getItem('paigs.session.v1');
            if (!raw) return 'no-session';
            try {
              const parsed = JSON.parse(raw) as { accessToken?: string | null };
              return parsed.accessToken ? 'has-token' : 'no-token';
            } catch {
              return 'bad-json';
            }
          }),
        { timeout: 15_000 },
      )
      .toBe('has-token');
  });
});