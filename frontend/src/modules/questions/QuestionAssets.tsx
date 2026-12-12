/**
 * 题目图片资源区（``GET /questions/{question_id}/assets``）。
 *
 * 后端一行 = 该题的一张图：
 * - ``bound``：文件已落盘，``url`` 指向 ``GET /questions/assets/{id}/file``，渲染
 *   ``<img loading="lazy">``，点击可放大（可选增强，不放大也能看）；
 * - ``missing``：该题**声明需要配图但资源缺失**，``url=null``。只画「缺图」角标与
 *   说明，**不拼任何文件地址、不发文件请求**；
 * - 无资产：整块不渲染（不占位、不轮询，详情页每次进入只请求一次）。
 * - 资源列表请求失败 / 单张图片 404：降级成占位，不抛异常白屏。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import type { ReactElement } from 'react';

import type { ApiError } from '../../kernel/api/client';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { listQuestionAssets } from './api';
import type { QuestionAsset } from './api';
import './assets.css';

const MISSING_ROLE = 'needs_asset';

/** 该行是否是「缺图」占位（``missing`` 或后端没给下载地址）。 */
export function isMissingAsset(asset: QuestionAsset): boolean {
  return asset.status === 'missing' || asset.url === null;
}

/** 图片说明：优先用页序，其次用途，最后兜底「配图」。 */
export function assetCaption(asset: QuestionAsset): string {
  if (asset.page_index !== null) return `第 ${asset.page_index} 页`;
  if (asset.role && asset.role !== MISSING_ROLE) return asset.role;
  return '配图';
}

function assetAlt(asset: QuestionAsset): string {
  return `题目${asset.page_index !== null ? `第 ${asset.page_index} 页` : ''}配图`;
}

/** 单张图片/占位：纯展示，``broken`` 由父组件的 ``onError`` 状态传入，便于单测。 */
export function AssetThumbnail({
  asset,
  broken,
  onBroken,
  onOpen,
}: {
  asset: QuestionAsset;
  broken: boolean;
  onBroken: (assetId: string) => void;
  onOpen: (asset: QuestionAsset) => void;
}): ReactElement {
  const missing = isMissingAsset(asset);
  return (
    <figure className="q-asset">
      {missing || broken ? (
        <div className="q-asset__placeholder" role="note">
          <span className={`badge badge--sm ${missing ? 'badge--amber' : 'badge--outline'}`}>
            {missing ? '缺图' : '加载失败'}
          </span>
          <span className="q-asset__placeholder-text">
            {missing
              ? '该题声明需要配图，但图片资源缺失（不会重复请求文件）。'
              : '图片文件无法加载（可能已丢失），不影响查看题目文字。'}
          </span>
        </div>
      ) : (
        <button
          type="button"
          className="q-asset__zoom"
          title="点击放大"
          aria-label={`放大${assetAlt(asset)}`}
          onClick={() => onOpen(asset)}
        >
          <img
            className="q-asset__img"
            src={asset.url ?? ''}
            alt={assetAlt(asset)}
            loading="lazy"
            decoding="async"
            width={asset.width ?? undefined}
            height={asset.height ?? undefined}
            onError={() => onBroken(asset.id)}
          />
        </button>
      )}
      <figcaption className="q-asset__caption">
        <span>{assetCaption(asset)}</span>
        {!missing ? <span>{asset.asset_kind}</span> : null}
      </figcaption>
    </figure>
  );
}

export interface QuestionAssetsViewProps {
  items: readonly QuestionAsset[];
  loading: boolean;
  error: ApiError | null;
  onRetry: () => void;
}

/**
 * 纯展示层（数据由容器注入），``renderToStaticMarkup`` 即可断言各状态：
 * 加载中/无资产返回 ``null``；请求失败给可重试占位；bound 出图、missing 出「缺图」。
 */
export function QuestionAssetsView({
  items,
  loading,
  error,
  onRetry,
}: QuestionAssetsViewProps): ReactElement | null {
  const [brokenIds, setBrokenIds] = useState<ReadonlySet<string>>(() => new Set());
  const [zoomed, setZoomed] = useState<QuestionAsset | null>(null);

  const markBroken = useCallback((assetId: string) => {
    setBrokenIds((previous) => {
      const next = new Set(previous);
      next.add(assetId);
      return next;
    });
  }, []);

  const closeZoom = useCallback(() => setZoomed(null), []);

  // 大图打开时按 Esc 关闭（键盘可达性；SSR/静态渲染下不会执行）。
  useEffect(() => {
    if (zoomed === null) return undefined;
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape') closeZoom();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [zoomed, closeZoom]);

  const hasItems = items.length > 0;
  const imageCount = useMemo(
    () => items.filter((asset) => !isMissingAsset(asset)).length,
    [items],
  );

  // 加载中：不渲染占位（避免详情页闪一下空框）；无资产：整块不存在。
  if (loading && !hasItems) return null;

  if (error && !hasItems) {
    return (
      <section className="q-assets q-assets--error" aria-label="题目配图">
        <div className="row row--between">
          <span className="muted">配图加载失败，本题文字内容不受影响。</span>
          <button type="button" className="btn btn--ghost btn--sm" onClick={onRetry}>
            重试
          </button>
        </div>
      </section>
    );
  }

  if (!hasItems) return null;

  return (
    <section className="q-assets" aria-label="题目配图">
      <div className="q-assets__head">
        <span className="muted">
          题目配图{imageCount > 0 ? `（${imageCount} 张）` : ''}
        </span>
        {imageCount === 0 ? <span className="badge badge--sm badge--amber">缺图</span> : null}
      </div>
      <div className="q-assets__grid">
        {items.map((asset) => (
          <AssetThumbnail
            key={asset.id}
            asset={asset}
            broken={brokenIds.has(asset.id)}
            onBroken={markBroken}
            onOpen={setZoomed}
          />
        ))}
      </div>
      {zoomed !== null && zoomed.url ? (
        <div
          className="q-assets__lightbox"
          role="dialog"
          aria-modal="true"
          aria-label="放大的题目配图"
          onClick={closeZoom}
        >
          <img src={zoomed.url} alt={assetAlt(zoomed)} />
          <button
            type="button"
            className="q-assets__lightbox-close"
            aria-label="关闭大图"
            onClick={closeZoom}
          >
            ×
          </button>
        </div>
      ) : null}
    </section>
  );
}

/**
 * 容器：题目详情页挂载时请求一次，不轮询。失败只影响这一块。
 */
export default function QuestionAssets({
  questionId,
}: {
  questionId: string;
}): ReactElement | null {
  const state = useAsyncData(
    () => listQuestionAssets(questionId),
    [questionId],
    { enabled: Boolean(questionId) },
  );
  const items = state.data?.items ?? [];
  return (
    <QuestionAssetsView
      items={items}
      loading={state.loading}
      error={state.error}
      onRetry={state.reload}
    />
  );
}
