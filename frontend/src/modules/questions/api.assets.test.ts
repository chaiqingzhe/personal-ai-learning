/**
 * 题目图片接口的**真实请求路径**回归（mock ``fetch``，不 mock client）。
 *
 * 覆盖验收要求的四态：
 * 1. ``bound``：200 + 下载地址 → 前端原样拿到 url，不应自己拼文件名；
 * 2. ``missing``：200 + ``url=null`` → 只拿占位行，**不产生任何文件请求**；
 * 3. 404：题不存在 / 资产接口不可用 → 归一成 ``ApiError(404)``，不抛裸异常；
 * 4. 网络错误：``fetch`` reject → ``ApiError(status=0, code=network_error)``。
 */
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '../../kernel/api/client';
import { listQuestionAssets } from './api';

const QUESTION_ID = '11111111-1111-4111-8111-111111111111';
const BOUND_ID = '22222222-2222-4222-8222-222222222222';
const MISSING_ID = '33333333-3333-4333-8333-333333333333';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const originalFetch = globalThis.fetch;
let fetchMock: ReturnType<typeof vi.fn>;

beforeAll(() => {
  // ``client.ts`` 用 ``window.setTimeout`` 做超时；vitest 的 node 环境没有 window。
  vi.stubGlobal('window', globalThis);
});

beforeEach(() => {
  fetchMock = vi.fn();
  globalThis.fetch = fetchMock as unknown as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

afterAll(() => {
  vi.unstubAllGlobals();
});

const BOUND_ITEM = {
  id: BOUND_ID,
  asset_kind: 'image',
  role: 'page_image',
  status: 'bound',
  url: `/api/v1/questions/assets/${BOUND_ID}/file`,
  width: 640,
  height: 480,
  page_index: 3,
  sha256: 'ab'.repeat(32),
};

const MISSING_ITEM = {
  id: MISSING_ID,
  asset_kind: 'image',
  role: 'needs_asset',
  status: 'missing',
  url: null,
  width: null,
  height: null,
  page_index: null,
  sha256: null,
};

describe('listQuestionAssets：请求口径', () => {
  it('bound：GET /questions/{id}/assets 一次，并保留后端给的下载地址', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ items: [BOUND_ITEM] }));

    const result = await listQuestionAssets(QUESTION_ID);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`/api/v1/questions/${QUESTION_ID}/assets`);
    expect(init.method).toBe('GET');
    expect(result.items).toHaveLength(1);
    expect(result.items[0]).toMatchObject({
      id: BOUND_ID,
      status: 'bound',
      url: `/api/v1/questions/assets/${BOUND_ID}/file`,
      width: 640,
      height: 480,
      page_index: 3,
    });
    // 除了 assets 接口本身，没有任何文件请求。
    const requestedUrls = fetchMock.mock.calls.map((call) => String(call[0]));
    expect(requestedUrls.some((url) => url.includes('/file'))).toBe(false);
  });

  it('missing：url=null 原样保留，不触发文件请求（fetch 只被调 1 次）', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ items: [MISSING_ITEM] }));

    const result = await listQuestionAssets(QUESTION_ID);

    expect(result.items[0]).toMatchObject({ status: 'missing', role: 'needs_asset', url: null });
    expect(result.items[0]?.url).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0]?.[0])).not.toContain('/file');  });

  it('404：题不存在 → ApiError(404, question_not_found)，不抛裸异常', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse(
        {
          error: {
            code: 'question_not_found',
            message: '题目不存在',
            details: null,
            request_id: 'req-404',
          },
        },
        404,
      ),
    );

    let caught: unknown = null;
    try {
      await listQuestionAssets(QUESTION_ID);
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(ApiError);
    const apiError = caught as ApiError;
    expect(apiError.status).toBe(404);
    expect(apiError.code).toBe('question_not_found');
    expect(apiError.requestId).toBe('req-404');
  });

  it('网络错误：fetch reject → ApiError(status=0, network_error)', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));

    let caught: unknown = null;
    try {
      await listQuestionAssets(QUESTION_ID);
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(ApiError);
    const apiError = caught as ApiError;
    expect(apiError.status).toBe(0);
    expect(apiError.code).toBe('network_error');
    expect(apiError.message).toContain('网络请求失败');
  });
});
