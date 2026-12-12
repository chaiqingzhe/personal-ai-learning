/**
 * 导师选题列表必须走学生视图。
 *
 * 后端 ``GET /questions/`` 默认 ``view=default``（含 answer / solution_steps）；
 * 导师首页只是在选一道题开会话，不需要答案，而学生浏览器里不该出现标准答案。
 * 这条断言就是那根护栏：谁把 view 参数删了，测试先红。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../kernel/api/client', () => ({
  api: { get: vi.fn(), post: vi.fn() },
}));

import { api } from '../../kernel/api/client';
import { listTutorQuestions } from './api';

const get = vi.mocked(api.get);

beforeEach(() => {
  get.mockReset();
});

describe('listTutorQuestions', () => {
  it('带 view=student 与分页参数', async () => {
    get.mockResolvedValue({ items: [], total: 0 } as never);

    await listTutorQuestions(20);

    expect(get).toHaveBeenCalledWith('/questions/', {
      query: { limit: 20, offset: 0, view: 'student' },
    });
  });
});