/**
 * 大纲生成是**一次真模型调用**（实测 30–40s）。默认 20s 超时会让前端先 abort，
 * 用户只看到「请求超时，请稍后重试」。这里锁住「生成大纲必须单独要 90s 超时」。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const post = vi.fn().mockResolvedValue({ title: 't', nodes: [] });

vi.mock('../../kernel/api/client', () => ({
  api: { post: (...args: unknown[]) => post(...args) },
}));

import { generateOutline } from './api';

describe('generateOutline', () => {
  beforeEach(() => {
    post.mockClear();
  });

  it('requests a 90s timeout instead of the 20s default', async () => {
    await generateOutline('topic-1');
    expect(post).toHaveBeenCalledTimes(1);
    const [path, body, options] = post.mock.calls[0] as [
      string,
      unknown,
      { timeoutMs?: number },
    ];
    expect(path).toBe('/curriculum/topics/topic-1/generate');
    expect(body).toBeUndefined();
    expect(options.timeoutMs).toBe(90_000);
  });

  it('url-encodes the topic id', async () => {
    await generateOutline('a/b');
    const [path] = post.mock.calls[0] as [string];
    expect(path).toBe('/curriculum/topics/a%2Fb/generate');
  });
});
