/**
 * 题目配图区的**渲染**回归（SSR 静态渲染；项目没有 jsdom，见 PracticePage.render.test）。
 *
 * 断言对象刻意选可证伪的细节：
 * - ``bound`` 必须真的输出 ``<img>`` 且带 ``loading="lazy"`` 与后端 url；
 * - ``missing`` 必须出「缺图」角标 + 说明，并且 **DOM 里没有 img / 文件地址**；
 * - 无资产 / 加载中 → 整块不渲染（返回空串，不占位）；
 * - 资源接口失败 / 单张图片加载失败 → 降级占位，绝不抛异常。
 */
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { ApiError } from '../../kernel/api/client';
import { AssetThumbnail, QuestionAssetsView } from './QuestionAssets';
import type { QuestionAsset } from './api';

const BOUND: QuestionAsset = {
  id: '22222222-2222-4222-8222-222222222222',
  asset_kind: 'image',
  role: 'page_image',
  status: 'bound',
  url: '/api/v1/questions/assets/22222222-2222-4222-8222-222222222222/file',
  width: 640,
  height: 480,
  page_index: 3,
  sha256: 'ab'.repeat(32),
};

const MISSING: QuestionAsset = {
  id: '33333333-3333-4333-8333-333333333333',
  asset_kind: 'image',
  role: 'needs_asset',
  status: 'missing',
  url: null,
  width: null,
  height: null,
  page_index: null,
  sha256: null,
};

const noop = (): void => undefined;

function render(
  items: readonly QuestionAsset[],
  overrides: { loading?: boolean; error?: ApiError | null } = {},
): string {
  return renderToStaticMarkup(
    <QuestionAssetsView
      items={items}
      loading={overrides.loading ?? false}
      error={overrides.error ?? null}
      onRetry={noop}
    />,
  );
}

describe('QuestionAssetsView：bound', () => {
  it('渲染懒加载 img，src 用后端 url，并带页序说明', () => {
    const html = render([BOUND]);
    expect(html).toContain('<img');
    expect(html).toContain('loading="lazy"');
    expect(html).toContain(BOUND.url as string);
    expect(html).toContain('第 3 页');
    expect(html).toContain('题目第 3 页配图');
    expect(html).not.toContain('缺图');
  });

  it('多图按网格逐张渲染', () => {
    const second: QuestionAsset = {
      ...BOUND,
      id: '44444444-4444-4444-8444-444444444444',
      url: '/api/v1/questions/assets/44444444-4444-4444-8444-444444444444/file',
      page_index: 4,
    };
    const html = render([BOUND, second]);
    expect(html).toContain(BOUND.url as string);
    expect(html).toContain(second.url as string);
    expect(html.split('<img').length - 1).toBe(2);
    expect(html).toContain('2 张');
  });
});

describe('QuestionAssetsView：missing（缺图）', () => {
  it('出「缺图」角标 + 缺图说明，且 DOM 里没有 img / 文件请求地址', () => {
    const html = render([MISSING]);
    expect(html).toContain('缺图');
    expect(html).toContain('该题声明需要配图，但图片资源缺失');
    expect(html).not.toContain('<img');
    expect(html).not.toContain('/file');
    // 整块仍然存在（用户能看到「这里本该有图」的信号），只是不给下载地址。
    expect(html).toContain('q-assets');
  });

  it('bound + missing 混合：一张出图、一张缺图角标', () => {
    const html = render([BOUND, MISSING]);
    expect(html.split('<img').length - 1).toBe(1);
    expect(html).toContain('缺图');
    expect(html).toContain(BOUND.url as string);
  });
});

describe('QuestionAssetsView：无资产 / 加载中', () => {
  it('无资产：整块不渲染（空串，不占位）', () => {
    expect(render([])).toBe('');
  });

  it('加载中且还没有数据：不渲染占位（避免闪空框）', () => {
    expect(render([], { loading: true })).toBe('');
  });
});

describe('QuestionAssetsView：失败降级', () => {
  it('资源接口 404：渲染可重试占位，不抛异常', () => {
    const error = new ApiError({
      status: 404,
      code: 'question_not_found',
      message: '题目不存在',
    });
    const html = render([], { error });
    expect(html).toContain('配图加载失败');
    expect(html).toContain('重试');
    expect(html).not.toContain('<img');
  });

  it('单张图片文件 404（onError 后 broken=true）：出「加载失败」占位而不是裂图', () => {
    const html = renderToStaticMarkup(
      <AssetThumbnail asset={BOUND} broken onBroken={noop} onOpen={noop} />,
    );
    expect(html).toContain('加载失败');
    expect(html).toContain('图片文件无法加载');
    expect(html).not.toContain('<img');
    expect(html).not.toContain(BOUND.url as string);
  });
});
