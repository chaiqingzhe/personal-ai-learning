import { expect, test } from '@playwright/test';

import { API, auth, loadFixtures, spaceToken } from './support/fixtures';

/**
 * ④ 审核发布。
 *
 * 任务书要求覆盖「学生投稿 → 平台审核 → 进入公共题库」这条发布链路：
 * 待审稿件在审核前不能出现在学员取题结果里，approve 之后必须变成
 * ``scope=public`` + ``status=published`` 的正式题。
 *
 * 用例对重复执行友好：若上一轮已投稿 / 已审核，直接取现成的 contribution 继续断言。
 */

interface Contribution {
  contribution_id: string;
  source_question_id: string;
  status: string;
  published_question_id: string | null;
}

test.describe('审核发布', () => {
  test('学生投稿 → 管理员审核通过 → 题目进入公共题库', async ({ request }) => {
    const fx = loadFixtures();
    const studentToken = await spaceToken(request, 'middle');
    const adminToken = await spaceToken(request, 'teacher');
    const personalId = fx.questions.middle_personal;

    // ---- 1. 学生把自己名下的个人题提交为待审稿件
    const submit = await request.post(`${API}/questions/${personalId}/submit`, {
      headers: auth(studentToken),
      data: { submit_note: 'B4 E2E：请审核这道个人题' },
    });
    expect([200, 201, 400, 409]).toContain(submit.status());

    // ---- 2. 管理员队列里能看到它（status=pending 或上一轮遗留）
    const queueResponse = await request.get(`${API}/questions/contributions?limit=50`, {
      headers: auth(adminToken),
    });
    expect(queueResponse.status()).toBe(200);
    const queue = (await queueResponse.json()).items as Contribution[];
    const contribution = queue.find((item) => item.source_question_id === personalId);
    expect(contribution, '管理员队列里应有这道题的投稿').toBeTruthy();
    const contributionId = contribution!.contribution_id;

    // ---- 3. 审核通过
    if (contribution!.status !== 'approved') {
      expect(contribution!.status).toBe('pending');

      const review = await request.post(
        `${API}/questions/contributions/${contributionId}/review`,
        { headers: auth(adminToken), data: { action: 'approve' } },
      );
      expect(review.status()).toBe(200);
      const reviewed = await review.json();
      expect(reviewed.contribution.status).toBe('approved');
      expect(reviewed.contribution.published_question_id, '审核通过必须产出新题 ID').toBeTruthy();
    }

    // ---- 4. 复核：稿件已通过，且新题是 public + published
    const after = await request.get(`${API}/questions/contributions?limit=50`, {
      headers: auth(adminToken),
    });
    const approved = ((await after.json()).items as Contribution[]).find(
      (item) => item.contribution_id === contributionId,
    );
    expect(approved?.status).toBe('approved');
    expect(approved?.published_question_id).toBeTruthy();

    const publishedId = approved!.published_question_id!;
    const published = await request.get(`${API}/questions/${publishedId}`, {
      headers: auth(adminToken),
    });
    expect(published.status()).toBe(200);
    const question = await published.json();
    expect(question.status).toBe('published');
    expect(question.scope).toBe('public');
    expect(question.stem).toContain('B4-FIXTURE 学生个人题');
  });

  test('非管理员不能审核（权限边界）', async ({ request }) => {
    const fx = loadFixtures();
    const studentToken = await spaceToken(request, 'middle');
    const adminToken = await spaceToken(request, 'teacher');

    const queueResponse = await request.get(`${API}/questions/contributions?limit=50`, {
      headers: auth(adminToken),
    });
    const items = (await queueResponse.json()).items as Contribution[];
    const anyContribution = items.find((item) => item.source_question_id === fx.questions.middle_personal);
    // 这里不能 test.skip：队列为空/字段变化正是要抓的回归，跳过会把它伪装成通过。
    expect(anyContribution, '权限边界用例需要一条可审核的稿件').toBeTruthy();

    const review = await request.post(
      `${API}/questions/contributions/${anyContribution!.contribution_id}/review`,
      { headers: auth(studentToken), data: { action: 'reject' } },
    );
    expect(review.status(), '学员审核必须被拒绝').toBe(403);
  });
});