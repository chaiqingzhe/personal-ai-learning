import { useEffect, useRef, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';
import { Link, useSearchParams } from 'react-router-dom';

import type { ApiError } from '../../kernel/api/client';
import { useAuth } from '../../kernel/auth/useAuth';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { EmptyState } from '../../kernel/ui/EmptyState';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { useToast } from '../../kernel/ui/Toast';
import { getChunk, listDocuments, searchChunks } from './api';
import type { SearchResponse } from './api';
import { asApiError, errorMessage } from './errors';
import { previewText, routeLabel, routeTone, shortId } from './format';
import './library.css';

const TOP_K_OPTIONS = [5, 10, 20, 50] as const;

/**
 * ``/library/search``：检索框 + 结果卡片（content 摘要 / route / source_page / score）。
 *
 * 空态分两种：
 * - 还没检索过 → 提示「先上传并解析」（并给去 /library 的入口）；
 * - 检索过但没有命中 → 提示换关键词或确认解析状态。
 */
export default function LibrarySearchPage(): ReactElement {
  const { currentSpaceId } = useAuth();
  const toast = useToast();

  // 用于把 chunk.source_id 映射成文档名，并在空态区分「没有文档」/「文档没解析」。
  const documents = useAsyncData(() => listDocuments(100, 0), [currentSpaceId]);
  const docNames = new Map(
    (documents.data?.items ?? []).map((item) => [item.id, item.name] as const),
  );
  const documentCount = documents.data?.count ?? documents.data?.items.length ?? 0;
  const parsedCount = (documents.data?.items ?? []).filter(
    (item) => item.status === 'parsed',
  ).length;

  // Z7：从课程/导师「跳到材料位置」→ /library/search?chunk=<id>。
  // 这里只读该片段并原样显示（含页号/bbox/精度），不重排、不截断正文。
  const [params, setParams] = useSearchParams();
  const targetChunkId = params.get('chunk');
  const location = useAsyncData(
    () => (targetChunkId ? getChunk(targetChunkId) : Promise.resolve(null)),
    [targetChunkId, currentSpaceId],
  );

  const [keyword, setKeyword] = useState('');
  const [topK, setTopK] = useState<number>(20);
  const [appliedQuery, setAppliedQuery] = useState('');
  const [results, setResults] = useState<SearchResponse | null>(null);
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [formError, setFormError] = useState<string | null>(null);

  // 切 space 后旧结果属于旧 space，必须丢掉；同时用它拦住迟到的在途响应。
  const spaceRef = useRef(currentSpaceId);
  spaceRef.current = currentSpaceId;
  useEffect(() => {
    setResults(null);
    setAppliedQuery('');
    setError(null);
    setFormError(null);
  }, [currentSpaceId]);

  const runSearch = async (rawQuery: string): Promise<void> => {
    const query = rawQuery.trim();
    if (!query) {
      setFormError('请输入检索关键词。');
      return;
    }
    const spaceAtStart = spaceRef.current;
    setFormError(null);
    setSearching(true);
    setError(null);
    try {
      // POST /ingestion/retrieval/search {query, top_k}
      const data = await searchChunks(query, topK);
      if (spaceRef.current !== spaceAtStart) return;
      setResults(data);
      setAppliedQuery(query);
    } catch (caught) {
      if (spaceRef.current !== spaceAtStart) return;
      const apiError = asApiError(caught);
      setError(apiError);
      toast.error(errorMessage(caught, '检索失败'));
    } finally {
      setSearching(false);
    }
  };

  const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    void runSearch(keyword);
  };

  const chunks = results?.chunks ?? [];
  const routeStatus =
    typeof results?.routes['status'] === 'string' ? results.routes['status'] : null;
  const searched = results !== null;

  return (
    <div className="page">
      <header className="page__header">
        <div>
          <h1 className="page__title">知识库检索</h1>
          <p className="page__subtitle">
            关键词 + 向量 + 元数据混合召回（RRF 融合），结果只来自当前 space 已解析的文档。
          </p>
        </div>
        <Link to="/library" className="btn btn--ghost">
          返回知识库
        </Link>
      </header>

      <form className="card lib-searchbar" onSubmit={handleSubmit}>
        <div className="lib-searchbar__field">
          <input
            className="input"
            type="search"
            placeholder="输入问题或关键词，例如：二次函数 顶点式"
            value={keyword}
            onChange={(event) => {
              setKeyword(event.target.value);
              if (formError) setFormError(null);
            }}
            aria-label="检索关键词"
            aria-invalid={formError !== null}
          />
          {formError ? (
            <p className="field__error" role="alert">
              {formError}
            </p>
          ) : (
            <span className="field__hint">
              提交到 <code>POST /ingestion/retrieval/search</code>
              {appliedQuery ? ` · 上次检索「${appliedQuery}」` : ''}
            </span>
          )}
        </div>
        <select
          className="select lib-searchbar__topk"
          value={topK}
          onChange={(event) => setTopK(Number(event.target.value))}
          aria-label="返回条数 top_k"
        >
          {TOP_K_OPTIONS.map((option) => (
            <option key={option} value={option}>
              返回 {option} 条
            </option>
          ))}
        </select>
        <button type="submit" className="btn btn--primary" disabled={searching}>
          {searching ? '检索中…' : '检索'}
        </button>
      </form>

      {targetChunkId ? (
        <section className="card" aria-label="材料位置">
          <div className="card__header">
            <h2 className="card__title">材料位置</h2>
            <button
              type="button"
              className="btn btn--ghost"
              onClick={() => {
                const next = new URLSearchParams(params);
                next.delete('chunk');
                setParams(next, { replace: true });
              }}
            >
              关闭
            </button>
          </div>
          {location.loading ? <LoadingBlock label="加载材料片段…" /> : null}
          {!location.loading && location.error ? (
            <ErrorState
              error={location.error}
              title="材料片段加载失败"
              onRetry={location.reload}
              hint="片段可能已被重新解析替换；href 指向的是当时的 chunk id，不是可猜的页号。"
            />
          ) : null}
          {!location.loading && location.data ? (
            <>
              <p className="card__subtitle">
                {location.data.document_title ?? '未命名文档'} ·{' '}
                {location.data.source_page !== null ? `第 ${location.data.source_page} 页` : '无页号'} ·{' '}
                定位精度 {location.data.locator_precision ?? '无'}
                {location.data.source_bbox
                  ? ` · bbox ${location.data.source_bbox.map((n) => n.toFixed(3)).join(', ')}`
                  : ''}
              </p>
              <pre className="lib-chunk__content">{location.data.content}</pre>
            </>
          ) : null}
        </section>
      ) : null}

      {documents.loading ? <LoadingBlock label="加载文档清单…" /> : null}

      {!documents.loading && documents.error ? (
        <ErrorState
          error={documents.error}
          title="文档清单加载失败"
          onRetry={documents.reload}
          hint="清单只用于显示来源文档名与空态提示；不影响直接检索。"
        />
      ) : null}

      {searching ? <LoadingBlock label="检索中…" /> : null}

      {!searching && error ? (
        <ErrorState
          error={error}
          title="检索失败"
          onRetry={() => {
            void runSearch(appliedQuery || keyword);
          }}
          hint="确认后端已启动、当前 space 已选择；检索接口需要 space 上下文。"
        />
      ) : null}

      {!searching && !error && !searched ? (
        <EmptyState
          glyph="🔍"
          title="先上传并解析，再来检索"
          description={
            !documents.loading && documentCount === 0
              ? '知识库里还没有文档：先去 /library 粘贴文本或上传 txt / md 文件，上传后会自动解析建索引。'
              : !documents.loading && parsedCount === 0
                ? `已有 ${documentCount} 份文档，但还没有解析完成的：去知识库查看解析进度，完成后再检索。`
                : '输入关键词并回车，结果会按 RRF 融合分排序。'
          }
          action={
            <Link to="/library" className="btn btn--primary btn--sm">
              去知识库上传
            </Link>
          }
        />
      ) : null}

      {!searching && !error && searched && chunks.length === 0 ? (
        <EmptyState
          glyph="🫥"
          title="没有命中"
          description={
            routeStatus === 'empty_query'
              ? '查询词为空，换一个关键词再试。'
              : '换个更具体的关键词；如果文档还在解析中，请等解析完成后再检索。'
          }
          action={
            <Link to="/library" className="btn btn--ghost btn--sm">
              查看文档状态
            </Link>
          }
        />
      ) : null}

      {!searching && !error && searched && chunks.length > 0 ? (
        <section className="lib-results">
          <div className="lib-results__head">
            <span>
              命中 <strong>{chunks.length}</strong> 条 · 关键词「{appliedQuery}」· top_k {topK}
            </span>
            <span className="row">
              {results?.cached ? <span className="badge badge--sky">缓存命中</span> : null}
              {routeStatus ? <span className="badge badge--outline">routes: {routeStatus}</span> : null}
            </span>
          </div>

          <ul className="lib-hitlist">
            {chunks.map((chunk) => {
              const sourceName = docNames.get(chunk.source_id);
              return (
                <li key={chunk.chunk_id}>
                  <article className="card lib-hit">
                    <div className="row row--between lib-hit__head">
                      <div className="row">
                        <span className={`badge badge--${routeTone(chunk.route)}`}>
                          {routeLabel(chunk.route)}
                        </span>
                        <span className="badge badge--outline">
                          {chunk.source_page !== null ? `第 ${chunk.source_page} 页` : '页码未知'}
                        </span>
                        <span className="badge badge--slate" title={chunk.source_id}>
                          {sourceName ?? `文档 ${shortId(chunk.source_id)}`}
                        </span>
                      </div>
                      <span className="lib-hit__score">score {chunk.score.toFixed(4)}</span>
                    </div>

                    <p className="lib-hit__content">{previewText(chunk.content, 320)}</p>

                    <p className="lib-hit__meta mono">
                      chunk {shortId(chunk.chunk_id)} · route {chunk.route} · source{' '}
                      {shortId(chunk.source_id)}
                      {chunk.metadata['channel'] ? ` · channel ${String(chunk.metadata['channel'])}` : ''}
                    </p>
                  </article>
                </li>
              );
            })}
          </ul>
        </section>
      ) : null}
    </div>
  );
}