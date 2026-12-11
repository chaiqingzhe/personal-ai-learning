import { expect, test } from '@playwright/test';

import { API, auth, loadFixtures, spaceToken } from './support/fixtures';

/**
 * ② 取题防泄题。
 *
 * 发布验收的硬要求：**学员侧拿到的题不能带标准答案**。
 * 这里从两个角度验：
 *   - 接口契约：``view=student`` 下 ``answer`` / ``solution_steps`` 必须为空；
 *   - 页面渲染：题详情页不能把标准答案直接摊在学员面前（已知缺陷先标 xfail）。
 */
test.describe('取题防泄题', () => {
  test('学员视图的取题响应不含答案与解题步骤', async ({ request }) => {
    const token = await spaceToken(request, 'middle');

    const studentView = await request.get(`${API}/questions/?view=student&limit=50`, {
      headers: auth(token),
    });
    expect(studentView.status()).toBe(200);

    const items = (await studentView.json()).items as Array<Record<string, unknown>>;
    expect(items.length).toBeGreaterThan(0);

    for (const item of items) {
      const answer = (item.answer ?? {}) as Record<string, unknown>;
      const steps = (item.solution_steps ?? []) as unknown[];
      expect(Object.keys(answer), `题目 ${String(item.id)} 泄露了答案`).toHaveLength(0);
      expect(steps, `题目 ${String(item.id)} 泄露了解题步骤`).toHaveLength(0);
    }
  });

  test('对照组：教师视图仍能拿到答案（说明擦除只针对学员）', async ({ request }) => {
    const token = await spaceToken(request, 'teacher');

    const teacherView = await request.get(`${API}/questions/?limit=50`, { headers: auth(token) });
    expect(teacherView.status()).toBe(200);

    const items = (await teacherView.json()).items as Array<Record<string, unknown>>;
    const withAnswer = items.filter((item) => {
      const answer = (item.answer ?? {}) as Record<string, unknown>;
      return Object.keys(answer).length > 0;
    });
    expect(withAnswer.length).toBeGreaterThan(0);
  });

  test('题目详情页对学员展示标准答案（已知缺陷，标记为预期失败）', async ({ page }) => {
    test.fail(
      true,
      'B4-D1：/questions/:id 目前对所有角色都渲染答案区，B2 已知问题；修好后删除本标记即为回归保护。',
    );
    const fx = loadFixtures();

    await page.goto('/login');
    await page.evaluate((session) => {
      window.localStorage.setItem('paigs.session.v1', JSON.stringify(session));
    }, { accessToken: await spaceToken(page.request, 'middle'), refreshToken: null, expiresAt: Date.now() + 900_000, dev: null });

    await page.goto(`/questions/${fx.questions.middle_published}`, { waitUntil: 'networkidle' });
    await expect(page.locator('body')).not.toContainText('标准答案');
    await expect(page.locator('body')).not.toContainText('解题步骤');
  });
});