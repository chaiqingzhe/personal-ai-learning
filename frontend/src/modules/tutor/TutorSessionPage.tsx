import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';
import { Link, useLocation, useParams } from 'react-router-dom';

import { ApiError } from '../../kernel/api/client';
import { useAuth } from '../../kernel/auth/useAuth';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { EmptyState } from '../../kernel/ui/EmptyState';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { useToast } from '../../kernel/ui/Toast';
import { createUuid, isUuid } from '../../kernel/utils/uuid';
import {
  acceptTutorHint,
  declineTutorHint,
  getTutorProgress,
  getTutorSession,
  listTutorTurns,
  pauseTutorSession,
  sendTutorTurn,
  submitTutorRubric,
  viewTutorSolution,
} from './api';
import type {
  TutorProgress,
  TutorProgressVerdict,
  TutorRubric,
  TutorSession,
  TutorSolution,
  TutorTurn,
} from './api';
import { prependRestored, turnToEntry } from './restore';
import {
  describeTutorError,
  evidenceLabel,
  formatClock,
  HINT_LEVELS,
  hintLevelHint,
  hintLevelIndex,
  hintLevelLabel,
  hintLevelTone,
  policyLabel,
  PROGRESS_REASONS,
  progressReasonLabel,
  readDetail,
  replySourceMeta,
  sessionStatusLabel,
  solutionBlockReasonLabel,
  solutionViewLabel,
} from './labels';
import './tutor.css';

const MESSAGE_MAX_LENGTH = 8000;
const RUBRIC_MAX_LENGTH = 4000;

// ------------------------------------------------------------------- 类型

interface TurnMeta {
  hintLevel: string;
  previousHintLevel: string;
  replySource: string;
  degraded: boolean;
  evidenceType: string;
  e3Required: boolean;
  forceE3: boolean;
  progress: TutorProgressVerdict;
  upgradeOffered: boolean;
  offeredLevel: string | null;
}

interface ChatEntry {
  id: string;
  role: 'learner' | 'tutor';
  text: string;
  at: string;
  meta?: TurnMeta;
  state?: 'pending' | 'sent' | 'failed';
  /** 例如「接受提示 · L2」，仅用于系统驱动的导师消息。 */
  label?: string;
  /** 从后端读回来的历史回合（刷新恢复）；这类消息没有当次的进度判定。 */
  restored?: boolean;
}

interface Offer {
  /** 后端在 offer 回合给的 ``offered_level``；从会话态恢复时为 null（未持久化）。 */
  level: string | null;
}

function turnMetaOf(turn: TutorTurn): TurnMeta {
  return {
    hintLevel: turn.hint_level,
    previousHintLevel: turn.previous_hint_level,
    replySource: turn.reply_source,
    degraded: turn.degraded,
    evidenceType: turn.evidence_type,
    e3Required: turn.e3_required,
    forceE3: turn.force_e3,
    progress: turn.progress,
    upgradeOffered: turn.upgrade_offered,
    offeredLevel: turn.offered_level,
  };
}

function tutorEntry(turn: TutorTurn, label?: string): ChatEntry {
  return {
    id: createUuid(),
    role: 'tutor',
    text: turn.reply.trim() ? turn.reply : '（导师返回了空回复）',
    at: new Date().toISOString(),
    meta: turnMetaOf(turn),
    ...(label ? { label } : {}),
  };
}

/**
 * 已落库回合 → 聊天气泡（B3 验收 4）。
 *
 * 映射本身在 ``restore.ts``（纯函数、有单测）；这里只保留页面级的调用点。
 */
function restoredEntry(turn: Parameters<typeof turnToEntry>[0]): ChatEntry {
  return turnToEntry(turn);
}

// ------------------------------------------------------------------ 页面入口

export default function TutorSessionPage(): ReactElement {
  const { sessionId } = useParams<{ sessionId: string }>();
  const resolvedId = (sessionId ?? '').trim();

  if (!isUuid(resolvedId)) {
    return (
      <div className="page">
        <header className="page__header">
          <div>
            <h1 className="page__title">AI 导师会话</h1>
            <p className="page__subtitle">地址里的会话 ID 不是一个合法 UUID。</p>
          </div>
        </header>
        <ErrorState
          error={
            new ApiError({
              status: 422,
              code: 'invalid_session_id',
              message: '会话 ID 必须是 UUID（8-4-4-4-12）。',
            })
          }
          title="会话地址不合法"
          hint="回到上一页重新选择题目或自由提问来创建会话。"
        />
        <Link to="/tutor" className="btn btn--ghost">
          ← 回到选题
        </Link>
      </div>
    );
  }

  return <SessionRunner key={resolvedId} sessionId={resolvedId} />;
}

// ------------------------------------------------------------------ 会话主体

function SessionRunner({ sessionId }: { sessionId: string }): ReactElement {
  const { currentSpaceId } = useAuth();
  const location = useLocation();
  const toast = useToast();

  const prefill = useMemo((): string => {
    const state = location.state as { initialMessage?: unknown } | null;
    const value = state?.initialMessage;
    return typeof value === 'string' ? value : '';
  }, [location.state]);

  const sessionState = useAsyncData(
    () => getTutorSession(sessionId),
    [sessionId, currentSpaceId],
  );
  const [session, setSession] = useState<TutorSession | null>(null);
  useEffect(() => {
    if (sessionState.data) setSession(sessionState.data);
  }, [sessionState.data]);

  // ---------------------------------------------------------------- 回合状态
  const [messages, setMessages] = useState<ChatEntry[]>([]);
  const [offer, setOffer] = useState<Offer | null>(null);
  const [progressVersion, setProgressVersion] = useState(0);
  // B3 验收 4：刷新/重新登录后把已落库的回合读回来（会话态本身不含对话）。
  const turnsState = useAsyncData(() => listTutorTurns(sessionId), [sessionId, currentSpaceId], {
    enabled: session !== null,
  });
  useEffect(() => {
    const records = turnsState.data?.items;
    if (!records || records.length === 0) return;
    // 历史在前、本地已发出的回合保留在后；按 id 去重（见 restore.ts）。
    setMessages((previous) => prependRestored(previous, records.map(restoredEntry)));
  }, [turnsState.data]);
  const progressState = useAsyncData(
    () => getTutorProgress(sessionId),
    [sessionId, currentSpaceId, progressVersion],
    { enabled: session !== null },
  );

  const [draft, setDraft] = useState(prefill);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const turnStartedAt = useRef(Date.now());
  const [sendError, setSendError] = useState<ApiError | null>(null);
  const [errorType, setErrorType] = useState('');
  const [expectedMinutes, setExpectedMinutes] = useState('');
  const [submitted, setSubmitted] = useState(false);
  const [offerBusy, setOfferBusy] = useState(false);
  const [pauseBusy, setPauseBusy] = useState(false);
  const [l4Busy, setL4Busy] = useState(false);
  const threadRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    // 会话态里 hint_offered 是持久化的「有一次待处理邀请」；等级未持久化，故 level 为 null。
    if (session?.hint_offered) setOffer((previous) => previous ?? { level: null });
  }, [session?.hint_offered]);

  useEffect(() => {
    const node = threadRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [messages]);

  const bumpProgress = useCallback(() => setProgressVersion((current) => current + 1), []);

  const applyTurn = useCallback(
    (turn: TutorTurn, options: { clearDeclined?: boolean } = {}) => {
      setSession((previous) => {
        if (!previous) return previous;
        // 后端 TutorTurnResult 不回传 max_hint_level_used：按 ladder 语义取「已用最高等级」。
        const usedMax =
          hintLevelIndex(turn.hint_level) > hintLevelIndex(previous.max_hint_level_used)
            ? turn.hint_level
            : previous.max_hint_level_used;
        return {
          ...previous,
          current_hint_level: turn.hint_level,
          max_hint_level_used: usedMax,
          paused: turn.paused,
          hint_offered: turn.upgrade_offered,
          // respond() 不会重置 hint_declined（只有 accept 会）；这里按调用场景决定。
          ...(options.clearDeclined ? { hint_declined: false } : {}),
          no_progress_streak: turn.progress.streak,
          force_e3: turn.force_e3,
        };
      });
      setOffer(turn.upgrade_offered ? { level: turn.offered_level } : null);
    },
    [],
  );

  const reportError = useCallback(
    (error: unknown, fallback: string): void => {
      if (error instanceof ApiError) {
        toast.error(error.displayMessage);
        return;
      }
      toast.error(fallback);
    },
    [toast],
  );

  // -------------------------------------------------------------------- 发送
  const handleSend = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    const message = draft.trim();
    if (!message || sendingRef.current) return;
    if (session === null) return;
    if (session.status !== 'active') {
      setSendError(
        new ApiError({
          status: 409,
          code: 'session_closed',
          message: '该会话已结束，不能再发送回合。',
        }),
      );
      return;
    }
    if (message.length > MESSAGE_MAX_LENGTH) {
      setSendError(
        new ApiError({
          status: 422,
          code: 'validation_failed',
          message: `单条消息最多 ${MESSAGE_MAX_LENGTH} 字符。`,
        }),
      );
      return;
    }

    const minutes = Number(expectedMinutes);
    const expectedMs =
      expectedMinutes.trim() !== '' && Number.isFinite(minutes) && minutes > 0
        ? Math.round(minutes * 60_000)
        : null;
    const durationMs = Math.max(0, Date.now() - turnStartedAt.current);
    const learnerId = createUuid();

    sendingRef.current = true;
    setSending(true);
    setSendError(null);
    setMessages((previous) => [
      ...previous,
      {
        id: learnerId,
        role: 'learner',
        text: message,
        at: new Date().toISOString(),
        state: 'pending',
      },
    ]);
    setDraft('');

    try {
      const turn = await sendTutorTurn(sessionId, {
        message,
        duration_ms: durationMs,
        expected_duration_ms: expectedMs,
        // 只有显式勾选才发送 submitted=true；不勾选时**不传**该字段，
        // 让后端沿用「有 error_type / step_records 即视为已提交」的推断。
        ...(submitted ? { submitted: true } : {}),
        error_type: errorType.trim() ? errorType.trim() : null,
      });
      setMessages((previous) => [
        ...previous.map((item) =>
          item.id === learnerId ? { ...item, state: 'sent' as const } : item,
        ),
        tutorEntry(turn),
      ]);
      applyTurn(turn);
      bumpProgress();
      setErrorType('');
      setSubmitted(false);
    } catch (error) {
      setMessages((previous) =>
        previous.map((item) =>
          item.id === learnerId ? { ...item, state: 'failed' as const } : item,
        ),
      );
      setDraft(message);
      if (error instanceof ApiError) {
        setSendError(error);
        if (error.code === 'session_closed') {
          setSession((previous) =>
            previous ? { ...previous, status: 'closed' } : previous,
          );
        }
      }
      reportError(error, '发送失败，请重试');
    } finally {
      sendingRef.current = false;
      setSending(false);
      turnStartedAt.current = Date.now();
    }
  };

  // ------------------------------------------------------------- 接受/拒绝提示
  const handleAcceptHint = async (): Promise<void> => {
    if (!offer || offerBusy) return;
    setOfferBusy(true);
    try {
      const turn = await acceptTutorHint(sessionId, offer.level);
      setMessages((previous) => [
        ...previous,
        tutorEntry(turn, `接受提示 · ${hintLevelLabel(turn.hint_level)}`),
      ]);
      applyTurn(turn, { clearDeclined: true });
      setOffer(null);
      bumpProgress();
      toast.success(`已升级到 ${hintLevelLabel(turn.hint_level)}`);
    } catch (error) {
      if (error instanceof ApiError && error.code === 'hint_level_not_allowed') {
        const copy = describeTutorError(error);
        toast.error(`${copy.title}：${copy.hint}`);
      } else {
        reportError(error, '接受提示失败');
      }
    } finally {
      setOfferBusy(false);
    }
  };

  const handleDeclineHint = async (): Promise<void> => {
    if (offerBusy) return;
    setOfferBusy(true);
    try {
      const next = await declineTutorHint(sessionId);
      setSession(next);
      setOffer(null);
      bumpProgress();
      toast.info('已拒绝本次提示：同一道题不会再自动询问。');
    } catch (error) {
      reportError(error, '拒绝提示失败');
    } finally {
      setOfferBusy(false);
    }
  };

  // ------------------------------------------------------------------ L4 请求
  /**
   * L4（完整答案视图）只能由学习者显式请求，且 space 的 max_hint_level 必须 ≥4；
   * 后端对 L4 单次生效并强制 E3。按钮在未开放/已用时直接禁用，避免无意义的 403。
   */
  const handleRequestL4 = async (): Promise<void> => {
    if (l4Busy) return;
    setL4Busy(true);
    try {
      const turn = await acceptTutorHint(sessionId, 'L4');
      setMessages((previous) => [...previous, tutorEntry(turn, '显式请求 · L4')]);
      applyTurn(turn, { clearDeclined: true });
      setOffer(null);
      bumpProgress();
      toast.info('已进入 L4 完整答案视图：单次有效，本次作答按 E3 计并触发复测。');
    } catch (error) {
      if (error instanceof ApiError) {
        const copy = describeTutorError(error);
        toast.error(`${copy.title}：${copy.hint}`);
      } else {
        toast.error('请求 L4 失败');
      }
    } finally {
      setL4Busy(false);
    }
  };

  // ------------------------------------------------------------ 暂停 / 继续
  const handleTogglePause = async (): Promise<void> => {
    if (session === null || pauseBusy) return;
    setPauseBusy(true);
    try {
      const next = await pauseTutorSession(sessionId, !session.paused);
      setSession(next);
      bumpProgress();
      toast.success(
        next.paused ? '已暂停：自动询问/升级关闭，对话仍会记录。' : '已继续：自动干预重新开启。',
      );
    } catch (error) {
      reportError(error, '切换暂停状态失败');
    } finally {
      setPauseBusy(false);
    }
  };

  // ---------------------------------------------------------------- 解析
  const [solution, setSolution] = useState<TutorSolution | null>(null);
  const [solutionBlock, setSolutionBlock] = useState<{
    message: string;
    reason: string | null;
    solutionView: string | null;
  } | null>(null);
  const [solutionError, setSolutionError] = useState<ApiError | null>(null);
  const [solutionLoading, setSolutionLoading] = useState(false);

  const handleViewSolution = async (): Promise<void> => {
    if (solutionLoading) return;
    setSolutionLoading(true);
    setSolutionError(null);
    try {
      const result = await viewTutorSolution(sessionId);
      setSolution(result);
      setSolutionBlock(null);
      setSession((previous) =>
        previous
          ? { ...previous, viewed_solution_before_answer: true, force_e3: true }
          : previous,
      );
      if (result.retest_triggered) {
        toast.info('已安排一次变式/延迟复测（本次按 E3 计）。');
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === 'solution_not_available') {
        setSolution(null);
        setSolutionError(null);
        setSolutionBlock({
          message: error.message,
          reason: readDetail(error.details, 'reason'),
          solutionView: readDetail(error.details, 'solution_view'),
        });
      } else if (error instanceof ApiError) {
        setSolutionError(error);
      } else {
        reportError(error, '查看解析失败');
      }
    } finally {
      setSolutionLoading(false);
    }
  };

  // ------------------------------------------------------------------ rubric
  const [rubricText, setRubricText] = useState('');
  const [rubricBusy, setRubricBusy] = useState(false);
  const [rubricResult, setRubricResult] = useState<TutorRubric | null>(null);
  const [rubricError, setRubricError] = useState<ApiError | null>(null);

  const handleRubric = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    const text = rubricText.trim();
    if (!text || rubricBusy) return;
    if (text.length > RUBRIC_MAX_LENGTH) {
      setRubricError(
        new ApiError({
          status: 422,
          code: 'validation_failed',
          message: `自述最多 ${RUBRIC_MAX_LENGTH} 字符。`,
        }),
      );
      return;
    }
    setRubricBusy(true);
    setRubricError(null);
    try {
      const result = await submitTutorRubric(sessionId, text);
      setRubricResult(result);
      setSession((previous) =>
        previous
          ? {
              ...previous,
              current_hint_level: result.hint_level,
              no_progress_streak: result.downgraded ? 0 : previous.no_progress_streak,
            }
          : previous,
      );
      if (result.downgraded) {
        toast.success(`自述达标：等级降到 ${hintLevelLabel(result.hint_level)}`);
        bumpProgress();
      } else {
        toast.info('自述已评估：本次未触发降级（等级不变）。');
      }
    } catch (error) {
      if (error instanceof ApiError) setRubricError(error);
      reportError(error, '提交自述失败');
    } finally {
      setRubricBusy(false);
    }
  };

  // ------------------------------------------------------------- 本地判据统计
  const localReasonCounts = useMemo((): ReadonlyMap<string, number> => {
    const counts = new Map<string, number>();
    for (const message of messages) {
      for (const reason of message.meta?.progress.reasons ?? []) {
        counts.set(reason, (counts.get(reason) ?? 0) + 1);
      }
    }
    return counts;
  }, [messages]);

  // ------------------------------------------------------------------- 渲染
  if (sessionState.loading && session === null) {
    return (
      <div className="page">
        <LoadingBlock label="加载导师会话…" />
      </div>
    );
  }

  if (session === null) {
    const copy = describeTutorError(sessionState.error);
    return (
      <div className="page">
        <header className="page__header">
          <div>
            <h1 className="page__title">AI 导师会话</h1>
            <p className="page__subtitle">会话 {sessionId}</p>
          </div>
          <Link to="/tutor" className="btn btn--ghost btn--sm">
            ← 回到选题
          </Link>
        </header>
        <ErrorState
          error={sessionState.error}
          title={copy.title}
          hint={copy.hint}
          onRetry={copy.retryable ? sessionState.reload : undefined}
        />
      </div>
    );
  }

  const closed = session.status !== 'active';

  return (
    <div className="page">
      <header className="page__header">
        <div>
          <Link to="/tutor" className="tutor-back">
            ← 换一道题 / 新建会话
          </Link>
          <h1 className="page__title">AI 导师会话</h1>
          <p className="page__subtitle">
            策略 <strong>{policyLabel(session.policy)}</strong> · 解析{' '}
            {solutionViewLabel(session.solution_view)} · 会话{' '}
            <code>{session.session_id.slice(0, 8)}</code>
            {session.content_kind === 'micro_lesson' ? (
              ' · 微课（节点讲解，没有题目，不消耗提示阶梯）'
            ) : session.question_id ? (
              <>
                {' · '}
                <Link to={`/questions/${session.question_id}`}>查看题目详情</Link>
              </>
            ) : (
              ' · 自由提问（未绑定题目）'
            )}
          </p>
        </div>
        <div className="row">
          <span
            className={`badge badge--${hintLevelTone(session.current_hint_level)}`}
            title={hintLevelHint(session.current_hint_level)}
          >
            {hintLevelLabel(session.current_hint_level)}
          </span>
          {session.content_kind !== 'free' ? (
            <span className="badge badge--outline">
              {session.content_kind === 'micro_lesson' ? '微课' : '题目提示'}
            </span>
          ) : null}
          <span className="badge badge--outline">{sessionStatusLabel(session.status)}</span>
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            disabled={pauseBusy || closed}
            onClick={() => void handleTogglePause()}
          >
            {pauseBusy ? '处理中…' : session.paused ? '继续会话' : '暂停自动干预'}
          </button>
        </div>
      </header>

      {sessionState.error ? (
        <div className="notice notice--warn" role="alert">
          <p>会话信息刷新失败：{sessionState.error.message}</p>
          <p className="muted">下面显示的是上一次成功加载的内容。</p>
        </div>
      ) : null}

      {session.selection_reason || session.material ? (
        <section className="card">
          <div className="card__header">
            <h2 className="card__title">这道题的来历</h2>
            <span className="muted">会话创建时记录，不随后续回合变化</span>
          </div>
          <dl className="tutor-facts">
            {session.selection_reason ? (
              <div>
                <dt>选题原因</dt>
                <dd>{session.selection_reason}</dd>
              </div>
            ) : null}
            {session.material ? (
              <div>
                <dt>材料定位</dt>
                <dd>
                  {session.material.title}
                  {session.material.locator ? (
                    <span className="muted"> · {session.material.locator}</span>
                  ) : (
                    <span className="muted"> · 未标注具体位置</span>
                  )}
                </dd>
              </div>
            ) : null}
          </dl>
        </section>
      ) : null}

      <section className="card tutor-levels">
        <div className="card__header">
          <h2 className="card__title">提示等级</h2>
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            disabled={
              l4Busy ||
              closed ||
              session.max_hint_level < 4 ||
              hintLevelIndex(session.current_hint_level) >= 4
            }
            title={
              session.max_hint_level < 4
                ? '该 space 未开放 L4（max_hint_level < 4）'
                : hintLevelIndex(session.current_hint_level) >= 4
                  ? '本会话已在 L4'
                  : 'L4 是完整答案视图，单次有效并强制 E3'
            }
            onClick={() => void handleRequestL4()}
          >
            {l4Busy ? '请求中…' : '请求 L4 完整答案'}
          </button>
        </div>
        <LevelLadder current={session.current_hint_level} max={session.max_hint_level} />
      </section>

      {session.paused ? (
        <div className="notice notice--warn" role="status">
          <p>会话已暂停：自动询问/升级关闭，但你可以继续对话，回合仍会记录用于进度判定。</p>
        </div>
      ) : null}

      {session.hint_declined ? (
        <div className="notice" role="status">
          <p>你已拒绝本题的提示：同一道题不会再自动询问（仍可主动查看解析或提交自述）。</p>
        </div>
      ) : null}

      {closed ? (
        <div className="notice notice--danger" role="status">
          <p>该会话已结束，不能再发送回合；请新建一个会话继续。</p>
        </div>
      ) : null}

      <div className="tutor-session">
        <div className="tutor-session__main">
          <section className="card card--flush">
            <div className="card__header tutor-thread__head">
              <h2 className="card__title">对话</h2>
              <span className="muted">
                消息仅保存在本页内存 · 刷新后从后端恢复已保存的回合
              </span>
            </div>
            <div className="tutor-thread" ref={threadRef}>
              <MessageList messages={messages} />
            </div>
          </section>

          {offer ? (
            <section className="tutor-offer" aria-label="提示升级邀请">
              <div className="tutor-offer__text">
                <p className="tutor-offer__title">
                  导师建议升到 {offer.level ? hintLevelLabel(offer.level) : '下一级'}
                </p>
                <p className="muted">
                  连续无进展触发了邀请。接受后会立即给提示；拒绝后同一题不再自动询问。
                </p>
              </div>
              <div className="row">
                <button
                  type="button"
                  className="btn btn--primary btn--sm"
                  disabled={offerBusy}
                  onClick={() => void handleAcceptHint()}
                >
                  {offerBusy ? '处理中…' : '接受提示'}
                </button>
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  disabled={offerBusy}
                  onClick={() => void handleDeclineHint()}
                >
                  暂不需要
                </button>
              </div>
            </section>
          ) : null}

          {sendError ? (
            <div className="notice notice--danger" role="alert">
              <p>
                {describeTutorError(sendError).title}：{sendError.message}
              </p>
              <p className="muted">{describeTutorError(sendError).hint}</p>
            </div>
          ) : null}

          <form className="card tutor-composer" onSubmit={(event) => void handleSend(event)}>
            <div className="field">
              <label htmlFor="tutor-message">这一轮的想法 / 提问</label>
              <textarea
                id="tutor-message"
                className="textarea tutor-composer__input"
                placeholder={
                  closed
                    ? '会话已结束，无法继续发送'
                    : '写下你的思路、卡住的步骤，或直接问「我下一步该想什么」'
                }
                value={draft}
                maxLength={MESSAGE_MAX_LENGTH}
                disabled={sending || closed}
                onChange={(event) => setDraft(event.target.value)}
                onKeyDown={(event) => {
                  if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
                    event.preventDefault();
                    event.currentTarget.form?.requestSubmit();
                  }
                }}
              />
              <span className="field__hint">
                {draft.trim().length} / {MESSAGE_MAX_LENGTH} 字符 · Ctrl/⌘ + Enter 发送
              </span>
            </div>

            <details className="tutor-clues">
              <summary>本轮线索（可选，影响无进展判定）</summary>
              <div className="tutor-clues__grid">
                <div className="field">
                  <label htmlFor="tutor-error-type">错误类型</label>
                  <input
                    id="tutor-error-type"
                    className="input"
                    placeholder="例如 计算失误 / 概念混淆"
                    value={errorType}
                    maxLength={32}
                    disabled={sending || closed}
                    onChange={(event) => setErrorType(event.target.value)}
                  />
                  <span className="field__hint">与上一轮相同且连续出现 → 命中 same_error_twice</span>
                </div>
                <div className="field">
                  <label htmlFor="tutor-expected">预估用时（分钟）</label>
                  <input
                    id="tutor-expected"
                    className="input"
                    type="number"
                    min={1}
                    max={600}
                    placeholder="例如 5"
                    value={expectedMinutes}
                    disabled={sending || closed}
                    onChange={(event) => setExpectedMinutes(event.target.value)}
                  />
                  <span className="field__hint">本轮未提交且超过 2 倍预估 → 命中 over_time</span>
                </div>
              </div>
              <label className="checkbox">
                <input
                  type="checkbox"
                  checked={submitted}
                  disabled={sending || closed}
                  onChange={(event) => setSubmitted(event.target.checked)}
                />
                本轮已提交答卷（勾选后显式传 submitted=true）
              </label>
              <p className="tutor-note">
                不勾选也能发送：后端按「带 error_type / step_records 即视为已提交」推断，本模块不传
                step_records，因此只填错误类型时会被视为已提交。
              </p>
            </details>

            <button
              type="submit"
              className="btn btn--primary btn--block"
              disabled={!draft.trim() || sending || closed}
            >
              {sending ? '导师思考中…' : closed ? '会话已结束' : '发送'}
            </button>
          </form>
        </div>

        <aside className="tutor-session__aside">
          <ProgressPanel
            progress={progressState.data}
            loading={progressState.loading}
            error={progressState.error}
            onRetry={progressState.reload}
            localCounts={localReasonCounts}
            session={session}
          />

          <section className="card">
            <div className="card__header">
              <h2 className="card__title">解析</h2>
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                disabled={solutionLoading || closed}
                onClick={() => void handleViewSolution()}
              >
                {solutionLoading ? '检查中…' : '查看解析'}
              </button>
            </div>
            <p className="card__subtitle">当前策略：{solutionViewLabel(session.solution_view)}</p>

            {solutionError ? (
              <ErrorState
                error={solutionError}
                title={describeTutorError(solutionError).title}
                hint={describeTutorError(solutionError).hint}
              />
            ) : null}

            {solutionBlock ? (
              <div className="notice notice--warn" role="status">
                <p>{solutionBlock.message}</p>
                <p className="muted">{solutionBlockReasonLabel(solutionBlock.reason)}</p>
                {solutionBlock.solutionView ? (
                  <p className="muted">
                    接口返回策略：{solutionViewLabel(solutionBlock.solutionView)}
                  </p>
                ) : null}
              </div>
            ) : null}

            {solution ? (
              <div className="stack">
                <pre className="tutor-solution">{solution.solution ?? ''}</pre>
                <div className="row">
                  <span className="badge badge--amber badge--sm">
                    本次按 {solution.evidence_type} 计（{evidenceLabel(solution.evidence_type)}）
                  </span>
                  {solution.retest_triggered ? (
                    <span className="badge badge--violet badge--sm">
                      已安排复测{solution.retest_reason ? `（${solution.retest_reason}）` : ''}
                    </span>
                  ) : null}
                </div>
              </div>
            ) : null}

            <p className="tutor-note">
              查看解析会把本次作答记为 E3 并触发一次变式/延迟复测（planning 模块可用时）。
            </p>
          </section>

          <section className="card">
            <h2 className="card__title">自述理解（rubric）</h2>
            <p className="card__subtitle">
              用两三句话讲清「根因 + 修正路径」。双条件（根因匹配 + 路径连贯）都满足才降回 L0；
              未满足不会降级。
            </p>
            <form className="stack" onSubmit={(event) => void handleRubric(event)}>
              <div className="field">
                <label htmlFor="tutor-rubric">我的理解</label>
                <textarea
                  id="tutor-rubric"
                  className="textarea tutor-rubric__input"
                  placeholder="错误根因是……；正确的路径应该是……"
                  value={rubricText}
                  maxLength={RUBRIC_MAX_LENGTH}
                  disabled={rubricBusy || closed}
                  onChange={(event) => setRubricText(event.target.value)}
                />
                <span className="field__hint">
                  {rubricText.trim().length} / {RUBRIC_MAX_LENGTH} 字符（会调用一次 LLM 评估）
                </span>
              </div>
              <button
                type="submit"
                className="btn btn--ghost btn--block"
                disabled={!rubricText.trim() || rubricBusy || closed}
              >
                {rubricBusy ? '评估中…' : '提交自述'}
              </button>
            </form>

            {rubricError ? (
              <ErrorState
                error={rubricError}
                title={describeTutorError(rubricError).title}
                hint={describeTutorError(rubricError).hint}
              />
            ) : null}

            {rubricResult ? (
              <dl className="tutor-facts tutor-facts--rubric">
                <div>
                  <dt>根因匹配</dt>
                  <dd>{rubricResult.root_cause_match ? '是' : '否'}</dd>
                </div>
                <div>
                  <dt>路径连贯</dt>
                  <dd>{rubricResult.path_coherent ? '是' : '否'}</dd>
                </div>
                <div>
                  <dt>置信度</dt>
                  <dd>{Math.round(rubricResult.confidence * 100)}%</dd>
                </div>
                <div>
                  <dt>判定</dt>
                  <dd>
                    <span
                      className={`badge badge--sm ${
                        rubricResult.satisfied ? 'badge--emerald' : 'badge--outline'
                      }`}
                    >
                      {rubricResult.satisfied ? '达标' : '未达标'}
                    </span>
                    {rubricResult.degraded ? (
                      <span className="badge badge--amber badge--sm">降级评估</span>
                    ) : null}
                  </dd>
                </div>
                <div>
                  <dt>等级变化</dt>
                  <dd>
                    {hintLevelLabel(rubricResult.previous_hint_level)} →{' '}
                    {hintLevelLabel(rubricResult.hint_level)}
                    {rubricResult.downgraded ? '（降级）' : '（不变）'}
                  </dd>
                </div>
              </dl>
            ) : null}
          </section>
        </aside>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ 子组件

function LevelLadder({ current, max }: { current: string; max: number }): ReactElement {
  return (
    <ol className="tutor-ladder" aria-label="提示等级阶梯">
      {HINT_LEVELS.map((level) => {
        const index = hintLevelIndex(level.value);
        const open = index <= max;
        const active = level.value === current;
        return (
          <li
            key={level.value}
            className={`tutor-ladder__step${active ? ' tutor-ladder__step--active' : ''}${
              open ? '' : ' tutor-ladder__step--locked'
            }`}
            title={level.hint}
            aria-current={active ? 'step' : undefined}
          >
            <span className="tutor-ladder__code">{level.value}</span>
            <span className="tutor-ladder__label">{level.label}</span>
            {!open ? <span className="tutor-ladder__lock">未开放</span> : null}
          </li>
        );
      })}
      <li className="tutor-ladder__meta">
        space 最高开放 L{max} · 实际到达 {current}
      </li>
    </ol>
  );
}

function MessageList({ messages }: { messages: readonly ChatEntry[] }): ReactElement {
  if (messages.length === 0) {
    return (
      <EmptyState
        compact
        glyph="💬"
        title="还没有对话"
        description="在下面写下你的思路或问题。L0 只观察、不直接给答案；连续无进展时导师会询问是否要提示。"
      />
    );
  }

  return (
    <ol className="tutor-thread__list">
      {messages.map((item) => (
        <li
          key={item.id}
          className={`tutor-msg tutor-msg--${item.role}${
            item.state === 'failed' ? ' tutor-msg--failed' : ''
          }`}
        >
          <div className="tutor-msg__head">
            <span className="tutor-msg__who">{item.role === 'learner' ? '我' : '导师'}</span>
            {item.label ? (
              <span className="badge badge--outline badge--sm">{item.label}</span>
            ) : null}
            <span className="tutor-msg__time">{formatClock(item.at)}</span>
            {item.restored ? (
              <span className="badge badge--outline badge--sm" title="从后端读回的历史回合">
                已恢复
              </span>
            ) : null}
            {item.state === 'pending' ? <span className="muted">发送中…</span> : null}
            {item.state === 'failed' ? (
              <span className="badge badge--amber badge--sm">发送失败</span>
            ) : null}
          </div>
          <div className="tutor-msg__body">{item.text}</div>
          {item.meta ? <TurnMetaRow meta={item.meta} /> : null}
        </li>
      ))}
    </ol>
  );
}

function TurnMetaRow({ meta }: { meta: TurnMeta }): ReactElement {
  const source = replySourceMeta(meta.replySource);
  return (
    <div className="tutor-msg__meta">
      <span
        className={`badge badge--${hintLevelTone(meta.hintLevel)} badge--sm`}
        title={hintLevelHint(meta.hintLevel)}
      >
        {hintLevelLabel(meta.hintLevel)}
      </span>
      <span className={`badge badge--${source.tone} badge--sm`} title={source.hint}>
        {source.label}
      </span>
      <span className="badge badge--outline badge--sm">
        E 证据：{meta.evidenceType} · {evidenceLabel(meta.evidenceType)}
      </span>
      {meta.e3Required ? (
        <span className="badge badge--amber badge--sm" title="提示等级 ≥L2 或已看过解析，本次作答按 E3 计">
          下次按 E3 计
        </span>
      ) : null}
      {meta.forceE3 ? (
        <span className="badge badge--amber badge--sm" title="后端 force_e3：本次作答被强制记为 E3">
          强制 E3
        </span>
      ) : null}
      {meta.progress.reasons.map((reason) => (
        <span
          key={reason}
          className="badge badge--amber badge--sm"
          title="本轮命中「无进展」判据"
        >
          {progressReasonLabel(reason)}
        </span>
      ))}
      {meta.upgradeOffered ? (
        <span className="badge badge--violet badge--sm">
          邀请升到 {meta.offeredLevel ? hintLevelLabel(meta.offeredLevel) : '下一级'}
        </span>
      ) : null}
      {meta.degraded ? (
        <span
          className="badge badge--amber badge--sm"
          title="模型不可用/超预算时的固定兜底文案，不伪造答案"
        >
          降级
        </span>
      ) : null}
    </div>
  );
}

interface ProgressPanelProps {
  progress: TutorProgress | null;
  loading: boolean;
  error: ApiError | null;
  onRetry: () => void;
  localCounts: ReadonlyMap<string, number>;
  session: TutorSession;
}

function ProgressPanel({
  progress,
  loading,
  error,
  onRetry,
  localCounts,
  session,
}: ProgressPanelProps): ReactElement {
  return (
    <section className="card">
      <div className="card__header">
        <h2 className="card__title">进度面板</h2>
        <button type="button" className="btn btn--ghost btn--sm" onClick={onRetry} disabled={loading}>
          {loading ? '刷新中…' : '刷新'}
        </button>
      </div>

      {loading && progress === null ? <LoadingBlock label="加载进度…" /> : null}

      {error ? (
        <ErrorState
          error={error}
          title="进度加载失败"
          onRetry={onRetry}
          hint="进度接口只读，失败不影响对话；可重试一次。"
        />
      ) : null}

      {progress ? (
        <div className="stack">
          <div className="tutor-metrics">
            <div className="stat">
              <span className="stat__value">{progress.no_progress_streak}</span>
              <span className="stat__label">连续无进展（streak）</span>
            </div>
            <div className="stat">
              <span className="stat__value">{progress.total_no_progress_events}</span>
              <span className="stat__label">累计判定次数</span>
            </div>
            <div className="stat">
              <span className="stat__value tutor-metrics__level">
                {hintLevelLabel(progress.current_hint_level)}
              </span>
              <span className="stat__label">当前等级</span>
            </div>
          </div>

          <ul className="tutor-criteria">
            {PROGRESS_REASONS.map((reason) => {
              const hits = localCounts.get(reason.value) ?? 0;
              const last = progress.last_reason === reason.value;
              return (
                <li
                  key={reason.value}
                  className={`tutor-criteria__item${last ? ' tutor-criteria__item--last' : ''}`}
                  title={reason.hint}
                >
                  <span className="tutor-criteria__label">{reason.label}</span>
                  <span className="muted">
                    {last ? '最近一次命中' : hits > 0 ? `本页命中 ${hits} 次` : '本页未命中'}
                  </span>
                </li>
              );
            })}
          </ul>

          <dl className="tutor-facts">
            <div>
              <dt>最近判据</dt>
              <dd>{progress.last_reason ? progressReasonLabel(progress.last_reason) : '—'}</dd>
            </div>
            <div>
              <dt>会话状态</dt>
              <dd>
                {sessionStatusLabel(progress.status)}
                {progress.paused ? ' · 已暂停自动干预' : ''}
              </dd>
            </div>
            <div>
              <dt>已用最高等级</dt>
              <dd>{hintLevelLabel(session.max_hint_level_used)}</dd>
            </div>
            <div>
              <dt>解析状态</dt>
              <dd>{session.viewed_solution_before_answer ? '已查看解析（E3）' : '未查看解析'}</dd>
            </div>
          </dl>

          <p className="tutor-note">
            streak 每命中一次 +1，升级/询问/降级后归零；三条判据任意命中即本轮「无进展」，
            连续 2 次触发一次升级询问。判据由后端确定性计算，本页不重算。
          </p>
        </div>
      ) : null}
    </section>
  );
}