/** questions 模块的数据获取：列表（分页）、详情、个人题集与导入。 */
import { api, request } from '../../kernel/api/client';
import type { Question, QuestionList } from '../../kernel/api/types';

export interface ListQuestionsParams {
  scope?: string | null;
  stage_tag?: string | null;
  quality_grade?: string | null;
  /** 关键词（后端 ``q``，按题干/内容匹配）。 */
  q?: string | null;
  limit?: number;
  offset?: number;
}

/**
 * ``GET /questions/``——注意后端路由是 ``@router.get("/")``，
 * 所以这里必须带尾斜杠，否则会吃一次 307 重定向。
 */
export function listQuestions(params: ListQuestionsParams = {}): Promise<QuestionList> {
  return api.get<QuestionList>('/questions/', {
    query: {
      limit: params.limit ?? 20,
      offset: params.offset ?? 0,
      scope: params.scope ?? undefined,
      stage_tag: params.stage_tag ?? undefined,
      quality_grade: params.quality_grade ?? undefined,
      q: params.q?.trim() ? params.q.trim() : undefined,
    },
  });
}

/** ``GET /questions/{id}`` */
export function getQuestion(questionId: string): Promise<Question> {
  return api.get<Question>(`/questions/${encodeURIComponent(questionId)}`);
}

// --------------------------------------------------------------- 题目图片资源
// 后端 ``GET /questions/{question_id}/assets`` 返回一题的图片绑定行：
// ``bound`` 行带下载 ``url``；``missing`` 行表示「该题声明需要配图、但资源缺失」，
// ``url`` 为 ``null``——前端**不得**据此拼文件地址发请求。

/** 图片资源种类（后端 ``asset_kind``，当前只有 ``image``）。 */
export type QuestionAssetKind = 'image' | string;

/** ``bound`` 有文件；``missing`` 缺图占位；``pending_review`` 待复核。 */
export type QuestionAssetStatus = 'bound' | 'missing' | 'pending_review' | string;

export interface QuestionAsset {
  id: string;
  asset_kind: QuestionAssetKind;
  /** 图片用途（如 ``page_image`` / ``needs_asset``），可能为空。 */
  role: string | null;
  status: QuestionAssetStatus;
  /** ``status=bound`` 且文件已落盘时才有值；``missing`` 恒为 ``null``。 */
  url: string | null;
  width: number | null;
  height: number | null;
  /** 教材页序（无页码为 ``null``）。 */
  page_index: number | null;
  sha256: string | null;
}

export interface QuestionAssetList {
  items: QuestionAsset[];
}

/** ``GET /questions/{question_id}/assets``（不轮询：详情页每次进入只取一次）。 */
export function listQuestionAssets(questionId: string): Promise<QuestionAssetList> {
  return api.get<QuestionAssetList>(
    `/questions/${encodeURIComponent(questionId)}/assets`,
  );
}

// --------------------------------------------------------------- 个人题集
// 后端 ``SetItemOut`` 只带 question_id / kind / note / 时间戳，**不含题干**：
// 列表页需要题干时再按 question_id 逐条取 ``GET /questions/{id}``。

export type SetKind = 'wrong' | 'favorite' | 'note';

export interface SetItem {
  item_id: string;
  question_id: string;
  kind: string;
  note: string | null;
  created_at: string;
  updated_at: string;
}

export interface SetItemList {
  items: SetItem[];
  total: number;
}

export interface SetItemDeleteOut {
  item_id: string;
  deleted: boolean;
}

/** ``GET /questions/my/set?kind=wrong``（账号级，不按 space 过滤）。 */
export function listMySet(kind: SetKind | null = null): Promise<SetItemList> {
  return api.get<SetItemList>('/questions/my/set', {
    query: { kind: kind ?? undefined },
  });
}

/** ``POST /questions/my/set``；同一题同一 kind 重复加不会产生第二条（后端去重）。 */
export function addMySetItem(params: {
  questionId: string;
  kind?: SetKind;
  note?: string | null;
}): Promise<SetItem> {
  return api.post<SetItem>('/questions/my/set', {
    question_id: params.questionId,
    kind: params.kind ?? 'wrong',
    note: params.note ?? null,
  });
}

/** ``DELETE /questions/my/set/{item_id}``——只能删自己的条目。 */
export function removeMySetItem(itemId: string): Promise<SetItemDeleteOut> {
  return request<SetItemDeleteOut>(
    `/questions/my/set/${encodeURIComponent(itemId)}`,
    { method: 'DELETE' },
  );
}

// -------------------------------------------------------------------- 导入
// 后端 ``POST /questions/import`` 接受三种 body：单题对象 / 对象数组 / 信封
// ``{items, idempotency_key}``。这里统一走信封，响应形状一致、错误也能逐条回传。

export type ImportItemStatus = 'created' | 'duplicate' | 'failed';

export interface ImportItemResult {
  index: number;
  status: ImportItemStatus;
  question_id: string | null;
  error: string | null;
}

export interface ImportResult {
  created: number;
  duplicate: number;
  failed: number;
  items: ImportItemResult[];
}

/** 一条待导入题目的原始 JSON（字段同 ``ImportItemIn``，由后端逐条校验）。 */
export type ImportRawItem = Record<string, unknown>;

/**
 * ``POST /questions/import``。
 *
 * 幂等：``idempotency_key`` 由调用方生成；同一键重复提交时后端把条目判为
 * ``duplicate`` 并回传已存在的 question_id（不会重复建题）。
 */
export function importQuestions(
  items: readonly ImportRawItem[],
  idempotencyKey: string | null,
): Promise<ImportResult> {
  return api.post<ImportResult>('/questions/import', {
    items,
    idempotency_key: idempotencyKey,
  });
}