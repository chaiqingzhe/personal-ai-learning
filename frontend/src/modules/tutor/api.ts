/**
 * tutor 模块的数据获取（后端挂载在 ``/api/v1/tutor``）。
 *
 * 字段与 ``backend/app/modules/tutor/schemas.py`` 逐字一致，只声明前端真正消费的字段。
 * 刻意不 import ``modules/questions/api``：feature 模块之间不互相依赖，只依赖 kernel。
 */
import { api } from '../../kernel/api/client';
import type { QuestionList } from '../../kernel/api/types';

const TUTOR_PATH = '/tutor';

/** 提示阶梯等级。L0 是强制起点，L4 只在 space 配置 ``max_hint_level>=4`` 时可用。 */
export type TutorHintLevel = 'L0' | 'L1' | 'L2' | 'L3' | 'L4';

/** ``SessionMaterial``：材料定位（后端 ``schemas.SessionMaterial``）。 */
export interface SessionMaterial {
  title: string;
  locator?: string | null;
  resource_id?: string | null;
  href?: string | null;
}

/** ``SessionResponse`` */
export interface TutorSession {
  session_id: string;
  space_id: string;
  user_id: string;
  question_id: string | null;
  policy: string;
  solution_view: string;
  max_hint_level: number;
  current_hint_level: string;
  paused: boolean;
  status: string;
  no_progress_streak: number;
  hint_offered: boolean;
  hint_declined: boolean;
  auto_hint: boolean;
  viewed_solution_before_answer: boolean;
  force_e3: boolean;
  max_hint_level_used: string;
  /** E3 复测任务还没建成（planning 不可用），下个回合会重试。N1 */
  retest_pending: boolean;
  /** 为什么开这次会话（课程节点 / 薄弱点 / 题库自选）。自由提问为 null。 */
  selection_reason: string | null;
  /** Z5：question_hint=按题提示；micro_lesson=节点微课；free=自由提问。 */
  content_kind: 'question_hint' | 'micro_lesson' | 'free';
  /** 材料定位：这是哪份材料、在哪一处。旧会话与自由提问为 null。 */
  material: SessionMaterial | null;
  /** 会话挂载的知识节点（从课程节点进来时才有）。 */
  node_id: string | null;
  created_at: string | null;
  updated_at: string | null;
}

/** ``ProgressSchema``（每次回合返回的确定性判定） */
export interface TutorProgressVerdict {
  no_progress: boolean;
  reasons: string[];
  streak: number;
  escalated: boolean;
}

/** ``TurnResponse`` */
export interface TutorTurn {
  session_id: string;
  turn_id: string | null;
  reply: string;
  reply_source: string;
  hint_level: string;
  previous_hint_level: string;
  progress: TutorProgressVerdict;
  upgrade_offered: boolean;
  offered_level: string | null;
  evidence_type: string;
  e3_required: boolean;
  degraded: boolean;
  paused: boolean;
  force_e3: boolean;
}

/** ``ProgressResponse`` */
export interface TutorProgress {
  session_id: string;
  current_hint_level: string;
  no_progress_streak: number;
  total_no_progress_events: number;
  last_reason: string | null;
  paused: boolean;
  status: string;
}

/** ``SolutionResponse`` */
export interface TutorSolution {
  session_id: string;
  question_id: string | null;
  available: boolean;
  solution: string | null;
  solution_view: string;
  evidence_type: string;
  e3_required: boolean;
  retest_triggered: boolean;
  retest_reason: string | null;
}

/** ``RubricResponse`` */
export interface TutorRubric {
  session_id: string;
  root_cause_match: boolean;
  path_coherent: boolean;
  confidence: number;
  satisfied: boolean;
  degraded: boolean;
  hint_level: string;
  previous_hint_level: string;
  downgraded: boolean;
}

/**
 * ``TurnRequest``。除 ``message`` 外全部可选：
 * ``error_type`` / ``step_records`` / ``duration_ms`` / ``expected_duration_ms``
 * 参与三条「无进展」确定性判据，``submitted`` 缺省时由后端按前两者推断。
 */
export interface TutorTurnPayload {
  message: string;
  error_type?: string | null;
  step_records?: Array<Record<string, unknown>> | null;
  duration_ms?: number | null;
  expected_duration_ms?: number | null;
  submitted?: boolean | null;
}

/** ``GET /questions/``（后端路由带尾斜杠，避免一次 307）。
 *
 * ``view: 'student'`` 不能省：后端列表接口默认 ``view=default``，会把
 * ``answer`` / ``solution_steps`` 一并回给浏览器——导师选题页只需要题干，
 * 学生手上不该出现标准答案（否则提示阶梯 L0–L4 直接失效）。
 */
export function listTutorQuestions(limit = 20): Promise<QuestionList> {
  return api.get<QuestionList>('/questions/', {
    query: { limit, offset: 0, view: 'student' },
  });
}

/** ``POST /tutor/sessions`` 的可选背景：为什么开这次会话、材料在哪、挂在哪个节点。 */
export interface CreateSessionOptions {
  selectionReason?: string | null;
  material?: SessionMaterial | null;
  /** 从课程节点进来时带上，后端校验节点在该空间可见。 */
  nodeId?: string | null;
}

/**
 * ``POST /tutor/sessions``——``question_id`` 为空 = 自由提问（不绑题目）。
 * 后端对它做可见性校验，不存在时返回 ``question_not_found``。
 */
export function createTutorSession(
  questionId: string | null = null,
  options: CreateSessionOptions = {},
): Promise<TutorSession> {
  const body: Record<string, unknown> = { question_id: questionId };
  const reason = options.selectionReason?.trim();
  if (reason) body.selection_reason = reason;
  if (options.material) body.material = options.material;
  const nodeId = options.nodeId?.trim();
  if (nodeId) body.node_id = nodeId;
  return api.post<TutorSession>(`${TUTOR_PATH}/sessions`, body);
}

/** ``GET /tutor/sessions/{id}`` */
export function getTutorSession(sessionId: string): Promise<TutorSession> {
  return api.get<TutorSession>(`${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}`);
}

/** ``TurnRecord``：一个已落库的回合（刷新后恢复对话用）。 */
export interface TutorTurnRecord {
  turn_id: string;
  turn_index: number;
  role: string;
  content: string;
  hint_level: string | null;
  degraded: boolean;
  created_at: string | null;
}

/** ``TurnsResponse`` */
export interface TutorTurns {
  session_id: string;
  items: TutorTurnRecord[];
  total: number;
}

/**
 * ``GET /tutor/sessions/{id}/turns``——按 ``turn_index`` 升序返回已落库回合。
 *
 * ``after`` 只取比它新的尾巴；刷新恢复时传 ``null`` 拉全量。
 * 后端按 space + user 双重过滤：别人的会话一律 404。
 */
export function listTutorTurns(sessionId: string, after?: number | null): Promise<TutorTurns> {
  return api.get<TutorTurns>(`${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}/turns`, {
    query: after === null || after === undefined ? undefined : { after },
  });
}

/** ``POST /tutor/sessions/{id}/turn`` */
export function sendTutorTurn(sessionId: string, payload: TutorTurnPayload): Promise<TutorTurn> {
  return api.post<TutorTurn>(
    `${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}/turn`,
    payload,
  );
}

/**
 * ``POST /tutor/sessions/{id}/hint/accept``——body 可空。
 * 只有升到 L4 需要显式 ``target_level``；其余传 ``{}`` 让后端按下一级处理。
 */
export function acceptTutorHint(
  sessionId: string,
  targetLevel?: string | null,
): Promise<TutorTurn> {
  const body = targetLevel ? { target_level: targetLevel } : {};
  return api.post<TutorTurn>(
    `${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}/hint/accept`,
    body,
  );
}

/** ``POST /tutor/sessions/{id}/hint/decline``——拒绝后同一题不再自动询问。 */
export function declineTutorHint(sessionId: string): Promise<TutorSession> {
  return api.post<TutorSession>(
    `${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}/hint/decline`,
  );
}

/** ``POST /tutor/sessions/{id}/pause``——``paused`` 缺省为 true（关闭自动干预）。 */
export function pauseTutorSession(sessionId: string, paused: boolean): Promise<TutorSession> {
  return api.post<TutorSession>(
    `${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}/pause`,
    { paused },
  );
}

/**
 * ``POST /tutor/sessions/{id}/solution``——按 ``solution_view`` 校验；
 * 不满足条件时返回 403 ``solution_not_available``（details 里有 reason）；
 * 会话已关闭 409 ``session_closed``；没有可看的解析 409 ``solution_unavailable``
 * （此时后端不记「看过答案」）；题库读不到 503 ``question_unavailable``。
 */
export function viewTutorSolution(sessionId: string): Promise<TutorSolution> {
  return api.post<TutorSolution>(
    `${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}/solution`,
  );
}

/** ``GET /tutor/sessions/{id}/progress`` */
export function getTutorProgress(sessionId: string): Promise<TutorProgress> {
  return api.get<TutorProgress>(
    `${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}/progress`,
  );
}

/** ``POST /tutor/sessions/{id}/rubric`` */
export function submitTutorRubric(
  sessionId: string,
  selfExplanation: string,
): Promise<TutorRubric> {
  return api.post<TutorRubric>(
    `${TUTOR_PATH}/sessions/${encodeURIComponent(sessionId)}/rubric`,
    { self_explanation: selfExplanation },
  );
}