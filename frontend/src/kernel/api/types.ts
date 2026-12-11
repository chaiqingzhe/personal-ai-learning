/**
 * 后端 DTO 的 TypeScript 投影。
 *
 * 原则：
 * 1. 字段名与后端 Pydantic 模型逐字一致（不做 camelCase 转换，避免两套命名心智）；
 * 2. 只声明前端真正消费的字段；后端新增字段向前兼容（多出的键被忽略）；
 * 3. 允许为 ``unknown`` 的 JSON 字段一律标 ``unknown``，由调用方类型守卫收窄——
 *    不要用 ``any`` 把它们糊过去。
 */

// --------------------------------------------------------------- 统一错误

/** 后端错误信封：``{"error": {"code","message","details","request_id"}}``。 */
export interface ApiErrorPayload {
  code: string;
  message: string;
  details: unknown;
  request_id?: string;
}

export interface ApiErrorEnvelope {
  error: ApiErrorPayload;
}

// ------------------------------------------------------------------ identity

export interface User {
  user_id: string;
  email: string;
  display_name: string | null;
  is_active: boolean;
  platform_role: string;
}

export interface Space {
  space_id: string;
  name: string;
  stage_tag: string;
  kind: string;
  owner_user_id: string;
}

export interface SpaceAccess {
  space: Space;
  role: string;
}

export interface TokenPair {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
}

export interface MeResponse {
  user: User;
  spaces: SpaceAccess[];
  current_space_id: string | null;
}

export interface RegisterPayload {
  email: string;
  password: string;
  display_name?: string;
}

// ------------------------------------------------------------------ planning

export interface Task {
  task_id: string;
  user_id: string;
  title: string;
  task_type: string;
  due_at: string | null;
  status: string;
  payload: Record<string, unknown>;
}

// ----------------------------------------------------------------- questions

export interface Question {
  question_id: string;
  scope: string;
  stage_tag: string;
  subject: string;
  question_type: string;
  stem: string;
  options: unknown;
  /** ``GET /questions?view=student`` 时后端置为 ``{}``（学生取题不泄题）。 */
  answer: Record<string, unknown>;
  /** ``view=student`` 时后端置为 ``[]``；默认视图/admin 仍返回完整解析。 */
  solution_steps: Array<Record<string, unknown>>;
  error_taxonomy: unknown[];
  knowledge_point_ids: string[];
  difficulty: number | null;
  quality_grade: string;
  status: string;
  version: number;
  source: string;
  source_ref: Record<string, unknown> | null;
  parent_question_id: string | null;
  space_id: string | null;
  owner_user_id: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface QuestionList {
  items: Question[];
  total: number;
  limit: number;
  offset: number;
}

// ------------------------------------------------------------------ attempts

export type EvidenceType = 'E1' | 'E2' | 'E3' | 'E4' | 'E5' | 'E6';
export type HintLevel = 'L0' | 'L1' | 'L2' | 'L3' | 'L4';
export type WeightSource = 'v1_prior' | 'calibrated' | 'degraded';
export type MasteryLevel =
  | 'unmastered'
  | 'preliminary'
  | 'basic'
  | 'proficient'
  | 'transfer';

export interface AttemptCreatePayload {
  question_id: string;
  question_version: number;
  evidence_type: EvidenceType;
  hint_level_used: HintLevel;
  client_attempt_id: string;
  is_correct: boolean;
  viewed_solution_before_answer?: boolean;
  is_retest?: boolean;
  parent_attempt_id?: string | null;
  duration_ms?: number | null;
  /** 预期用时（秒）；后端 AttemptCreate 已接受该字段。 */
  expected_duration_ms?: number | null;
  error_type?: string | null;
  step_records?: Record<string, unknown> | null;
}

/**
 * ``POST /attempts`` 服务端判分路径的请求体。
 *
 * 与 :interface:`AttemptCreatePayload` 的区别：**不提交 ``is_correct``**，改提交学生
 * 原始作答 ``submitted_answer``，由后端拿标准答案判分（取题接口的 ``view=student``
 * 已把 ``answer`` 脱敏，前端拿不到它，也不该拿）。
 */
export interface AttemptAnswerPayload {
  question_id: string;
  question_version: number;
  evidence_type: EvidenceType;
  hint_level_used: HintLevel;
  client_attempt_id: string;
  /** 学生的原始作答（选择题是选项字母，填空/数值题是文本）。 */
  submitted_answer: unknown;
  /**
   * 是否由用户自评正确性。后端见到 ``true`` 只写低权重 E3、
   * ``independent=false``；``false`` 才走服务端判分。
   */
  self_report: boolean;
  viewed_solution_before_answer?: boolean;
  is_retest?: boolean;
  parent_attempt_id?: string | null;
  duration_ms?: number | null;
  expected_duration_ms?: number | null;
  step_records?: Record<string, unknown> | null;
  error_type?: string | null;
  task_id?: string | null;
  tutor_session_id?: string | null;
}

/**
 * ``POST /attempts`` 服务端判分后的响应（后端 ``AttemptAnswerResponse``）。
 *
 * 三态由 ``status`` 区分：``recorded`` 已入账；``pending_review`` 无法自动判分，
 * **不写证据**且 ``is_correct=null``（不能把「没判」伪造成「答错」）。
 */
export interface AttemptAnswer {
  status: 'recorded' | 'pending_review';
  grading_source: string;
  question_id: string;
  question_version: number;
  /** ``pending_review`` 时恒为 ``null``。 */
  is_correct: boolean | null;
  /** 本次实际入账/拟入账的证据类型；未入账时可能为 ``null``。 */
  evidence_type: EvidenceType | null;
  evidence_weight: number | null;
  /** 后端权威判定：这条证据是否计入独立掌握（看过解析一律 ``false``）。 */
  independent: boolean;
  task_id: string | null;
  tutor_session_id: string | null;
  /** 已入账的作答事件；``pending_review`` 时为 ``null``。 */
  attempt: AttemptEvent | null;
  /** 本次作答引起的知识点状态变化（结构由后端定义，前端只透传）。 */
  knowledge_state_changes: unknown;
  metadata: AttemptMetadata;
}

export interface AttemptMetadata {
  from_cache?: boolean;
  knowledge_point_ids?: string[];
  [key: string]: unknown;
}

export interface AttemptEvent {
  attempt_id: string;
  space_id: string;
  user_id: string;
  question_id: string;
  question_version: number;
  evidence_type: EvidenceType;
  hint_level_used: HintLevel;
  is_correct: boolean;
  evidence_weight: number;
  weight_source: WeightSource;
  created_at: string;
  client_attempt_id: string;
  viewed_solution_before_answer: boolean;
  is_retest: boolean;
  parent_attempt_id: string | null;
  duration_ms: number | null;
  step_records: Record<string, unknown> | null;
  error_type: string | null;
  hint_detail: Record<string, unknown> | null;
  parser_confidence: number | null;
  external_task_id: string | null;
  soft_evidence_weight: number | null;
  corrects_attempt_id: string | null;
  estimator_version: string | null;
  metadata: AttemptMetadata;
}

export interface KnowledgeState {
  user_id: string;
  knowledge_point_id: string;
  mastery_prob: number;
  uncertainty: number;
  independent_sample_count: number;
  mastery_level: MasteryLevel | string;
  as_of: string;
  provisional: boolean;
}

export interface KnowledgeStateList {
  items: KnowledgeState[];
  empty: KnowledgeState[];
}

// ----------------------------------------------------------------- knowledge

export interface KnowledgeNode {
  id: string;
  stage_tag: string;
  subject: string;
  code: string;
  name: string;
  description: string | null;
  parent_id: string | null;
  source_ref: string | null;
  license_ref: string | null;
  graph_version: string | null;
  ordinal: number;
  metadata: Record<string, unknown>;
  schema_version: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface KnowledgeNodeList {
  items: KnowledgeNode[];
  total: number;
  limit: number;
  offset: number;
}