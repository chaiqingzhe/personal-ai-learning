import { useEffect, useRef, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';

import { ApiError } from '../../kernel/api/client';
import { useAuth } from '../../kernel/auth/useAuth';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { EmptyState } from '../../kernel/ui/EmptyState';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { useToast } from '../../kernel/ui/Toast';
import { isUuid } from '../../kernel/utils/uuid';
import { createTutorSession, listTutorQuestions } from './api';
import type { CreateSessionOptions } from './api';
import type { Question } from '../../kernel/api/types';
import { parseSessionHandoff } from './deeplink';
import type { ParsedHandoff } from './deeplink';
import { sessionContextFor } from './selection';
import {
  describeTutorError,
  formatClock,
  HINT_LEVELS,
  hintLevelLabel,
  hintLevelTone,
  policyLabel,
  stemPreview,
} from './labels';
import './tutor.css';

const PICKER_LIMIT = 20;
/** 本机记录「最近创建的会话」，用于在 /tutor 展示策略与当前等级（会话列表接口后端暂未提供）。 */
const RECENT_KEY = 'tutor:last-session';

interface RecentSession {
  sessionId: string;
  policy: string;
  currentLevel: string;
  questionId: string | null;
  savedAt: string;
}

function readRecentSession(): RecentSession | null {
  try {
    const raw = window.sessionStorage.getItem(RECENT_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== 'object' || parsed === null) return null;
    const record = parsed as Record<string, unknown>;
    const sessionId = record['sessionId'];
    const policy = record['policy'];
    const currentLevel = record['currentLevel'];
    const savedAt = record['savedAt'];
    if (typeof sessionId !== 'string' || !isUuid(sessionId)) return null;
    if (typeof policy !== 'string' || typeof currentLevel !== 'string') return null;
    return {
      sessionId,
      policy,
      currentLevel,
      questionId: typeof record['questionId'] === 'string' ? record['questionId'] : null,
      savedAt: typeof savedAt === 'string' ? savedAt : '',
    };
  } catch {
    return null;
  }
}

function writeRecentSession(recent: RecentSession): void {
  try {
    window.sessionStorage.setItem(RECENT_KEY, JSON.stringify(recent));
  } catch {
    // 隐私模式 / 禁用存储：只是少一个「继续上次会话」的入口，不影响主流程。
  }
}

export default function TutorHomePage(): ReactElement {
  const { currentSpaceId } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const toast = useToast();

  const [recent] = useState<RecentSession | null>(() => readRecentSession());
  const [creating, setCreating] = useState<string | null>(null);
  const [createError, setCreateError] = useState<ApiError | null>(null);
  const [draft, setDraft] = useState('');
  const [manualId, setManualId] = useState('');
  const [manualError, setManualError] = useState<string | null>(null);

  const list = useAsyncData(() => listTutorQuestions(PICKER_LIMIT), [currentSpaceId]);
  const questions = list.data?.items ?? [];

  const openSession = (sessionId: string, initialMessage?: string): void => {
    navigate(`/tutor/${sessionId}`, initialMessage ? { state: { initialMessage } } : undefined);
  };

  const startSession = async (
    question: Question | null,
    initialMessage?: string,
    options: CreateSessionOptions = {},
  ): Promise<void> => {
    const key = question?.question_id ?? 'free';
    if (creating !== null) return;
    setCreating(key);
    setCreateError(null);
    try {
      const session = await createTutorSession(
        question?.question_id ?? null,
        question ? sessionContextFor(question) : options,
      );
      // 交接后用户可能已经返回/刷新：别把已卸载的页面再导到一个新会话。
      if (!alive.current) return;
      writeRecentSession({
        sessionId: session.session_id,
        policy: session.policy,
        currentLevel: session.current_hint_level,
        questionId: session.question_id,
        savedAt: new Date().toISOString(),
      });
      toast.success(`会话已创建（${hintLevelLabel(session.current_hint_level)} 起步）`);
      openSession(session.session_id, initialMessage);
    } catch (error) {
      if (handoffRef.current) {
        // 交接包留着，错误卡的「重试」可以直接重来，不丢上下文。
        setHandoffFailed(true);
      }
      if (error instanceof ApiError) {
        setCreateError(error);
        toast.error(error.displayMessage);
      } else {
        toast.error('创建导师会话失败');
      }
    } finally {
      setCreating(null);
    }
  };

  // 课程页「从这里开始」跳过来时，state 里带一份交接包：直接开会话。
  // 只消费一次——解析后立刻清掉 state，刷新或前进/后退都不会重复建会话。
  const handoffUsed = useRef(false);
  const handoffRef = useRef<ParsedHandoff | null>(null);
  const [handoffFailed, setHandoffFailed] = useState(false);
  useEffect(() => {
    if (handoffUsed.current) return;
    const parsed = parseSessionHandoff(location.state);
    if (!parsed) return;
    handoffUsed.current = true;
    handoffRef.current = parsed;
    navigate('/tutor', { replace: true, state: null });
    void startSession(null, parsed.initialMessage, parsed.options);
  }, [location.state, navigate, startSession]);

  // 组件卸载后不再导航（异步创建可能在此之后才返回）。
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const retryCreate = (): void => {
    setCreateError(null);
    const handoff = handoffRef.current;
    if (handoff) {
      setHandoffFailed(false);
      void startSession(null, handoff.initialMessage, handoff.options);
    }
  };

  const handleFreeAsk = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed || creating !== null) return;
    void startSession(null, trimmed);
  };

  const handleResume = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    const trimmed = manualId.trim();
    if (!trimmed) return;
    if (!isUuid(trimmed)) {
      setManualError('会话 ID 必须是 UUID（8-4-4-4-12）。从其他页面复制完整地址里的那一段。');
      return;
    }
    setManualError(null);
    openSession(trimmed);
  };

  const createFailure = describeTutorError(createError);

  return (
    <div className="page">
      <header className="page__header">
        <div>
          <h1 className="page__title">AI 导师</h1>
          <p className="page__subtitle">
            选一道题，或直接自由提问。导师从 L0（只观察）起步，按确定性规则逐级给提示，
            等级、策略与解析可见性都由后端 space 配置决定。
          </p>
        </div>
        {recent ? (
          <Link to={`/tutor/${recent.sessionId}`} className="btn btn--ghost btn--sm">
            回到上次会话
          </Link>
        ) : null}
      </header>

      {createError ? (
        <ErrorState
          error={createError}
          title={createFailure.title}
          hint={createFailure.hint}
          onRetry={createFailure.retryable ? retryCreate : undefined}
        />
      ) : null}

      {handoffFailed && handoffRef.current ? (
        <p className="muted">
          这次是从课程节点进来的：重试仍会挂到同一个节点，不会退回到第一步。
        </p>
      ) : null}

      <div className="tutor-home">
        <section className="card card--flush">
          <div className="card__header tutor-home__section-head">
            <h2 className="card__title">从题库选一道题</h2>
            <span className="muted">GET /questions/?limit={PICKER_LIMIT}</span>
          </div>

          {list.loading ? <LoadingBlock label="加载题目…" /> : null}

          {!list.loading && list.error ? (
            <div className="tutor-home__state">
              <ErrorState
                error={list.error}
                title="题目列表加载失败"
                onRetry={list.reload}
                hint="该接口需要 space 上下文；确认已选择学习空间、后端已启动。"
              />
            </div>
          ) : null}

          {!list.loading && !list.error && questions.length === 0 ? (
            <EmptyState
              glyph="📚"
              title="题库里还没有可用的题"
              description="可以先用后端导入接口灌一批题，或直接使用右侧「自由提问」（不绑题目也能开导师会话）。"
            />
          ) : null}

          {questions.length > 0 ? (
            <ul className="tutor-picker">
              {questions.map((question) => (
                <li key={question.question_id} className="tutor-picker__row">
                  <div className="tutor-picker__main">
                    <div className="row">
                      <span className="badge badge--violet">{question.question_type}</span>
                      <span className="badge badge--outline">v{question.version}</span>
                      <span className="badge badge--outline">
                        知识点 {question.knowledge_point_ids.length}
                      </span>
                    </div>
                    <span className="tutor-picker__stem">{stemPreview(question.stem)}</span>
                  </div>
                  <button
                    type="button"
                    className="btn btn--primary btn--sm"
                    disabled={creating !== null}
                    onClick={() => void startSession(question)}
                  >
                    {creating === question.question_id ? '创建中…' : '开始会话'}
                  </button>
                </li>
              ))}
            </ul>
          ) : null}
        </section>

        <aside className="tutor-home__aside">
          <section className="card">
            <h2 className="card__title">自由提问</h2>
            <p className="card__subtitle">
              不绑定题目：先创建会话，再把这句话带进对话输入框（不会自动发送）。
            </p>
            <form className="stack" onSubmit={handleFreeAsk}>
              <div className="field">
                <label htmlFor="tutor-free-ask">你想问什么</label>
                <textarea
                  id="tutor-free-ask"
                  className="textarea tutor-free-ask"
                  placeholder="例如：为什么这道题不能直接用洛必达法则？"
                  value={draft}
                  maxLength={8000}
                  disabled={creating !== null}
                  onChange={(event) => setDraft(event.target.value)}
                />
                <span className="field__hint">
                  {draft.trim().length} / 8000 字符 · 会话创建后进入对话页
                </span>
              </div>
              <button
                type="submit"
                className="btn btn--primary btn--block"
                disabled={!draft.trim() || creating !== null}
              >
                {creating === 'free' ? '创建中…' : '开始自由提问'}
              </button>
            </form>
          </section>

          <section className="card">
            <h2 className="card__title">策略与当前等级</h2>
            <p className="card__subtitle">
              策略与等级由后端会话接口返回；本机只记住最近一次创建的会话。
            </p>
            <dl className="tutor-facts">
              <div>
                <dt>策略</dt>
                <dd>{recent ? policyLabel(recent.policy) : '创建会话后显示（由 space 配置决定）'}</dd>
              </div>
              <div>
                <dt>当前等级</dt>
                <dd>
                  {recent ? (
                    <span className={`badge badge--${hintLevelTone(recent.currentLevel)}`}>
                      {hintLevelLabel(recent.currentLevel)}
                    </span>
                  ) : (
                    <span className="badge badge--slate">L0 起步（固定）</span>
                  )}
                </dd>
              </div>
              <div>
                <dt>最近创建</dt>
                <dd>{recent?.savedAt ? formatClock(recent.savedAt) : '—'}</dd>
              </div>
            </dl>
            {recent ? (
              <Link to={`/tutor/${recent.sessionId}`} className="btn btn--ghost btn--block">
                继续这个会话
              </Link>
            ) : (
              <p className="tutor-note">创建或打开会话后，这里会显示它的策略与当前等级。</p>
            )}
          </section>

          <section className="card">
            <h2 className="card__title">L0–L4 阶梯</h2>
            <ol className="tutor-levels-intro">
              {HINT_LEVELS.map((level) => (
                <li key={level.value}>
                  <span className={`badge badge--${hintLevelTone(level.value)} badge--sm`}>
                    {level.value}
                  </span>
                  <span>{level.hint}</span>
                </li>
              ))}
            </ol>
            <p className="tutor-note">
              L0 是强制起点；升级需满足「连续 2 次无进展」，L1→L2 还要求 policy=adaptive_L0L3 且
              max_hint_level≥2，L2→L3 与 L4 需要你显式同意/请求。实际可达等级以会话页显示为准。
            </p>
          </section>

          <section className="card">
            <details className="tutor-resume">
              <summary>已有会话？用 ID 继续</summary>
              <form className="stack tutor-resume__form" onSubmit={handleResume}>
                <input
                  className="input"
                  placeholder="session_id（UUID）"
                  value={manualId}
                  onChange={(event) => {
                    setManualId(event.target.value);
                    if (manualError) setManualError(null);
                  }}
                  aria-label="session id"
                  aria-invalid={manualError !== null}
                />
                <button
                  type="submit"
                  className="btn btn--ghost btn--block"
                  disabled={!manualId.trim()}
                >
                  打开会话
                </button>
              </form>
              {manualError ? (
                <p className="field__error" role="alert">
                  {manualError}
                </p>
              ) : null}
            </details>
          </section>
        </aside>
      </div>
    </div>
  );
}