import { expect, test } from '@playwright/test';

import { API, auth, loadFixtures, signIn, spaceToken } from './support/fixtures';

/**
 * ③ 两学段隔离。
 *
 * 初中空间与大学空间是**两个独立题库**：既不能互相读到题，也不能靠猜 URL 越界。
 * 夹具给每个空间各放了一道特征题，用题干前缀做断言，避免依赖数量巧合。
 */
const MIDDLE_MARK = 'B4-FIXTURE 初中';
const COLLEGE_MARK = 'B4-FIXTURE 大学';

async function stems(
  request: import('@playwright/test').APIRequestContext,
  role: 'teacher' | 'middle' | 'college',
): Promise<string[]> {
  const token = await spaceToken(request, role);
  const response = await request.get(`${API}/questions/?limit=50`, { headers: auth(token) });
  expect(response.status()).toBe(200);
  const items = (await response.json()).items as Array<{ stem: string }>;
  return items.map((item) => item.stem);
}

test.describe('两学段隔离', () => {
  test('初中空间看不到大学题，反之亦然', async ({ request }) => {
    const middleStems = await stems(request, 'middle');
    const collegeStems = await stems(request, 'college');

    expect(middleStems.some((stem) => stem.includes(MIDDLE_MARK))).toBe(true);
    expect(middleStems.some((stem) => stem.includes(COLLEGE_MARK))).toBe(false);

    expect(collegeStems.some((stem) => stem.includes(COLLEGE_MARK))).toBe(true);
    expect(collegeStems.some((stem) => stem.includes(MIDDLE_MARK))).toBe(false);
  });

  test('拿初中令牌按 ID 直取大学题会被拒绝', async ({ request }) => {
    const fx = loadFixtures();
    const token = await spaceToken(request, 'middle');

    const response = await request.get(`${API}/questions/${fx.questions.college_published}`, {
      headers: auth(token),
    });
    expect(response.status()).toBe(403);
    const body = await response.json();
    expect(body.error.code).toBe('question_out_of_scope');
  });

  test('浏览器里直接输大学题 URL 也不会渲染题干', async ({ page }) => {
    const fx = loadFixtures();
    await signIn(page, 'middle');

    await page.goto(`/questions/${fx.questions.college_published}`, { waitUntil: 'networkidle' });
    const text = (await page.locator('body').innerText()).replace(/\s+/g, ' ');
    expect(text).not.toContain('下列哪个矩阵可逆');
  });
});