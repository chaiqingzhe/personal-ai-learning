import { useEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';
import { useSearchParams } from 'react-router-dom';

import { ApiError } from '../../kernel/api/client';
import type { AttemptAnswer, AttemptEvent, KnowledgeState } from '../../kernel/api/types';
import { useAuth } from '../../kernel/auth/useAuth';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { knowledgeLabel, useKnowledgeNames } from '../../kernel/hooks/useKnowledgeNames';
import { listPending, removePending } from '../../kernel/offline/queue';
import { EmptyState } from '../../kernel/ui/EmptyState';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { MathText } from '../../kernel/ui/MathText';
import QuestionAssets from '../questions/QuestionAssets';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { MasteryBadge, masteryDelta, MasteryBar } from '../../kernel/ui/MasteryBadge';
import { useToast } from '../../kernel/ui/Toast';
import { isUuid } from '../../kernel/utils/uuid';
import {
  getDueReviews,
  getNextSelection,
  getPracticeQuestion,
  listPracticeQuestions,
  listQuestionsForKnowledgePoint,
  listStatesFor,
  newClientAttemptId,
  readDueReview,
  readSelectedQuestions,
} from './api';
import {
  autoEvidenceType,
  evidenceLabel,
  EXPECTED_DURATION_MS,
  FIXED_HINT_LEVEL,
  hintLabel,
  isIndependent,
  parsePracticeSource,
  practiceSourceLabel,
  weightSourceLabel,
} from './evidence';
import type { PracticeSource } from './evidence';
import { formatDurationMs } from './format';
import { judgeAnswer } from './judge';
import {
  describeQueueError,
  enqueueReplayableAttempt,
  isAttemptAnswer,
  shouldQueueOffline,
  submitAttemptCompat,
  useOfflineSync,
} from './offline';
import { OfflineStatusBar } from './OfflineStatusBar';
import { normalizePracticeOptions } from './options';
import type { PracticeOption } from './options';
import { PhotoCapture } from './PhotoCapture';
import { buildAttemptPayload, buildGradedPayload, isAnswerScrubbed, retestPlan } from './submission';
import { describeVerdict } from './verdict';
import './practice.css';

const PICKER_LIMIT = 10;

/** 选题得到的一道题，``source`` 决定证据类型（见 ``evidence.autoEvidenceType``）。 */
interface PickedQuestion {
  questionId: string;
  source: PracticeSource;
}

/**
 * 提交结果有两种形状：旧后端返回 ``AttemptEvent``（前端判分），A3 之后返回
 * ``AttemptAnswer``（服务端判分 + 三态）。用判别联合而不是把两者糊成一个可选字段，
 * 结果卡才能明确区分「已入账 / 待审核 / 请求失败」。
 */
type SubmitOutcome =
  | { kind: 'legacy'; attempt: AttemptEvent; unscrubbedBackend: boolean }
  | {
      kind: 'graded';
      answer: AttemptAnswer;
      /** 这次提交时用户是否自评答对（只影响结果卡文案）。 */
      selfReported: boolean;
      viewedSolutionBeforeAnswer: boolean;
    };

/**
 * 选题链路（每次失败都不阻断下一步，三步全空时抛出最后一个错误）：
 *
 * 1. **到期复习**：``GET /planning/due`` → 取到期任务。后端 ``DueTaskOut`` 只给
 *    ``knowledge_point_id``（没有 ``question_id``），所以用
 *    ``GET /questions/?knowledge_point_id=...`` 换一道该知识点的题复测；
 * 2. **新题**：``POST /planning/selection/next``（AQSE 选题）；
 * 3. **回退**：``GET /questions/?limit=10`` 取题库前几道（随机/最近）。
 */
async function pickPracticeQuestion(): Promise<PickedQuestion | null> {
  let lastError: unknown = null;

  try {
    const due = await getDueReviews();
    for (const raw of due) {
      const review = readDueReview(raw);
      if (!review) continue;
      if (review.question_id && isUuid(review.question_id)) {
        return { questionId: review.question_id, source: 'review' };
      }
      if (review.knowledge_point_id && isUuid(review.knowledge_point_id)) {
        const questions = await listQuestionsForKnowledgePoint(review.knowledge_point_id, 1);
        const first = questions.items[0];
        if (first) return { questionId: first.question_id, source: 'review' };
      }
    }
  } catch (error) {
    lastError = error;
  }

  try {
    const selected = readSelectedQuestions(await getNextSelection(PICKER_LIMIT)).find((item) =>
      isUuid(item.question_id),
    );
    if (selected) return { questionId: selected.question_id, source: 'new' };
  } catch (error) {
    lastError = error;
  }

  try {
    const fallback = await listPracticeQuestions(PICKER_LIMIT);
    const first = fallback.items[0];
    if (first) return { questionId: first.question_id, source: 'fallback' };
  } catch (error) {
    lastError = error;
  }

  if (lastError) throw lastError;
  return null;
}

/**
 * 练习页：选题 / 作答 / 离线队列状态条 / 拍题入口。
 *
 * 提交作答走 :func:`./offline.submitAttemptCompat`（线上与离线重放共用），
 * 断网时转存 :mod:`../../kernel/offline/queue`，由 :func:`./offline.useOfflineSync`
 * 在页面加载、网络恢复时自动重放。
 */
export default function PracticePage(): ReactElement {
  const [searchParams, setSearchParams] = useSearchParams();
  const { currentSpaceId, user } = useAuth();
  // 离线队列的同步编排挂在这里（练习页常驻组件）：进入页面、网络恢复、切 space 时自动重放。
  const offline = useOfflineSync(currentSpaceId, user?.user_id ?? null);
  const questionId = searchParams.get('questionId');
  const source = parsePracticeSource(searchParams.get('source'));

  const pick = (id: string, nextSource: PracticeSource | null): void =>
    setSearchParams(nextSource ? { questionId: id, source: nextSource } : { questionId: id });
  const clear = (): void => setSearchParams({});

  return (
    <div className="page">
      <OfflineStatusBar
        online={offline.online}
        pending={offline.pending}
        blocked={offline.blocked}
        supported={offline.supported}
        syncing={offline.syncing}
        lastSyncedAt={offline.lastSyncedAt}
        lastError={offline.lastError}
        onSync={offline.syncNow}
      />
      {questionId ? (
        <PracticeRunner
          key={questionId}
          questionId={questionId}
          source={source}
          onExit={clear}
          pendingCount={offline.pending}
        />
      ) : (
        <PracticePicker onPick={pick} />
      )}
    </div>
  );
}

// --------------------------------------------------------------------- 选题

function PracticePicker({
  onPick,
}: {
  onPick: (questionId: string, source: PracticeSource | null) => void;
}): ReactElement {
  const { currentSpaceId } = useAuth();
  const list = useAsyncData(() => listPracticeQuestions(PICKER_LIMIT), [currentSpaceId]);
  const [manualId, setManualId] = useState('');
  const [manualError, setManualError] = useState<string | null>(null);
  const [picking, setPicking] = useState(false);
  const [pickError, setPickError] = useState<string | null>(null);

  const questions = list.data?.items ?? [];

  const handleAutoPick = async (): Promise<void> => {
    setPicking(true);
    setPickError(null);
    try {
      const picked = await pickPracticeQuestion();
      if (!picked) {
        setPickError('没有可用的题目：到期复习、AQSE 选题、题库回退都没取到题。');
        return;
      }
      onPick(picked.questionId, picked.source);
    } catch (error) {
      setPickError(
        error instanceof ApiError
          ? error.displayMessage
          : '智能选题失败，请稍后重试，或在下方手动输入 question_id。',
      );
    } finally {
      setPicking(false);
    }
  };

  return (
    <>
      <header className="page__header">
        <div>
          <h1 className="page__title">练习</h1>
          <p className="page__subtitle">
            选一道题作答。提交后由后端记一条作答证据，并返回该次作答的证据权重与五级状态。
            「智能选题」优先到期复习，其次 AQSE 新题，最后回退题库随机。
            弱网 / 断网时作答会先存本机，联网后自动重放；纸质题可「拍照 / 选图」上传成图文材料。
          </p>
        </div>
        <div className="practice-manual-wrap">
          <div className="row">
            <button
              type="button"
              className="btn btn--primary"
              onClick={() => void handleAutoPick()}
              disabled={picking}
            >
              {picking ? '选题中…' : '智能选题'}
            </button>
            <PhotoCapture />
          </div>
          {pickError ? (
            <p className="field__error" role="alert">
              {pickError}
            </p>
          ) : null}
          <form
            className="row"
            onSubmit={(event) => {
              event.preventDefault();
              const trimmed = manualId.trim();
              if (!trimmed) return;
              // 后端路径参数是 UUID：非 UUID 会得到 422（validation_failed），
              // 与「题目不存在」的 404 是两种错误，这里先拦掉格式问题。
              if (!isUuid(trimmed)) {
                setManualError(
                  'question_id 必须是 UUID（8-4-4-4-12，例如 3f1c2a9e-1b7d-4c3e-9a55-0d6f8b2c7e41）。格式不对会被后端判为 422。',
                );
                return;
              }
              setManualError(null);
              onPick(trimmed, null);
            }}
          >
            <input
              className="input practice-manual"
              placeholder="直接输入 question_id（UUID）"
              value={manualId}
              onChange={(event) => {
                setManualId(event.target.value);
                if (manualError) setManualError(null);
              }}
              aria-label="question id"
              aria-invalid={manualError !== null}
            />
            <button type="submit" className="btn btn--ghost" disabled={!manualId.trim()}>
              打开
            </button>
          </form>
          {manualError ? (
            <p className="field__error" role="alert">
              {manualError}
            </p>
          ) : null}
        </div>
      </header>

      <section className="card">
        <div className="card__header">
          <h2 className="card__title">最近可练题目</h2>
          <span className="muted">最多 {PICKER_LIMIT} 道</span>
        </div>

        {list.loading ? <LoadingBlock label="加载题目…" /> : null}
        {!list.loading && list.error ? (
          <ErrorState error={list.error} title="题目加载失败" onRetry={list.reload} />
        ) : null}
        {!list.loading && !list.error && questions.length === 0 ? (
          <EmptyState
            glyph="✏️"
            title="题库里还没有可练的题"
            description="先去题库导入题目，或在上面直接输入一个 question_id。"
          />
        ) : null}

        {questions.length > 0 ? (
          <ul className="practice-picker">
            {questions.map((question) => (
              <li key={question.question_id} className="practice-picker__item">
                <div className="practice-picker__main">
                  <span className="badge badge--outline">{question.question_type}</span>
                  <span className="practice-picker__stem">{question.stem}</span>
                  <span className="muted">
                    v{question.version} · 知识点 {question.knowledge_point_ids.length} 个
                  </span>
                </div>
                <button
                  type="button"
                  className="btn btn--primary btn--sm"
                  onClick={() => onPick(question.question_id, null)}
                >
                  练这道
                </button>
              </li>
            ))}
          </ul>
        ) : null}
      </section>
    </>
  );
}

// --------------------------------------------------------------------- 作答

/**
 * 题目详情加载失败的文案：按后端 code 分成「ID 格式不对（422 validation_failed）」
 * 与「题目不存在（404 question_not_found）」两套，不再一律说「后端返回 404」。
 */
function describeQuestionLoadError(error: ApiError | null): {
  title: string;
  hint: string;
  retryable: boolean;
} {
  if (error && (error.code === 'validation_failed' || error.status === 422)) {
    return {
      title: '题目 ID 格式不对',
      hint: 'question_id 必须是 UUID（8-4-4-4-12）。请回到列表点「练这道」，或粘贴完整 UUID 后再打开。',
      retryable: false,
    };
  }
  if (error && (error.code === 'question_not_found' || error.status === 404)) {
    return {
      title: '题目不存在',
      hint: '该题不在当前 space / 学段可见范围内，或已被归档；换一道题再试。',
      retryable: false,
    };
  }
  return {
    title: '题目加载失败',
    hint: '若刚切换 space，可重试一次；确认后端已启动且当前 space 上下文有效。',
    retryable: true,
  };
}

interface RunnerProps {
  questionId: string;
  source: PracticeSource | null;
  onExit: () => void;
  /** 当前全局待同步条数（离线保存后展示在卡片里）。 */
  pendingCount: number;
}

/**
 * 「这是复测」横幅。抽成组件只为能被单独渲染断言：文案是**诚实性声明**，
 * 说错一次就会让用户以为复测不计入（后端只降权 0.10，仍 n_ind+1）。
 */
export function RetestNotice(): ReactElement {
  return (
    <p className="report-inline-warn">
      这是同一道题的复测：再次提交会带 <code>is_retest</code> 并挂到上一次作答上，后端把
      <code>weight_source</code> 标成 <code>degraded</code> 并按规则下调权重。
      降权不等于不计入：这条仍会作为一条作答进入掌握度统计，只是权重更低；具体档位以后端入账结果为准。
    </p>
  );
}

export function PracticeRunner({
  questionId,
  source,
  onExit,
  pendingCount,
}: RunnerProps): ReactElement {
  const toast = useToast();
  const { currentSpaceId, user } = useAuth();
  const { names } = useKnowledgeNames(true);

  const questionState = useAsyncData(() => getPracticeQuestion(questionId), [questionId]);
  const question = questionState.data;

  const [statesVersion, setStatesVersion] = useState(0);
  const statesState = useAsyncData(
    () =>
      question
        ? listStatesFor(question.knowledge_point_ids)
        : Promise.resolve({ items: [], empty: [] }),
    [questionId, statesVersion],
    { enabled: Boolean(question) },
  );

  const [responseText, setResponseText] = useState('');
  const [selfCorrect, setSelfCorrect] = useState<'yes' | 'no' | null>(null);
  const [viewedSolution, setViewedSolution] = useState(false);
  const [errorType, setErrorType] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<SubmitOutcome | null>(null);
  /**
   * 最近一次提交的**失败原因**。与「离线保存」分开展示：请求失败表示这次作答
   * 没有入账，不能渲染成 0 分 / 空证据（那会和「真实零分」混淆）。
   */
  const [submitError, setSubmitError] = useState<string | null>(null);
  /**
   * 断网时已成功入队的那条作答。不伪造 ``AttemptEvent``（没有服务端返回的权重），
   * 只用于：① 锁住表单防止重复提交；② 侧栏展示「已离线保存 / 待同步」状态。
   */
  const [offlineSaved, setOfflineSaved] = useState<{
    clientAttemptId: string;
    savedAt: number;
    /**
     * 本地能判分时的判分与证据分类；学生视图没有标准答案，这里为 ``null``，
     * 卡片改说「待服务端判分」，不能拿自评冒充判分。
     */
    verdict: ReturnType<typeof describeVerdict> | null;
    /** 本地已确定的证据类型（提交时选定的），用于离线卡片展示分类。 */
    evidenceType: ReturnType<typeof autoEvidenceType>;
    viewedSolutionBeforeAnswer: boolean;
  } | null>(null);
  /** 离线记录已被自动重放成功（此时仍锁表单，但卡片改显示「已同步」）。 */
  const [offlineSynced, setOfflineSynced] = useState(false);
  /**
   * 「下一次提交要挂到哪条作答上」。**只是候选 parent**：提交成功后就会写入，
   * 但只有用户真的点了「再试一次」才算复测（``retestArmed``）。分开的理由：
   * 否则第一次提交成功就会挂出「这是复测」的横幅，与同一屏的「独立证据」自相矛盾。
   *
   * 离线记录没有服务端 id，候选为 ``null``——那条只能按普通作答入账（后端没有
   * 「按题去重」，不会因为我们没标就自动降权），所以离线路径要避免同题反复重练。
   */
  const [retestParent, setRetestParent] = useState<string | null>(null);
  /** 用户点过「再试一次」→ 下一次提交才是复测（横幅、payload 都看它）。 */
  const [retestArmed, setRetestArmed] = useState(false);
  const [beforeStates, setBeforeStates] = useState<KnowledgeState[] | null>(null);
  const startedAt = useRef<number>(Date.now());

  useEffect(() => {
    if (question) startedAt.current = Date.now();
  }, [question]);

  // 离线记录是否已被自动重放成功：pendingCount 变化时回查一次队列。
  // 找到 → 仍在队列；找不到 → 已被 flush 删除（或用户撤销），卡片改显示「已同步」。
  useEffect(() => {
    if (!offlineSaved) return undefined;
    let cancelled = false;
    void listPending()
      .then((records) => {
        if (cancelled) return;
        const stillQueued = records.some(
          (record) => record.client_attempt_id === offlineSaved.clientAttemptId,
        );
        if (!stillQueued) setOfflineSynced(true);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [offlineSaved, pendingCount]);

  // 证据类型不再手选：到期复习 → E4，其余 → E1；「看过解析」仍强制 E3（后端硬规则）。
  // 提示等级固定 L0，所以不会触发「L2+ ⇒ E3」的约束。
  const evidenceType = autoEvidenceType(source, viewedSolution);

  const judged = useMemo(
    () => (question ? judgeAnswer(question.answer, responseText) : { gradable: false, correct: false, expected: null }),
    [question, responseText],
  );

  // A3 学生视图把 ``answer`` 脱敏成 {}：此时前端没有判分依据，必须把作答原文交给服务端。
  // 仍保留旧分支，是因为本地可能连到尚未升级的后端（它返回完整答案）。
  const scrubbed = question ? isAnswerScrubbed(question.answer) : false;

  const effectiveCorrect = judged.gradable ? judged.correct : selfCorrect === 'yes';
  // 已入账（result）或已离线保存（offlineSaved）都锁表单：答案是同一份证据，不能重复提交。
  const locked = result !== null || offlineSaved !== null;
  const canSubmit =
    question !== null &&
    responseText.trim() !== '' &&
    // 学生视图下前端判不了分：服务端能自动判就让它判，用户不选自评也能提交
    // （``self_report`` 随之为 false）；只有旧后端/无标准答案的题才必须自评。
    (judged.gradable || scrubbed || selfCorrect !== null) &&
    !submitting &&
    !locked;

  /**
   * 选项归一化：``options`` 是后端声明为 ``Any`` 的字段。
   * 之前这里只取 ``key`` 就渲染成按钮，选项文本整段丢失（选择题没法作答）；
   * 现在拿到 ``{key,label}``，按钮同时显示字母与文本，点击仍只提交 ``key``。
   */
  const options = useMemo<PracticeOption[]>(
    () => (question ? normalizePracticeOptions(question.options) : []),
    [question],
  );

  const handleSubmit = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    if (!question || !canSubmit) return;

    const snapshot = statesState.data?.items ?? null;
    const durationMs = Math.max(0, Date.now() - startedAt.current);
    const trimmedErrorType = errorType.trim();
    const clientAttemptId = newClientAttemptId();

    // 先在 try 外构造：断网时要用同一个 payload（含 client_attempt_id）入离线队列。
    // · 学生视图（answer 已脱敏）→ 只交作答原文，判分交给后端；
    // · 旧后端（answer 仍有内容）→ 保留本地判分旧路径，否则连 422 都过不去。
    //   ``self_report`` 的口径：无标准答案的题由用户自评（答对 true）；能本地判分时恒 false。
    const payload = scrubbed
      ? buildGradedPayload({
          questionId: question.question_id,
          questionVersion: question.version,
          evidenceType,
          hintLevelUsed: FIXED_HINT_LEVEL,
          clientAttemptId,
          submittedAnswer: responseText.trim(),
          selfReport: judged.gradable ? false : selfCorrect === 'yes',
          viewedSolutionBeforeAnswer: viewedSolution,
          durationMs,
          expectedDurationMs: EXPECTED_DURATION_MS,
          errorType: trimmedErrorType,
          // 只有「点过再试一次且拿到过服务端 id」才标复测；首次作答恒为 null。
          retestOf: retestArmed ? retestParent : null,
        })
      : buildAttemptPayload({
          questionId: question.question_id,
          questionVersion: question.version,
          evidenceType,
          hintLevelUsed: FIXED_HINT_LEVEL,
          clientAttemptId,
          isCorrect: effectiveCorrect,
          viewedSolutionBeforeAnswer: viewedSolution,
          durationMs,
          expectedDurationMs: EXPECTED_DURATION_MS,
          errorType: trimmedErrorType,
          retestOf: retestArmed ? retestParent : null,
        });

    setSubmitting(true);
    setSubmitError(null);
    try {
      const outcome = await submitAttemptCompat(payload);

      setBeforeStates(snapshot);
      if (isAttemptAnswer(outcome)) {
        setResult({
          kind: 'graded',
          answer: outcome,
          selfReported: !judged.gradable && selfCorrect === 'yes',
          viewedSolutionBeforeAnswer: viewedSolution,
        });
        // 待审核没有 attempt 事件：下一次重答也就没有可挂的 parent，宁可不算复测。
        setRetestParent(outcome.attempt?.attempt_id ?? null);
        setRetestArmed(false);
        setStatesVersion((current) => current + 1);
        if (outcome.status === 'pending_review') {
          toast.info('作答已提交，等待审核；本次未写入证据');
        } else {
          toast.success(
            outcome.metadata.from_cache === true
              ? '这次作答此前已入账（幂等命中，未重复计分）'
              : '作答已记录',
          );
        }
      } else {
        setResult({ kind: 'legacy', attempt: outcome, unscrubbedBackend: !scrubbed });
        // 只记录「下一次重答的候选 parent」，不直接进入复测态：这次提交本身不是复测。
        setRetestParent(outcome.attempt_id);
        setRetestArmed(false);
        setStatesVersion((current) => current + 1);
        toast.success(
          outcome.metadata.from_cache === true
            ? '这次作答此前已入账（幂等命中，未重复计分）'
            : '作答已记录',
        );
      }
    } catch (error) {
      // 网络错误 / 超时：入本地队列，绝不丢作答（答案保留在输入框，幂等键已生成）。
      if (shouldQueueOffline(error)) {
        try {
          await enqueueReplayableAttempt(payload, {
            spaceId: currentSpaceId,
            userId: user?.user_id ?? null,
          });
          setOfflineSynced(false);
          setOfflineSaved({
            clientAttemptId,
            savedAt: Date.now(),
            // 学生视图没有标准答案，本地无法判分：给 null 让卡片说「待服务端判分」，
            // 不拿用户自评冒充判分。旧后端仍按本地判分展示。
            verdict: scrubbed
              ? null
              : describeVerdict({
                  isCorrect: effectiveCorrect,
                  evidenceType,
                  viewedSolutionBeforeAnswer: viewedSolution,
                }),
            evidenceType,
            viewedSolutionBeforeAnswer: viewedSolution,
          });
          toast.info('已离线保存，联网后自动提交');
        } catch (queueError) {
          const message = `网络不可用，且离线保存失败：${describeQueueError(queueError)}。答案仍保留在输入框，请勿关闭页面。`;
          toast.error(message);
          // 队列也失败时不能只弹 toast：结果区要明确「未入账」，避免用户以为已保存。
          setSubmitError(message);
        }
        return;
      }
      const message = error instanceof ApiError ? error.displayMessage : '提交作答失败';
      // 请求失败 ≠ 答错：结果卡显式展示错误态，绝不渲染成 0 分 / 空证据。
      setSubmitError(message);
      // 429 限流不是「断网」：不进离线队列（队列会把 429 当可重试并反复重放），
      // 直接把后端 Retry-After 说清楚，让用户等 N 秒再手动提交。
      if (error instanceof ApiError && error.status === 429) {
        toast.error(error.rateLimitMessage ?? '请求过于频繁，请稍后再试。');
        return;
      }
      // 409 question_version_stale：复测期间题目被别人改过版本，后端拒绝按旧版本入账。
      // 这时继续拿旧 parent 重试只会一直 409；清掉复测标记并重拉题目，让用户按新版本重答。
      if (error instanceof ApiError && error.status === 409 && error.code === 'question_version_stale') {
        setRetestParent(null);
        setRetestArmed(false);
        questionState.reload();
        setSubmitError('题目已更新到新版本，本次未入账；请按新版题目重新作答。');
        toast.error('题目已更新到新版本，请按新版题目重新作答（本次未入账）。');
        return;
      }
      toast.error(message);
    } finally {
      setSubmitting(false);
    }
  };

  /** 撤销本地离线记录（例如这条作答本来就想作废）。 */
  const handleDiscardOffline = async (): Promise<void> => {
    if (!offlineSaved) return;
    try {
      await removePending(offlineSaved.clientAttemptId);
      setOfflineSynced(false);
      setOfflineSaved(null);
      toast.info('已撤销本地离线记录，可以重新作答');
    } catch (error) {
      toast.error(`撤销失败：${describeQueueError(error)}`);
    }
  };

  const handleRetry = (): void => {
    // 复测同**一道**题：这次入账要挂在刚才那条 attempt 上，标 is_retest + 降权。
    // 旧实现只清状态、不标复测，还顺手把「看过解析」复位——于是「看过判定后重答」
    // 会被记成一条全新、且拿满权重的作答。这里反过来：
    // ① 记住 parent 并进入「已武装」态（后端据此识别复测、把权重 −0.10）；
    // ② 保留「看过解析」标记（看过就是看过，不许洗掉）。再次强调：降权 ≠ 不计入。
    const plan = retestPlan(
      result === null
        ? null
        : result.kind === 'legacy'
          ? result.attempt.attempt_id
          : (result.answer.attempt?.attempt_id ?? null),
    );
    setRetestParent(plan.parent);
    setRetestArmed(plan.armed);
    setResult(null);
    setSubmitError(null);
    setResponseText('');
    setSelfCorrect(null);
    setErrorType('');
    startedAt.current = Date.now();
  };

  if (questionState.loading) {
    return <LoadingBlock label="加载题目…" />;
  }

  if (questionState.error || question === null) {
    const failure = describeQuestionLoadError(questionState.error);
    return (
      <>
        <header className="page__header">
          <button type="button" className="btn btn--ghost btn--sm" onClick={onExit}>
            ← 换一道题
          </button>
        </header>
        <ErrorState
          error={questionState.error}
          title={failure.title}
          onRetry={failure.retryable ? questionState.reload : undefined}
          hint={failure.hint}
        />
      </>
    );
  }

  const kpIds =
    result === null
      ? question.knowledge_point_ids
      : result.kind === 'legacy'
        ? (result.attempt.metadata.knowledge_point_ids ?? question.knowledge_point_ids)
        : (result.answer.metadata.knowledge_point_ids ?? question.knowledge_point_ids);
  const beforeMap = new Map((beforeStates ?? []).map((state) => [state.knowledge_point_id, state]));
  // ``items`` 是有证据的状态；``empty`` 是显式查询但尚无证据的知识点（provisional 空状态）。
  const afterMap = new Map(
    [...(statesState.data?.items ?? []), ...(statesState.data?.empty ?? [])].map((state) => [
      state.knowledge_point_id,
      state,
    ]),
  );

  // 离线卡片能确定的只有「提交时选定的证据类型」；学生视图没有判分，不能伪造对错。
  const offlineIndependent = offlineSaved
    ? isIndependent(offlineSaved.evidenceType) && !offlineSaved.viewedSolutionBeforeAnswer
    : false;

  return (
    <>
      <header className="page__header">
        <div>
          <h1 className="page__title">作答</h1>
          <p className="page__subtitle">
            本次作答会写成一条 <code>attempt_events</code> 证据；权重由后端按六档表填充。
          </p>
        </div>
        <div className="row">
          {source ? (
            <span className="badge badge--outline">{practiceSourceLabel(source)}</span>
          ) : null}
          <button type="button" className="btn btn--ghost btn--sm" onClick={onExit}>
            换一道题
          </button>
          {result ? (
            <button type="button" className="btn btn--primary btn--sm" onClick={handleRetry}>
              再试一次
            </button>
          ) : null}
        </div>
      </header>

      {retestArmed ? <RetestNotice /> : null}

      <div className="practice-layout">
        <form className="practice-form" onSubmit={(event) => void handleSubmit(event)}>
          <section className="card">
            <div className="row">
              <span className="badge badge--violet">{question.question_type}</span>
              <span className="badge badge--outline">v{question.version}</span>
              {question.knowledge_point_ids.map((id) => (
                <span key={id} className="badge badge--sky">
                  {knowledgeLabel(names, id)}
                </span>
              ))}
            </div>
            <h2 className="practice-stem">
              <MathText text={question.stem} />
            </h2>

            {/* 题干提到「如图」而库里没有图时，这里出「缺图」占位：
                学生知道该配图缺失，而不是以为自己看漏了什么。 */}
            <QuestionAssets questionId={question.question_id} />

            {options.length > 0 ? (
              <div className="practice-options">
                <span className="muted">可选答案（点击选项填入对应字母）</span>
                <div className="practice-options__list">
                  {options.map((option) => {
                    const active = responseText.trim() === option.key;
                    return (
                      <button
                        key={option.key}
                        type="button"
                        className={`chip practice-option${active ? ' chip--active' : ''}`}
                        aria-pressed={active}
                        disabled={locked}
                        title={`选择 ${option.key}`}
                        onClick={() => setResponseText(option.key)}
                      >
                        <span className="practice-option__key">{option.key}</span>
                        {option.label && option.label !== option.key ? (
                          <MathText
                            className="practice-option__label"
                            text={option.label}
                          />
                        ) : null}
                      </button>
                    );
                  })}
                </div>
              </div>
            ) : null}

            <div className="field">
              <label htmlFor="practice-answer">你的答案</label>
              <textarea
                id="practice-answer"
                className="textarea"
                placeholder="写下答案（选择题可填选项字母；计算题填结果）"
                value={responseText}
                disabled={submitting || locked}
                onChange={(event) => setResponseText(event.target.value)}
              />
              {scrubbed ? (
                // 学生视图取不到 answer，本地无从比对；判分只在提交后由服务端给出。
                // 仍不给任何「对/错」文案，避免把「已脱敏」误解成「无答案」。
                <span className="field__hint">
                  取题响应已按学生视图脱敏：标准答案与判分只在提交后由服务端给出，提交前不显示。
                  {responseText.trim() === '' ? ' 需要先作答才能提交。' : ''}
                  {selfCorrect === null ? ' 若服务端无法自动判分，可在右侧选择自评（可选）。' : ''}
                </span>
              ) : judged.gradable ? (
                // B2：提交前**不**回显判分，也不回显标准答案（``judged.expected``）。
                // 边答边看到「与标准答案一致 / 不一致」会让作答变成试错，
                // 证据（尤其是 E1 独立作答）当场失真。判分统一在提交后展示。
                // 这句提示**恒定渲染**（不随输入框空/非空切换），否则「有没有作答」
                // 会决定 DOM 里有没有这句话，等于又开了一个可探测的侧信道。
                <span className="field__hint">
                  提交后才会显示判分与证据分类；提交前不显示标准答案。
                  {responseText.trim() === '' ? ' 需要先作答才能提交。' : ''}
                </span>
              ) : (
                <span className="field__hint">
                  该题没有可自动比对的标准答案，请在右侧「自评」里选择本次是否答对。
                </span>
              )}
            </div>

            {!judged.gradable ? (
              <fieldset className="practice-fieldset">
                <legend>{scrubbed ? '自评（服务端无法自动判分时）' : '自评（无标准答案的题）'}</legend>
                <label className="checkbox">
                  <input
                    type="radio"
                    name="self-correct"
                    checked={selfCorrect === 'yes'}
                    disabled={locked}
                    onChange={() => setSelfCorrect('yes')}
                  />
                  我答对了
                </label>
                <label className="checkbox">
                  <input
                    type="radio"
                    name="self-correct"
                    checked={selfCorrect === 'no'}
                    disabled={locked}
                    onChange={() => setSelfCorrect('no')}
                  />
                  我答错了
                </label>
              </fieldset>
            ) : null}
          </section>

          <section className="card">
            <h2 className="card__title">证据与提示</h2>
            <p className="card__subtitle">
              证据类型不再手选：到期复习记 E4（延迟复测），新题 / 随机记 E1（独立作答），
              提示等级固定 L0；勾选「看过解析」仍按后端硬规则改记 E3。
            </p>

            <div className="grid-2">
              <div className="field">
                <span className="stat__label">提示等级（固定）</span>
                <span className="badge badge--outline">{hintLabel(FIXED_HINT_LEVEL)}</span>
              </div>

              <div className="field">
                <span className="stat__label">证据类型（自动判定）</span>
                <span className="badge badge--violet">
                  {evidenceType} · {evidenceLabel(evidenceType)}
                </span>
                <span className="field__hint">
                  {viewedSolution
                    ? '已勾选「看过解析」：按硬规则记为 E3，不算独立掌握。'
                    : source === 'review'
                      ? '来自到期复习：记为 E4（延迟复测）。'
                      : '新题 / 随机：记为 E1（独立作答）。'}
                </span>
              </div>
            </div>

            <label className="checkbox practice-solution-check">
              <input
                type="checkbox"
                checked={viewedSolution}
                disabled={locked}
                onChange={(event) => setViewedSolution(event.target.checked)}
              />
              作答前看过解析 / 完整解答
            </label>

            {/*
              这里**不能**用「答对了就隐藏」来判断是否显示：输入框随对错忽隐忽现，
              等于把 `judged.correct` 投影到 DOM，用户在提交前就能逐键探测自己是否答对。
              所以它恒显示，内容只在答错时随 payload 提交（见 handleSubmit 的 error_type）。
            */}
            <div className="field">
              <label htmlFor="practice-error">错误类型（可选，答错时填写）</label>
              <input
                id="practice-error"
                className="input"
                placeholder="例如：符号错误 / 概念混淆 / 计算失误"
                value={errorType}
                maxLength={64}
                disabled={submitting || locked}
                onChange={(event) => setErrorType(event.target.value)}
              />
            </div>

            <button
              type="submit"
              className="btn btn--primary btn--block"
              disabled={!canSubmit || locked}
            >
              {submitting
                ? '提交中…'
                : offlineSynced
                  ? '已同步到服务端'
                  : offlineSaved
                    ? '已离线保存'
                    : result !== null
                      ? '已提交'
                      : '提交作答'}
            </button>
          </section>
        </form>

        <aside className="practice-aside">
          {offlineSaved !== null ? (
            <section className="card practice-result practice-result--offline">
              <div className="row row--between">
                <h2 className="card__title">
                  {offlineSynced ? '已同步到服务端' : '已离线保存'}
                </h2>
                <span className={`badge ${offlineSynced ? 'badge--emerald' : 'badge--amber'}`}>
                  {offlineSynced ? '已同步' : '待同步'}
                </span>
              </div>
              <p className="practice-offline-note">
                {offlineSynced ? (
                  <>
                    这条作答已由离线队列重放成功（<code>POST /attempts</code>）。幂等键
                    <code> client_attempt_id</code> 未变，因此只入账一次，权重与五级状态可在题库 / 报告中查看。
                  </>
                ) : (
                  <>
                    这条作答已存入本机 IndexedDB 队列，联网后会自动重放 <code>POST /attempts</code>；
                    幂等键 <code>client_attempt_id</code> 已固定，重放只会入账一次。
                  </>
                )}
              </p>

              <dl className="practice-facts">
                <div>
                  <dt>{offlineSaved.verdict ? '判分（本地）' : '判分'}</dt>
                  <dd>
                    {offlineSaved.verdict
                      ? offlineSaved.verdict.correct
                        ? '答对'
                        : '答错'
                      : offlineSynced
                        ? '已由服务端判分（见题库 / 报告）'
                        : '待服务端判分'}
                  </dd>
                </div>
                <div>
                  <dt>证据分类</dt>
                  <dd>
                    <span
                      className={`badge badge--sm ${
                        (offlineSaved.verdict?.evidenceClass === 'independent' ||
                          (!offlineSaved.verdict && offlineIndependent))
                          ? 'badge--emerald'
                          : 'badge--amber'
                      }`}
                    >
                      {offlineSaved.verdict
                        ? offlineSaved.verdict.classBadge
                        : offlineIndependent
                          ? '独立证据'
                          : '辅助证据'}
                    </span>{' '}
                    {offlineSaved.verdict
                      ? offlineSaved.verdict.classLabel
                      : `${offlineSaved.evidenceType} · ${evidenceLabel(offlineSaved.evidenceType)}`}
                  </dd>
                </div>
                <div>
                  <dt>计入独立掌握</dt>
                  <dd>
                    {offlineSaved.verdict
                      ? offlineSaved.verdict.evidenceClass === 'independent'
                        ? '是'
                        : '否'
                      : offlineIndependent
                        ? '是（以服务端入账为准）'
                        : '否（以服务端入账为准）'}
                  </dd>
                </div>
              </dl>
              <p className="practice-verdict-note">
                {offlineSaved.verdict
                  ? `${offlineSaved.verdict.note}（本地判分；服务端重放后以入账结果为准。）`
                  : '学生视图没有标准答案，判分与证据分类以服务端重放结果为准；这条作答不会因为离线而丢失。'}
              </p>
              <p className="practice-attempt-id mono">
                client_attempt_id: {offlineSaved.clientAttemptId}
              </p>
              <p className="muted practice-offline-card__meta">
                当前待同步 {pendingCount} 条 · 保存于{' '}
                {new Date(offlineSaved.savedAt).toLocaleTimeString('zh-CN', {
                  hour12: false,
                  hour: '2-digit',
                  minute: '2-digit',
                })}
              </p>
              {offlineSynced ? null : (
                <div className="row practice-offline-card__actions">
                  <button
                    type="button"
                    className="btn btn--ghost btn--sm"
                    onClick={() => void handleDiscardOffline()}
                  >
                    撤销这条离线记录
                  </button>
                  <span className="muted">
                    若原请求其实已到达后端，撤销后重新提交会产生重复证据。
                  </span>
                </div>
              )}
            </section>
          ) : result !== null ? (
            result.kind === 'legacy' ? (
              <AttemptResult
                attempt={result.attempt}
                selfAssessed={!judged.gradable}
                unscrubbedBackend={result.unscrubbedBackend}
                kpIds={kpIds}
                beforeMap={beforeMap}
                afterMap={afterMap}
                statesLoading={statesState.loading}
                statesError={statesState.error}
                onRetryStates={statesState.reload}
                names={names}
              />
            ) : (
              <GradedAttemptResult
                answer={result.answer}
                selfReported={result.selfReported}
                viewedSolutionBeforeAnswer={result.viewedSolutionBeforeAnswer}
                kpIds={kpIds}
                beforeMap={beforeMap}
                afterMap={afterMap}
                statesLoading={statesState.loading}
                statesError={statesState.error}
                onRetryStates={statesState.reload}
                names={names}
              />
            )
          ) : submitError !== null ? (
            <SubmitFailureCard message={submitError} />
          ) : (
            <section className="card">
              <h2 className="card__title">提交后会发生什么</h2>
              <ul className="practice-tips">
                <li>
                  <code>POST /attempts</code> 写入一条证据，返回 <code>evidence_weight</code> 与
                  <code> weight_source</code>。
                </li>
                <li>随后刷新该知识点的五级状态（Beta 后验的读时派升值）。</li>
                <li>
                  <code>client_attempt_id</code> 保证同一作答只入账一次；重复提交返回原事件。
                </li>
                <li>
                  断网 / 超时会把作答存进本机队列（IndexedDB），联网后自动重放，不丢作答。
                </li>
              </ul>
              <div className="practice-photo-footer">
                <PhotoCapture label="拍照上传纸质题" />
              </div>
            </section>
          )}
        </aside>
      </div>
    </>
  );
}

// ----------------------------------------------------------------- 结果展示

interface AttemptResultProps {
  attempt: AttemptEvent;
  /** 题目不可自动判分（无 ``answer`` / 带 rubric）时，这一票是用户自评的。 */
  selfAssessed: boolean;
  /** 取题响应仍带标准答案（旧后端未按学生视图脱敏）时为 true。 */
  unscrubbedBackend?: boolean;
  kpIds: readonly string[];
  beforeMap: ReadonlyMap<string, KnowledgeState>;
  afterMap: ReadonlyMap<string, KnowledgeState>;
  statesLoading: boolean;
  statesError: ApiError | null;
  onRetryStates: () => void;
  names: ReadonlyMap<string, string>;
}

export function AttemptResult({
  attempt,
  selfAssessed,
  unscrubbedBackend = false,
  kpIds,
  beforeMap,
  afterMap,
  statesLoading,
  statesError,
  onRetryStates,
  names,
}: AttemptResultProps): ReactElement {
  // 判分与证据分类分开呈现：答对 ≠ 独立掌握，看过解析之后答对是「辅助证据」。
  const verdict = describeVerdict({
    isCorrect: attempt.is_correct,
    evidenceType: attempt.evidence_type,
    viewedSolutionBeforeAnswer: attempt.viewed_solution_before_answer,
  });

  return (
    <>
      <section className={`card practice-result${attempt.is_correct ? ' practice-result--ok' : ' practice-result--bad'}`}>
        <div className="row row--between">
          <h2 className="card__title">本次作答已入账</h2>
          <span className={`badge ${attempt.is_correct ? 'badge--emerald' : 'badge--amber'}`}>
            {attempt.is_correct ? '判定：答对' : '判定：答错'}
            {selfAssessed ? '（自评）' : '（本地判分）'}
          </span>
          {attempt.is_retest ? (
            <span className="badge badge--sm badge--outline" title="同题重答，按复测降权记账">
              复测（降权）
            </span>
          ) : null}
        </div>
        {unscrubbedBackend ? (
          <p className="practice-verdict-note" role="status">
            <span className="badge badge--amber badge--sm">旧后端</span>{' '}
            <strong>后端为旧版本，未按学生视图脱敏；判分在本地完成。</strong>{' '}
            这条判分来自前端对标准答案的比对，不是服务端判分；升级后端后会自动改走服务端判分。
          </p>
        ) : null}
        <p className="practice-verdict-note">
          这一票是{selfAssessed ? '你自己给的' : '练习页用题目答案在本地比对的'}，后端只按它记账、
          不做二次判分；这条旧路径的判分只能由前端完成。</p>

        <div className="practice-weight">
          <span className="stat__label">evidence_weight</span>
          <span className="practice-weight__value">{attempt.evidence_weight.toFixed(3)}</span>
          <span className="muted">{weightSourceLabel(attempt.weight_source)}</span>
        </div>

        <dl className="practice-facts">
          <div>
            <dt>证据分类</dt>
            <dd>
              <span
                className={`badge badge--sm ${verdict.evidenceClass === 'independent' ? 'badge--emerald' : 'badge--amber'}`}
              >
                {verdict.classBadge}
              </span>{' '}
              {verdict.classLabel}
            </dd>
          </div>
          <div>
            <dt>提示等级</dt>
            <dd>{hintLabel(attempt.hint_level_used)}</dd>
          </div>
          <div>
            <dt>看过解析</dt>
            <dd>{attempt.viewed_solution_before_answer ? '是' : '否'}</dd>
          </div>
          <div>
            <dt>计入独立掌握</dt>
            <dd>{verdict.evidenceClass === 'independent' ? '是' : '否'}</dd>
          </div>
          <div>
            <dt>幂等命中</dt>
            <dd>{attempt.metadata.from_cache === true ? '是（原事件）' : '否（新事件）'}</dd>
          </div>
          <div>
            <dt>耗时</dt>
            <dd>{formatDurationMs(attempt.duration_ms)}</dd>
          </div>
        </dl>

        <p className="practice-verdict-note">{verdict.note}</p>

        <p className="practice-attempt-id mono">attempt_id: {attempt.attempt_id}</p>
      </section>

      <KnowledgeStateChanges
        kpIds={kpIds}
        beforeMap={beforeMap}
        afterMap={afterMap}
        statesLoading={statesLoading}
        statesError={statesError}
        onRetryStates={onRetryStates}
        names={names}
      />
    </>
  );
}

interface KnowledgeStateChangesProps {
  kpIds: readonly string[];
  beforeMap: ReadonlyMap<string, KnowledgeState>;
  afterMap: ReadonlyMap<string, KnowledgeState>;
  statesLoading: boolean;
  statesError: ApiError | null;
  onRetryStates: () => void;
  names: ReadonlyMap<string, string>;
}

/** 作答后的五级状态变化：旧路径与服务端判分路径共用，避免两套文案各说各话。 */
export function KnowledgeStateChanges({
  kpIds,
  beforeMap,
  afterMap,
  statesLoading,
  statesError,
  onRetryStates,
  names,
}: KnowledgeStateChangesProps): ReactElement {
  return (
    <section className="card">
      <h2 className="card__title">掌握状态变化</h2>
      {statesLoading ? <LoadingBlock label="正在刷新五级状态…" /> : null}
      {!statesLoading && statesError ? (
        <ErrorState
          error={statesError}
          title="状态刷新失败"
          onRetry={onRetryStates}
          hint="作答已经入账；状态接口失败不影响证据。"
        />
      ) : null}

      {!statesLoading && !statesError && kpIds.length === 0 ? (
        <p className="muted">该题没有关联知识点，因此没有状态变化。</p>
      ) : null}

      {!statesLoading && !statesError && kpIds.length > 0 ? (
        <ul className="practice-states">
          {kpIds.map((id) => {
            const before = beforeMap.get(id);
            const after = afterMap.get(id);
            const delta = masteryDelta(before?.mastery_level, after?.mastery_level);
            const probDelta =
              before && after ? after.mastery_prob - before.mastery_prob : null;
            return (
              <li key={id} className="practice-state">
                <div className="spread">
                  <span className="practice-state__name">{knowledgeLabel(names, id)}</span>
                  <span className="practice-state__flow">
                    {before ? <MasteryBadge level={before.mastery_level} size="sm" /> : <span className="badge badge--outline badge--sm">首次</span>}
                    <span aria-hidden="true">→</span>
                    {after ? (
                      <MasteryBadge level={after.mastery_level} size="sm" />
                    ) : (
                      <span className="badge badge--outline badge--sm">无状态</span>
                    )}
                    {delta !== 0 && after ? (
                      <span className={`badge badge--sm ${delta > 0 ? 'badge--emerald' : 'badge--amber'}`}>
                        {delta > 0 ? '升级' : '降级'}
                      </span>
                    ) : null}
                  </span>
                </div>
                {after ? <MasteryBar probability={after.mastery_prob} /> : null}
                <div className="spread practice-state__meta">
                  <span>
                    {after
                      ? `后验 ${(after.mastery_prob * 100).toFixed(1)}% · 独立证据 ${after.independent_sample_count} 条`
                      : '状态暂不可用'}
                    {after?.provisional ? ' · 待复测确认' : ''}
                  </span>
                  {probDelta !== null ? (
                    <span className={probDelta >= 0 ? 'delta-up' : 'delta-down'}>
                      {probDelta >= 0 ? '+' : ''}
                      {(probDelta * 100).toFixed(1)} 个百分点
                    </span>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      ) : null}

      <p className="practice-note">
        五级状态由后端 <code>mastery_mapping</code> 按确定性阈值产出；前端只展示，不重算。
        若状态没有变化，说明本次证据还不足以跨过阈值（例如提示后作答只记 E3）。
      </p>
    </section>
  );
}

/** 判分来源的后端枚举值 → 中文；未识别的值原样展示，不猜。 */
function gradingSourceLabel(source: string): string {
  const labels: Record<string, string> = {
    server: '服务端判分',
    server_grading: '服务端判分',
    self_report: '用户自评（低权重）',
    pending_review: '待审核',
  };
  return labels[source] ?? source;
}

interface GradedAttemptResultProps {
  answer: AttemptAnswer;
  selfReported: boolean;
  viewedSolutionBeforeAnswer: boolean;
  kpIds: readonly string[];
  beforeMap: ReadonlyMap<string, KnowledgeState>;
  afterMap: ReadonlyMap<string, KnowledgeState>;
  statesLoading: boolean;
  statesError: ApiError | null;
  onRetryStates: () => void;
  names: ReadonlyMap<string, string>;
}

/**
 * 服务端判分路径的结果卡：三态必须分开呈现。
 *
 * - ``recorded``：给判分、证据分类与「是否独立」；独立与否以 ``answer.independent``
 *   为准（``describeVerdict`` 只提供文案），因为「看过解析 ⇒ 非独立」是后端硬规则；
 * - ``pending_review``：只说待审核、未写入证据，**不显示对错**（``is_correct=null``
 *   不是答错，渲染成答错会污染掌握度）；
 * - 请求失败不在这里，由 :func:`SubmitFailureCard` 表达，避免和「真实零证据」混淆。
 */
export function GradedAttemptResult({
  answer,
  selfReported,
  viewedSolutionBeforeAnswer,
  kpIds,
  beforeMap,
  afterMap,
  statesLoading,
  statesError,
  onRetryStates,
  names,
}: GradedAttemptResultProps): ReactElement {
  if (answer.status === 'pending_review' || answer.is_correct === null) {
    return (
      <section className="card practice-result practice-result--bad">
        <div className="row row--between">
          <h2 className="card__title">已提交，待审核</h2>
          <span className="badge badge--amber">待审核</span>
        </div>
        <p className="practice-verdict-note">
          这道题无法自动判分，本次作答已进入待审核。
          <strong>本次未写入证据</strong>，不计入掌握度，也不显示对错。
        </p>
        <dl className="practice-facts">
          <div>
            <dt>状态</dt>
            <dd>{answer.status}</dd>
          </div>
          <div>
            <dt>判分</dt>
            <dd>待审核（未判定）</dd>
          </div>
          <div>
            <dt>证据</dt>
            <dd>未写入</dd>
          </div>
        </dl>
        <p className="practice-verdict-note">
          待审核 ≠ 答错：它不会被记为错误，也不会拉低掌握度；审核结果出来前以本状态为准。
        </p>
      </section>
    );
  }

  const correct = answer.is_correct === true;
  // 后端已给 independent；看过解析时再按硬规则压一次，避免以后端漏判为由把辅助证据说成独立。
  const independent = answer.independent && !viewedSolutionBeforeAnswer;
  const verdict = answer.evidence_type
    ? describeVerdict({
        isCorrect: correct,
        evidenceType: answer.evidence_type,
        viewedSolutionBeforeAnswer,
      })
    : null;
  const classBadge = independent ? '独立证据' : '辅助证据';
  const classLabel = answer.evidence_type
    ? `${classBadge} · ${answer.evidence_type} ${evidenceLabel(answer.evidence_type)}`
    : classBadge;
  const note = independent
    ? '没有提示、没有看解析，计入独立掌握。'
    : viewedSolutionBeforeAnswer
      ? '作答前看过解析：这次答对只算辅助证据，不计入独立掌握；后端会安排变式或复测。'
      : (verdict?.note ?? '后端判定这条证据不计入独立掌握。');
  const weight =
    typeof answer.evidence_weight === 'number' ? answer.evidence_weight.toFixed(3) : null;
  const attempt = answer.attempt;

  return (
    <>
      <section
        className={`card practice-result${correct ? ' practice-result--ok' : ' practice-result--bad'}`}
      >
        <div className="row row--between">
          <h2 className="card__title">本次作答已入账</h2>
          <span className={`badge ${correct ? 'badge--emerald' : 'badge--amber'}`}>
            {correct ? '判定：答对' : '判定：答错'}
            {selfReported ? '（自评）' : '（服务端判分）'}
          </span>
          {attempt?.is_retest ? (
            <span className="badge badge--sm badge--outline" title="同题重答，按复测降权记账">
              复测（降权）
            </span>
          ) : null}
        </div>

        <div className="practice-weight">
          <span className="stat__label">evidence_weight</span>
          <span className="practice-weight__value">{weight ?? '未提供'}</span>
          <span className="muted">
            {attempt ? weightSourceLabel(attempt.weight_source) : gradingSourceLabel(answer.grading_source)}
          </span>
        </div>

        <dl className="practice-facts">
          <div>
            <dt>证据分类</dt>
            <dd>
              <span
                className={`badge badge--sm ${independent ? 'badge--emerald' : 'badge--amber'}`}
              >
                {classBadge}
              </span>{' '}
              {classLabel}
            </dd>
          </div>
          <div>
            <dt>是否独立</dt>
            <dd>{independent ? '是（计入独立掌握）' : '否（辅助证据）'}</dd>
          </div>
          <div>
            <dt>判分来源</dt>
            <dd>{gradingSourceLabel(answer.grading_source)}</dd>
          </div>
          <div>
            <dt>看过解析</dt>
            <dd>{viewedSolutionBeforeAnswer ? '是' : '否'}</dd>
          </div>
          {attempt?.hint_level_used ? (
            <div>
              <dt>提示等级</dt>
              <dd>{hintLabel(attempt.hint_level_used)}</dd>
            </div>
          ) : null}
          {attempt ? (
            <div>
              <dt>幂等命中</dt>
              <dd>{attempt.metadata.from_cache === true ? '是（原事件）' : '否（新事件）'}</dd>
            </div>
          ) : null}
          {attempt ? (
            <div>
              <dt>耗时</dt>
              <dd>{formatDurationMs(attempt.duration_ms)}</dd>
            </div>
          ) : null}
        </dl>

        <p className="practice-verdict-note">{note}</p>

        {attempt ? (
          <p className="practice-attempt-id mono">attempt_id: {attempt.attempt_id}</p>
        ) : null}
      </section>

      <KnowledgeStateChanges
        kpIds={kpIds}
        beforeMap={beforeMap}
        afterMap={afterMap}
        statesLoading={statesLoading}
        statesError={statesError}
        onRetryStates={onRetryStates}
        names={names}
      />
    </>
  );
}

/**
 * 请求失败的结果卡。
 *
 * 与「答错」严格区分：这里没有证据、没有权重、也没有分数，不能渲染成 0 分或占位符，
 * 否则用户会把「网络失败」误读成「这次答得极差」。
 */
export function SubmitFailureCard({ message }: { message: string }): ReactElement {
  return (
    <section className="card practice-result practice-result--bad" role="alert">
      <div className="row row--between">
        <h2 className="card__title">提交失败，本次作答未入账</h2>
        <span className="badge badge--amber">请求失败</span>
      </div>
      <p className="practice-verdict-note">{message}</p>
      <p className="practice-verdict-note">
        这是请求失败，不是「答错」，也没有产生分数或证据；答案仍在输入框，可直接再次提交。
      </p>
    </section>
  );
}