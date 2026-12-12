/**
 * 练习页的「看得见的保证」：提交前不漏判分 / 结果卡标明判分来源 / 复测可见。
 *
 * 这里用 SSR 渲染（``react-dom/server``）而不是浏览器 DOM：项目没有 jsdom，
 * 也不为一条测试引一套 DOM 环境。SSR 覆盖「首次渲染」这一帧——恰好是 B2 的三条
 * 风险点所在（提交前是否回显判分、结果卡措辞、复测角标）；提交后的状态流转由
 * ``submission.test.ts`` 的纯函数测试兜住。
 */
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { AttemptAnswer, AttemptEvent, Question } from '../../kernel/api/types';
import {
  AttemptResult,
  GradedAttemptResult,
  PracticeRunner,
  RetestNotice,
  SubmitFailureCard,
} from './PracticePage';

const QUESTION = {
  question_id: '11111111-1111-4111-8111-111111111111',
  version: 2,
  question_type: 'numeric',
  stem: '求 1 + 1 的值。',
  options: [],
  // 有标准答案的题：judged.gradable === true，提交前尤其不能回显它。
  answer: { value: '2' },
  solution_steps: ['1 + 1 = 2'],
  knowledge_point_ids: ['55555555-5555-4555-8555-555555555555'],
  difficulty: 0.2,
} as unknown as Question;

const ATTEMPT = {
  attempt_id: '66666666-6666-4666-8666-666666666666',
  client_attempt_id: '77777777-7777-4777-8777-777777777777',
  question_id: QUESTION.question_id,
  question_version: 2,
  evidence_type: 'E1',
  hint_level_used: 'L0',
  is_correct: true,
  is_retest: false,
  parent_attempt_id: null,
  viewed_solution_before_answer: false,
  evidence_weight: 1,
  weight_source: 'v1_prior',
  created_at: '2026-12-08T12:00:00Z',
  metadata: { knowledge_point_ids: QUESTION.knowledge_point_ids },
} as unknown as AttemptEvent;

const emptyStates = { items: [], empty: [] };
const noop = (): void => undefined;

// 学生视图用例要换一份 ``answer: {}`` 的题；用 hoisted 让 mock 工厂读到同一个引用。
// ``assets`` 用来单独验证「题干提到图、库里缺图」时作答页的占位。
const fixture = vi.hoisted(() => ({
  question: null as Question | null,
  assets: null as { items: unknown[] } | null,
}));

afterEach(() => {
  fixture.question = null;
  fixture.assets = null;
});

vi.mock('../../kernel/hooks/useAsyncData', () => {
  // 每次渲染固定三次调用：0 = 题目，1 = 知识点状态，2 = 配图（QuestionAssets）。
  const sequence = () => {
    let call = 0;
    return () =>
      call++ % 3;
  };
  const next = sequence();
  return {
    useAsyncData: () => {
      const slot = next();
      if (slot === 2) {
        return { data: fixture.assets ?? { items: [] }, loading: false, error: null, reload: noop };
      }
      const data = slot === 0 ? (fixture.question ?? QUESTION) : emptyStates;
      return { data, loading: false, error: null, reload: noop };
    },
  };
});

vi.mock('../../kernel/auth/useAuth', () => ({
  useAuth: () => ({
    currentSpaceId: '99999999-9999-4999-8999-999999999999',
    user: { user_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', display_name: '测试用户' },
    status: 'authenticated',
  }),
}));

vi.mock('../../kernel/hooks/useKnowledgeNames', () => ({
  useKnowledgeNames: () => ({ names: new Map<string, string>(), loading: false }),
  knowledgeLabel: (_names: unknown, id: string) => `知识点 ${id.slice(0, 4)}`,
}));

vi.mock('../../kernel/ui/Toast', () => ({
  useToast: () => ({ success: noop, error: noop, info: noop, warning: noop }),
}));

vi.mock('../../kernel/offline/queue', () => ({
  enqueueAttempt: vi.fn(),
  listPending: vi.fn(async () => []),
  removePending: vi.fn(),
}));

vi.mock('./offline', () => ({
  describeQueueError: () => '队列错误',
  enqueueReplayableAttempt: vi.fn(),
  isAttemptAnswer: (value: unknown) =>
    typeof (value as { status?: unknown } | null)?.status === 'string',
  isGradedPayload: (value: unknown) => 'submitted_answer' in (value as object),
  shouldQueueOffline: () => false,
  submitAttemptCompat: vi.fn(),
  useOfflineSync: () => ({
    online: true,
    pending: 0,
    blocked: 0,
    supported: true,
    syncing: false,
    lastSyncedAt: null,
    lastError: null,
    syncNow: noop,
  }),
}));

vi.mock('./api', () => ({
  getPracticeQuestion: vi.fn(async () => QUESTION),
  listStatesFor: vi.fn(async () => emptyStates),
  getDueReviews: vi.fn(async () => []),
  getNextSelection: vi.fn(async () => ({ items: [] })),
  listPracticeQuestions: vi.fn(async () => ({ items: [] })),
  listQuestionsForKnowledgePoint: vi.fn(async () => ({ items: [] })),
  newClientAttemptId: () => 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
  readDueReview: () => null,
  readSelectedQuestions: () => [],
  submitAttempt: vi.fn(),
  submitGradedAttempt: vi.fn(),
}));

function renderRunner(): string {
  return renderToStaticMarkup(
    <PracticeRunner questionId={QUESTION.question_id} source={null} onExit={noop} pendingCount={0} />,
  );
}

function renderResult(
  overrides: Partial<AttemptEvent> & { selfAssessed?: boolean; unscrubbedBackend?: boolean } = {},
): string {
  const { selfAssessed = false, unscrubbedBackend = false, ...attemptOverrides } = overrides;
  return renderToStaticMarkup(
    <AttemptResult
      attempt={{ ...ATTEMPT, ...attemptOverrides } as AttemptEvent}
      selfAssessed={selfAssessed}
      unscrubbedBackend={unscrubbedBackend}
      kpIds={QUESTION.knowledge_point_ids}
      beforeMap={new Map()}
      afterMap={new Map()}
      statesLoading={false}
      statesError={null}
      onRetryStates={noop}
      names={new Map()}
    />,
  );
}

const GRADED = {
  status: 'recorded',
  grading_source: 'server',
  question_id: QUESTION.question_id,
  question_version: 2,
  is_correct: true,
  evidence_type: 'E1',
  evidence_weight: 1,
  independent: true,
  task_id: null,
  tutor_session_id: null,
  attempt: ATTEMPT,
  knowledge_state_changes: [],
  metadata: { knowledge_point_ids: QUESTION.knowledge_point_ids },
} as unknown as AttemptAnswer;

function renderGraded(
  overrides: Partial<AttemptAnswer> = {},
  options: { selfReported?: boolean; viewedSolutionBeforeAnswer?: boolean } = {},
): string {
  return renderToStaticMarkup(
    <GradedAttemptResult
      answer={{ ...GRADED, ...overrides }}
      selfReported={options.selfReported ?? false}
      viewedSolutionBeforeAnswer={options.viewedSolutionBeforeAnswer ?? false}
      kpIds={QUESTION.knowledge_point_ids}
      beforeMap={new Map()}
      afterMap={new Map()}
      statesLoading={false}
      statesError={null}
      onRetryStates={noop}
      names={new Map()}
    />,
  );
}

describe('PracticeRunner：提交前的界面不能泄题', () => {
  it('渲染题目；提交前的「不显示标准答案」声明恒在，空输入时额外提示要先作答', () => {
    const html = renderRunner();
    expect(html).toContain('求 1 + 1 的值。');
    // 声明必须恒定渲染：若它只在「已输入」时出现，DOM 里有没有这句话就成了侧信道；
    // 而且 SSR 首帧（空输入）根本走不到，测试也就看不住「提前回显判分」的回归。
    expect(html).toContain('提交后才会显示判分与证据分类；提交前不显示标准答案。');
    expect(html).toContain('需要先作答才能提交。');
  });

  it('有标准答案也不回显答案/解析/判分', () => {
    const html = renderRunner();
    // 这三样任一出现，作答就变成试错，E1 当场失真。
    expect(html).not.toContain('>2<');
    expect(html).not.toContain('1 + 1 = 2');
    expect(html).not.toContain('判定：');
    expect(html).not.toContain('判定：答对');
    expect(html).not.toContain('判定：答错');
    // 也不许出现「与标准答案一致」这类即时反馈文案。
    expect(html).not.toContain('标准答案一致');
  });

  it('可自动判分的题不出现「自评」，但错误类型输入始终在（答错才提交）', () => {
    const html = renderRunner();
    expect(html).not.toContain('自评（无标准答案的题）');
    // 错误类型输入框必须存在：如果只在「判分=错」时才渲染，它本身就是对错预言机。
    expect(html).toContain('错误类型（可选，答错时填写）');
    expect(html).toContain('id="practice-error"');
  });

  it('学生视图（answer={}）不显示标准答案，判分推迟到提交后', () => {
    fixture.question = { ...QUESTION, answer: {} } as Question;
    const html = renderRunner();
    // 取题响应已脱敏：页面不该有任何本地答案/解析可回显。
    expect(html).not.toContain('1 + 1 = 2');
    expect(html).toContain('取题响应已按学生视图脱敏');
    expect(html).toContain('自评（服务端无法自动判分时）');
    expect(html).toContain('可在右侧选择自评（可选）');
    expect(html).not.toContain('判定：答对');
    expect(html).not.toContain('判定：答错');
  });

  it('题干提到配图但库里缺图：作答页直接显示「缺图」占位，不静默留白', () => {
    fixture.assets = {
      items: [
        {
          id: 'cccccccc-cccc-4ccc-8ccc-cccccccccccc',
          question_id: QUESTION.question_id,
          asset_kind: 'image',
          status: 'missing',
          role: 'needs_asset',
          url: null,
          page_index: null,
          created_at: '2026-12-12T00:00:00Z',
        },
      ],
    };
    const html = renderRunner();
    expect(html).toContain('缺图');
    expect(html).toContain('该题声明需要配图');
    // 缺图也要能正常作答：题干与输入框不能被占位挤掉。
    expect(html).toContain('求 1 + 1 的值。');
  });
});

describe('AttemptResult：判分来源与复测必须写在脸上', () => {
  it('可自动判分的题标「本地判分」，并说明后端不做二次判分', () => {
    const html = renderResult();
    expect(html).toContain('判定：答对');
    expect(html).toContain('（本地判分）');
    expect(html).toContain('后端只按它记账');
  });

  it('用户自评的题标「自评」', () => {
    const html = renderResult({ selfAssessed: true });
    expect(html).toContain('（自评）');
    expect(html).not.toContain('（本地判分）');
  });

  it('复测入账显示「复测（降权）」，首次作答不显示', () => {
    expect(renderResult()).not.toContain('复测（降权）');
    const retest = renderResult({ is_retest: true });
    expect(retest).toContain('复测（降权）');
  });
});

describe('复测横幅：只有「点过再试一次」才出现，且不许承诺「不计入」', () => {
  it('首帧（刚打开题、没点重试）不出现复测横幅', () => {
    // 回归点：曾把「提交成功」直接当成复测态，于是第一次答完就自称复测，
    // 与同屏结果卡的「独立证据 / 计入独立掌握：是」互相打脸。
    expect(renderRunner()).not.toContain('这是同一道题的复测');
  });

  it('文案说「降权但仍计入」，不说「不会被当成独立证据」', () => {
    const html = renderToStaticMarkup(<RetestNotice />);
    expect(html).toContain('这是同一道题的复测');
    expect(html).toContain('降权不等于不计入');
    expect(html).toContain('仍会作为一条作答进入掌握度统计');
    // 后端按事件条数计 n_ind（contracts/evidence.py:65-66、estimator.py:252-253），
    // 复测只降权 0.10 —— 承诺「不计入」就是过度承诺。
    expect(html).not.toContain('不会被当成');
    expect(html).not.toContain('不计入独立');
  });
});

describe('旧后端未脱敏：结果卡必须把判分来源说破', () => {
  it('answer 仍有内容时显示「未按学生视图脱敏；判分在本地完成」', () => {
    expect(renderResult()).not.toContain('后端为旧版本');
    expect(renderResult({ unscrubbedBackend: true })).toContain(
      '后端为旧版本，未按学生视图脱敏；判分在本地完成',
    );
  });
});

describe('GradedAttemptResult：服务端判分的三态', () => {
  it('recorded 且答对：显示判分 + 独立证据 + 计入独立掌握', () => {
    const html = renderGraded();
    expect(html).toContain('本次作答已入账');
    expect(html).toContain('判定：答对');
    expect(html).toContain('（服务端判分）');
    expect(html).toContain('独立证据');
    expect(html).toContain('是（计入独立掌握）');
  });

  it('recorded 但后端 independent=false：以后端为准显示辅助证据', () => {
    const html = renderGraded({ independent: false });
    expect(html).toContain('辅助证据');
    expect(html).toContain('否（辅助证据）');
  });

  it('看过解析后答对：即使后端误给 independent=true，也只显示辅助证据', () => {
    const html = renderGraded({}, { viewedSolutionBeforeAnswer: true });
    expect(html).toContain('辅助证据');
    expect(html).toContain('不计入独立掌握');
    expect(html).not.toContain('是（计入独立掌握）');
  });

  it('pending_review：显示待审核 / 未写入证据，且不显示对错', () => {
    const html = renderGraded({
      status: 'pending_review',
      is_correct: null,
      evidence_type: null,
      evidence_weight: null,
      independent: false,
      attempt: null,
    });
    expect(html).toContain('已提交，待审核');
    expect(html).toContain('待审核');
    expect(html).toContain('未写入证据');
    expect(html).toContain('不计入掌握度');
    // 不显示任何「判定：答对/答错」，避免把「未判」伪造成「答错」。
    expect(html).not.toContain('判定：');
    expect(html).not.toContain('本次作答已入账');
  });
});

describe('SubmitFailureCard：请求失败是错误态，不是 0 分 / 空证据', () => {
  it('显示失败原因与「未入账」，不渲染分数占位符', () => {
    const html = renderToStaticMarkup(<SubmitFailureCard message="上游服务暂时不可用" />);
    expect(html).toContain('提交失败，本次作答未入账');
    expect(html).toContain('上游服务暂时不可用');
    expect(html).toContain('这是请求失败，不是「答错」');
    expect(html).not.toContain('0.000');
    expect(html).not.toContain('evidence_weight');
    expect(html).not.toContain('判定：');
    expect(html).not.toContain('—');
  });
});