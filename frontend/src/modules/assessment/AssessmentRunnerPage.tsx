import { useEffect, useMemo, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';

import { ApiError } from '../../kernel/api/client';
import { useAuth } from '../../kernel/auth/useAuth';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { EmptyState } from '../../kernel/ui/EmptyState';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { MathText } from '../../kernel/ui/MathText';
import QuestionAssets from '../questions/QuestionAssets';
import { useToast } from '../../kernel/ui/Toast';
import {
  answerAssessment,
  getAssessment,
  getAssessmentQuestion,
  startAssessment,
  submitAssessment,
} from './api';
import type {
  AssessmentDetail,
  AssessmentItem,
  AssessmentQuestion,
} from './api';
import {
  answerToText,
  answeredSummary,
  formatCountdown,
  formatMoment,
  isSubmittedStatus,
  kindMeta,
  readOptions,
  remainingSeconds,
  scoreText,
  statusMeta,
} from './format';
import './assessment.css';

/** 单题作答用时上限（毫秒）：页面长时间挂着时避免写入离谱的 duration。 */
const MAX_QUESTION_DURATION_MS = 30 * 60 * 1000;

function initialAnswerMap(items: readonly AssessmentItem[]): Record<string, string> {
  const map: Record<string, string> = {};
  for (const item of items) {
    const text = answerToText(item.answer);
    if (text !== '') map[item.question_id] = text;
  }
  return map;
}

function trimmed(value: string | undefined): string {
  return (value ?? '').trim();
}

/** 作答页：``/assessment/:assessmentId``。 */
export default function AssessmentRunnerPage(): ReactElement {
  const { assessmentId = '' } = useParams<{ assessmentId: string }>();
  const toast = useToast();
  const { currentSpaceId } = useAuth();

  const detail = useAsyncData(
    () => (assessmentId ? getAssessment(assessmentId) : Promise.reject(new Error('缺少测评 id'))),
    [assessmentId, currentSpaceId],
    { enabled: Boolean(assessmentId) },
  );

  // 变更接口（start）会返回最新详情；本地覆盖读取结果，避免整页重新加载。
  const [live, setLive] = useState<AssessmentDetail | null>(null);
  const [starting, setStarting] = useState(false);

  const data = live ?? detail.data;

  const reload = (): void => {
    setLive(null);
    detail.reload();
  };

  const handleStart = async (): Promise<void> => {
    if (!data || starting) return;
    setStarting(true);
    try {
      const started = await startAssessment(data.assessment_id);
      setLive(started);
      toast.info(
        started.deadline_at
          ? `已开始，截止时间 ${formatMoment(started.deadline_at)}。`
          : '已开始，本次不限时。',
      );
    } catch (error) {
      toast.error(
        error instanceof ApiError
          ? `开始失败：${error.displayMessage}`
          : '开始失败：未知错误，请稍后重试。',
      );
      reload();
    } finally {
      setStarting(false);
    }
  };

  if (!assessmentId) {
    return (
      <div className="page">
        <EmptyState
          glyph="🔍"
          title="缺少测评 id"
          description="请从测评列表进入，或检查地址栏里的 /assessment/<id>。"
          action={
            <Link className="btn btn--ghost" to="/assessment">
              返回测评列表
            </Link>
          }
        />
      </div>
    );
  }

  if (detail.loading && !data) {
    return (
      <div className="page">
        <LoadingBlock label="加载测评详情…" />
      </div>
    );
  }

  if (!data) {
    return (
      <div className="page">
        <ErrorState
          error={detail.error}
          title="测评详情加载失败"
          onRetry={reload}
          hint={
            detail.error?.status === 404
              ? '测评不存在，或不属于当前空间/账号（后端会返回 404/403）。'
              : '确认后端已启动，且当前空间一致。'
          }
        />
        <p>
          <Link className="btn btn--ghost" to="/assessment">
            返回测评列表
          </Link>
        </p>
      </div>
    );
  }

  const kindInfo = kindMeta(data.kind);
  const statusInfo = statusMeta(data.status);

  return (
    <div className="page">
      <header className="page__header">
        <div>
          <p className="assessment-back">
            <Link to="/assessment">← 返回测评列表</Link>
          </p>
          <h1 className="page__title">{data.title}</h1>
          <p className="page__subtitle">
            <span className={`badge badge--${kindInfo.tone} badge--sm`}>{kindInfo.label}</span>{' '}
            <span className={`badge badge--${statusInfo.tone} badge--sm`}>{statusInfo.label}</span>{' '}
            · 学段 {data.stage_tag} · 学科 {data.subject} · {data.question_count} 题
            {data.deadline_at ? ` · 截止 ${formatMoment(data.deadline_at)}` : ''}
          </p>
        </div>
        <button type="button" className="btn btn--ghost" onClick={reload} disabled={detail.loading}>
          刷新
        </button>
      </header>

      {isSubmittedStatus(data.status) ? (
        <section className="card">
          <div className="card__header">
            <div>
              <h2 className="card__title">已交卷</h2>
              <p className="card__subtitle">
                交卷时间 {formatMoment(data.submitted_at)} · 已答 {data.answered_count} /{' '}
                {data.question_count} 题
              </p>
            </div>
            <div className="assessment-score-hero">
              <span className="assessment-score-hero__value">{scoreText(data.score)}</span>
              <span className="muted">分</span>
            </div>
          </div>
          <div className="row">
            <Link className="btn btn--primary" to={`/assessment/${data.assessment_id}/report`}>
              查看报告
            </Link>
            <Link className="btn btn--ghost" to="/assessment">
              返回列表
            </Link>
          </div>
          <p className="muted assessment-hint">
            报告里的掌握度是 provisional 规则值；主观题若待复核，将以「已交卷」状态展示。
          </p>
        </section>
      ) : data.status === 'draft' ? (
        <section className="card">
          <div className="card__header">
            <div>
              <h2 className="card__title">准备开始</h2>
              <p className="card__subtitle">
                共 {data.question_count} 题
                {typeof data.config['time_limit_minutes'] === 'number'
                  ? ` · 时限 ${String(data.config['time_limit_minutes'])} 分钟`
                  : ' · 不限时'}
                。开始后计时启动，作答会逐题保存。
              </p>
            </div>
          </div>
          <div className="notice">
            开始前请确认网络稳定：每次作答都会调用后端保存，交卷后由后端统一判分并写入证据。
          </div>
          <div className="row">
            <button
              type="button"
              className="btn btn--primary"
              onClick={() => void handleStart()}
              disabled={starting}
            >
              {starting ? '开始中…' : data.status === 'draft' ? '开始测评' : '继续'}
            </button>
            <Link className="btn btn--ghost" to="/assessment">
              取消，返回列表
            </Link>
          </div>
        </section>
      ) : (
        <ActiveRunner key={data.assessment_id} detail={data} onExit={reload} />
      )}
    </div>
  );
}

// ------------------------------------------------------------------ 作答主体

interface ActiveRunnerProps {
  detail: AssessmentDetail;
  onExit: () => void;
}

function ActiveRunner({ detail, onExit }: ActiveRunnerProps): ReactElement {
  const navigate = useNavigate();
  const toast = useToast();
  const { assessment_id: assessmentId, items, deadline_at: deadlineAt } = detail;
  const total = items.length;

  const [answers, setAnswers] = useState<Record<string, string>>(() => initialAnswerMap(items));
  const [saved, setSaved] = useState<Record<string, string>>(() => initialAnswerMap(items));
  const [index, setIndex] = useState(0);
  const [savingQuestionId, setSavingQuestionId] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [forceNeeded, setForceNeeded] = useState(false);

  // 当前题的选项（详情接口不返回 options，逐题只读补齐并缓存）。
  const [questions, setQuestions] = useState<Record<string, AssessmentQuestion | null>>({});
  const [questionLoading, setQuestionLoading] = useState(false);

  const enteredAtRef = useRef<number>(Date.now());
  const [now, setNow] = useState<number>(() => Date.now());

  const currentItem = items[index];
  const currentQuestionId = currentItem?.question_id ?? '';
  const currentQuestion = currentQuestionId ? questions[currentQuestionId] : undefined;

  const remaining = remainingSeconds(deadlineAt, now);
  const expired = remaining !== null && remaining <= 0;
  const optionList = useMemo(
    () => readOptions(currentQuestion?.options),
    [currentQuestion],
  );

  const answeredCount = items.filter((item) => trimmed(answers[item.question_id]) !== '').length;
  const unansweredNumbers = items
    .map((item, position) => ({ item, position }))
    .filter(({ item }) => trimmed(answers[item.question_id]) === '')
    .map(({ position }) => position + 1);

  // 秒级刷新（只有存在截止时间时才需要）。
  useEffect(() => {
    if (!deadlineAt) return undefined;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [deadlineAt]);

  // 切题时重置单题计时。
  useEffect(() => {
    enteredAtRef.current = Date.now();
  }, [index]);

  // 逐题补齐题干/选项：命中缓存直接用，失败缓存 null（可手动重试）。
  useEffect(() => {
    if (!currentQuestionId) return undefined;
    if (questions[currentQuestionId] !== undefined) return undefined;

    let cancelled = false;
    setQuestionLoading(true);
    getAssessmentQuestion(currentQuestionId)
      .then((question) => {
        if (cancelled) return;
        setQuestions((previous) => ({ ...previous, [currentQuestionId]: question }));
      })
      .catch(() => {
        if (cancelled) return;
        setQuestions((previous) => ({ ...previous, [currentQuestionId]: null }));
      })
      .finally(() => {
        if (!cancelled) setQuestionLoading(false);
      });

    return () => {
      cancelled = true;
    };
    // questions 有意不进依赖：只按当前题 id 触发。
  }, [currentQuestionId]);

  const retryQuestion = (): void => {
    if (!currentQuestionId) return;
    setQuestions((previous) => {
      const next: Record<string, AssessmentQuestion | null> = {};
      for (const [key, value] of Object.entries(previous)) {
        if (key === currentQuestionId) continue;
        next[key] = value;
      }
      return next;
    });
  };

  const setAnswer = (questionId: string, value: string): void => {
    setAnswers((previous) => ({ ...previous, [questionId]: value }));
  };

  const isDirty = (questionId: string): boolean =>
    trimmed(answers[questionId]) !== trimmed(saved[questionId]);

  const handleMutationError = (error: unknown): void => {
    if (error instanceof ApiError) {
      if (error.code === 'assessment_time_limit_exceeded') {
        setForceNeeded(true);
        toast.error(`已超过时限，作答无法再保存：${error.displayMessage}`);
        return;
      }
      if (error.code === 'assessment_already_submitted') {
        toast.info('这份测评已经交卷，正在打开报告…');
        navigate(`/assessment/${assessmentId}/report`, { replace: true });
        return;
      }
      if (error.code === 'assessment_not_started') {
        toast.error(`测评尚未开始：${error.displayMessage}`);
        onExit();
        return;
      }
      toast.error(error.displayMessage);
      return;
    }
    toast.error('操作失败：未知错误，请稍后重试。');
  };

  /**
   * 保存一题作答。
   * - ``silent``：切题/交卷前的自动保存，成功不打扰用户；
   * - 返回 ``false`` 表示保存失败（调用方应中止跳题/交卷）。
   */
  const persist = async (questionId: string, silent = false): Promise<boolean> => {
    const value = trimmed(answers[questionId]);
    if (value === '') {
      if (!silent) toast.error('答案不能为空：可以先写下答案，或直接跳过这一题。');
      return false;
    }
    if (value === trimmed(saved[questionId])) return true;

    const durationMs = Math.min(MAX_QUESTION_DURATION_MS, Math.max(0, Date.now() - enteredAtRef.current));
    setSavingQuestionId(questionId);
    try {
      await answerAssessment(assessmentId, {
        question_id: questionId,
        answer: value,
        duration_ms: Math.round(durationMs),
      });
      setSaved((previous) => ({ ...previous, [questionId]: value }));
      if (!silent) toast.success('本题已保存。');
      return true;
    } catch (error) {
      handleMutationError(error);
      return false;
    } finally {
      setSavingQuestionId(null);
    }
  };

  const goTo = async (target: number): Promise<void> => {
    if (target < 0 || target >= total || target === index) return;
    setConfirming(false);
    if (currentQuestionId && !expired && isDirty(currentQuestionId)) {
      const ok = await persist(currentQuestionId, true);
      if (!ok) return;
    }
    setIndex(target);
  };

  const handleSubmit = async (force: boolean): Promise<void> => {
    if (submitting) return;
    if (!force && currentQuestionId && !expired && isDirty(currentQuestionId)) {
      const ok = await persist(currentQuestionId, true);
      if (!ok) return;
    }
    setSubmitting(true);
    try {
      await submitAssessment(assessmentId, force);
      toast.success('已交卷，正在打开报告…');
      navigate(`/assessment/${assessmentId}/report`, { replace: true });
    } catch (error) {
      if (error instanceof ApiError && error.code === 'assessment_time_limit_exceeded') {
        setForceNeeded(true);
        toast.error(`已超过时限：${error.displayMessage}；可点「强制交卷」提交已有答案。`);
      } else {
        handleMutationError(error);
      }
      setConfirming(false);
    } finally {
      setSubmitting(false);
    }
  };

  const stem = currentQuestion?.stem ?? currentItem?.stem ?? '（题干缺失：题目可能已归档）';
  const questionType = currentQuestion?.question_type ?? currentItem?.question_type ?? '';
  const currentValue = currentQuestionId ? answers[currentQuestionId] ?? '' : '';
  const currentSaved = currentQuestionId ? saved[currentQuestionId] ?? '' : '';

  if (total === 0) {
    return (
      <EmptyState
        glyph="🫥"
        title="这份测评没有题目"
        description="详情返回的 items 为空。可能是选题失败后遗留的草稿，建议回到列表重新创建。"
        action={
          <Link className="btn btn--ghost" to="/assessment">
            返回列表
          </Link>
        }
      />
    );
  }

  return (
    <>
      <section className="card assessment-toolbar">
        <div className="assessment-toolbar__left">
          <span className="assessment-toolbar__counter">
            第 <strong>{index + 1}</strong> / {total} 题
          </span>
          <span className="muted">{answeredSummary(answeredCount, total)}</span>
        </div>
        <div className="assessment-toolbar__right">
          {remaining !== null ? (
            <span
              className={`assessment-timer${
                expired
                  ? ' assessment-timer--danger'
                  : remaining <= 300
                    ? ' assessment-timer--warn'
                    : ''
              }`}
              role="timer"
              aria-live="off"
            >
              <span className="muted">剩余</span> {formatCountdown(remaining)}
            </span>
          ) : (
            <span className="muted">不限时</span>
          )}
          <button
            type="button"
            className="btn btn--primary btn--sm"
            onClick={() => setConfirming((value) => !value)}
            disabled={submitting}
          >
            交卷
          </button>
        </div>
      </section>

      {expired ? (
        <div className="notice notice--danger">
          已到达时限：继续作答不会再保存。请点「强制交卷」提交已经保存的答案。
          <button
            type="button"
            className="btn btn--danger btn--sm assessment-inline-btn"
            onClick={() => {
              setConfirming(true);
            }}
          >
            强制交卷
          </button>
        </div>
      ) : null}

      {forceNeeded && !expired ? (
        <div className="notice notice--warn">
          后端判定已超时。可以点「强制交卷」提交已有答案，或联系管理员确认时限配置。
        </div>
      ) : null}

      <section className="card">
        <div className="assessment-nav" role="tablist" aria-label="题目导航">
          {items.map((item, position) => {
            const answered = trimmed(answers[item.question_id]) !== '';
            return (
              <button
                key={item.item_id}
                type="button"
                role="tab"
                aria-selected={position === index}
                className={`assessment-nav__btn${
                  position === index ? ' assessment-nav__btn--active' : ''
                }${answered ? ' assessment-nav__btn--answered' : ''}`}
                title={`第 ${position + 1} 题 · ${answered ? '已答' : '未答'}`}
                onClick={() => void goTo(position)}
              >
                {position + 1}
              </button>
            );
          })}
        </div>
        <p className="muted assessment-legend">
          <span className="assessment-legend__dot assessment-legend__dot--answered" /> 已答{' '}
          <span className="assessment-legend__dot assessment-legend__dot--current" /> 当前题
        </p>

        <hr className="divider" />

        <div className="assessment-question">
          <div className="assessment-question__meta">
            <span className={`badge badge--${questionType ? 'outline' : 'slate'} badge--sm`}>
              {questionType || '未知题型'}
            </span>
            <span className="muted">第 {currentItem?.order ?? index + 1} 题 · 本题 {scoreText(currentItem?.score)} 分</span>
            {currentQuestionId ? (
              <span className="muted mono assessment-question__id">
                {currentQuestionId.slice(0, 8)}…
              </span>
            ) : null}
          </div>

          <h2 className="assessment-stem">
            <MathText text={stem} />
          </h2>

          {/* 测评里同样要出「缺图」占位：否则图片题在测评页是无声的空白。 */}
          {currentQuestionId ? <QuestionAssets questionId={currentQuestionId} /> : null}

          {questionLoading ? <p className="muted">正在加载选项…</p> : null}

          {!questionLoading && currentQuestion === null && currentQuestionId ? (
            <div className="notice notice--warn">
              选项加载失败（题目可能已归档或题库接口不可用）。可直接填写答案，或{' '}
              <button type="button" className="btn btn--ghost btn--sm" onClick={retryQuestion}>
                重试
              </button>
            </div>
          ) : null}

          {optionList.length > 0 ? (
            <div className="assessment-options" role="radiogroup" aria-label="选项">
              {optionList.map((option) => (
                <label
                  key={option.key}
                  className={`assessment-option${
                    trimmed(currentValue) === option.key ? ' assessment-option--active' : ''
                  }`}
                >
                  <input
                    type="radio"
                    name={`assessment-answer-${currentQuestionId}`}
                    checked={trimmed(currentValue) === option.key}
                    disabled={expired || savingQuestionId === currentQuestionId}
                    onChange={() => setAnswer(currentQuestionId, option.key)}
                  />
                  <span className="assessment-option__key">{option.key}</span>
                  <MathText className="assessment-option__text" text={option.text} />
                </label>
              ))}
            </div>
          ) : null}

          {optionList.length === 0 ? (
            <div className="field">
              <label htmlFor="assessment-answer">你的答案</label>
              <textarea
                id="assessment-answer"
                className="textarea"
                rows={2}
                value={currentValue}
                disabled={expired || savingQuestionId === currentQuestionId}
                placeholder="填空/简答题直接写答案；选择判断题也可以直接填 A / true 等标准值。"
                onChange={(event) => setAnswer(currentQuestionId, event.target.value)}
              />
              <p className="field__hint">判分在后端交卷时统一进行，作答阶段不会显示对错。</p>
            </div>
          ) : null}

          <div className="assessment-question__actions">
            <button
              type="button"
              className="btn btn--ghost"
              onClick={() => void goTo(index - 1)}
              disabled={index === 0}
            >
              上一题
            </button>
            <button
              type="button"
              className="btn btn--primary"
              onClick={() => void persist(currentQuestionId)}
              disabled={
                expired ||
                savingQuestionId === currentQuestionId ||
                !currentQuestionId ||
                trimmed(currentValue) === ''
              }
            >
              {savingQuestionId === currentQuestionId ? '保存中…' : '保存本题'}
            </button>
            <button
              type="button"
              className="btn btn--ghost"
              onClick={() => void goTo(index + 1)}
              disabled={index >= total - 1}
            >
              下一题
            </button>
            {index >= total - 1 ? (
              <button
                type="button"
                className="btn btn--primary"
                onClick={() => setConfirming(true)}
                disabled={submitting}
              >
                去交卷
              </button>
            ) : null}
          </div>

          <p className="muted assessment-save-hint">
            {savingQuestionId === currentQuestionId
              ? '正在保存…'
              : isDirty(currentQuestionId)
                ? '本题有未保存的修改：切题或交卷时自动保存。'
                : currentSaved !== ''
                  ? '本题已保存。'
                  : '本题尚未作答。'}
          </p>
        </div>
      </section>

      {confirming ? (
        <section className="card assessment-confirm" role="dialog" aria-modal="false" aria-label="交卷确认">
          <h2 className="card__title">确认交卷？</h2>
          <p className="card__subtitle">
            交卷后不能继续作答，后端会立即判分并生成报告。
          </p>
          <ul className="assessment-confirm__summary">
            <li>
              总题数 <strong>{total}</strong>
            </li>
            <li>
              已答 <strong>{answeredCount}</strong>
            </li>
            <li className={unansweredNumbers.length > 0 ? 'assessment-confirm__warn' : ''}>
              未答 <strong>{unansweredNumbers.length}</strong>
            </li>
          </ul>
          {unansweredNumbers.length > 0 ? (
            <div className="notice notice--warn">
              还有 {unansweredNumbers.length} 题未作答（第 {unansweredNumbers.join('、')} 题）。
              未答题按错处理、不计分，但仍建议先补答。
            </div>
          ) : (
            <div className="notice notice--success">全部题目已作答，可以交卷。</div>
          )}
          <div className="row">
            <button
              type="button"
              className="btn btn--primary"
              onClick={() => void handleSubmit(forceNeeded || expired)}
              disabled={submitting}
            >
              {submitting ? '交卷中…' : expired || forceNeeded ? '强制交卷' : '确认交卷'}
            </button>
            <button
              type="button"
              className="btn btn--ghost"
              onClick={() => setConfirming(false)}
              disabled={submitting}
            >
              继续作答
            </button>
          </div>
        </section>
      ) : null}
    </>
  );
}