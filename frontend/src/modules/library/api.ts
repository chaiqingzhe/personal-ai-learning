/**
 * library 模块的数据层：文档上传 / 列表 / 解析任务 / 混合检索。
 *
 * 后端挂载点：``/api/v1/ingestion``（``app/kernel/registry.mount`` 用模块名拼前缀），
 * 因此这里所有路径都以 ``/ingestion`` 开头。
 *
 * 字段名与 ``backend/app/modules/ingestion/schemas.py`` 一一对应：
 * - 创建文档用 ``content_base64``（**不是** ``content``），且 ``extra="forbid"``；
 * - 解析提交返回 ``ParseSubmitOut { task_id, channel, status }``；
 * - 任务轮询返回 ``ParseTaskOut``（``status`` 取值见 ``state.TaskStatus``）；
 * - 检索返回 ``SearchResponse { chunks, routes, cached }``。
 */
import { api } from '../../kernel/api/client';

/** 模块内统一的 API 前缀。 */
export const INGESTION_PATH = '/ingestion';

/** 批量上限（后端 ``GET /documents`` 会把 limit 夹在 1..200）。 */
export const DOCUMENT_PAGE_LIMIT = 50;

/** 文档状态：``pending → parsing → parsed``，失败落 ``failed``（见 pipeline）。 */
export type DocumentStatus = 'pending' | 'parsing' | 'parsed' | 'failed' | string;

/** 解析任务状态（与后端 ``TaskStatus`` 完全一致）。 */
export type ParseTaskStatus =
  | 'queued'
  | 'submitted'
  | 'polling'
  | 'succeeded'
  | 'failed'
  | 'cancelled';

/** ``DocumentOut`` */
export interface DocumentOut {
  id: string;
  space_id: string;
  user_id: string | null;
  name: string;
  mime: string;
  size_bytes: number;
  sha256: string;
  storage_uri: string | null;
  status: DocumentStatus;
  parse_generation: number;
  index_version: number;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
  /** 同 space 下 sha256 命中已有文档时为 true（后端去重）。 */
  reused: boolean;
}

/** ``DocumentListResponse`` */
export interface DocumentListResponse {
  items: DocumentOut[];
  count: number;
}

/** ``ParseSubmitOut`` */
export interface ParseSubmitOut {
  task_id: string;
  channel: string;
  status: ParseTaskStatus | string;
}

/** ``ParseTaskOut`` */
export interface ParseTaskOut {
  id: string;
  space_id: string;
  user_id: string | null;
  document_id: string;
  parse_generation: number;
  channel: string;
  status: ParseTaskStatus | string;
  attempt_count: number;
  max_attempts: number;
  external_task_id: string | null;
  cost_credits: number;
  parser_confidence: number | null;
  next_poll_at: string | null;
  last_error: string | null;
  router_decision: Record<string, unknown>;
  payload: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

/** ``ParseTaskListResponse`` */
export interface ParseTaskListResponse {
  items: ParseTaskOut[];
  count: number;
}

/** ``ChunkOut`` */
export interface ChunkOut {
  chunk_id: string;
  source_id: string;
  content: string;
  score: number;
  route: string;
  source_page: number | null;
  source_bbox: number[] | null;
  metadata: Record<string, unknown>;
}

/**
 * ``ChunkDetailOut``（Z7：课程/导师「跳到材料位置」的目的数据）。
 *
 * 与 ``ChunkOut`` 的区别：没有 score/route（这不是检索），但带文档标题。
 */
export interface ChunkDetail {
  chunk_id: string;
  source_id: string;
  document_title: string | null;
  content: string;
  source_page: number | null;
  source_bbox: number[] | null;
  locator_precision: string | null;
}

/** ``SearchResponse`` */
export interface SearchResponse {
  chunks: ChunkOut[];
  routes: Record<string, unknown>;
  cached: boolean;
}

/** ``POST /documents`` 的请求体（后端 ``DocumentCreateRequest``）。 */
export interface CreateDocumentInput {
  name: string;
  mime: string;
  content_base64: string;
  metadata?: Record<string, unknown>;
}

/** ``POST /documents/{id}/parse`` 的请求体（后端 ``ParseRequest``，字段全可选）。 */
export interface SubmitParseInput {
  /** ≥ 1；省略则用文档当前代数。 */
  parse_generation?: number;
  /** 解析档位提示（后端路由表决定可选值）。 */
  profile?: string;
}

/** ``GET /ingestion/chunks/{id}`` —— 单个材料片段（空间隔离，越权/不存在均 404）。 */
export function getChunk(chunkId: string): Promise<ChunkDetail> {
  return api.get<ChunkDetail>(
    `${INGESTION_PATH}/chunks/${encodeURIComponent(chunkId)}`,
  );
}

/** ``GET /ingestion/documents`` */
export function listDocuments(
  limit: number = DOCUMENT_PAGE_LIMIT,
  offset = 0,
): Promise<DocumentListResponse> {
  return api.get<DocumentListResponse>(`${INGESTION_PATH}/documents`, {
    query: { limit, offset },
  });
}

/** ``GET /ingestion/documents/{id}`` */
export function getDocument(documentId: string): Promise<DocumentOut> {
  return api.get<DocumentOut>(
    `${INGESTION_PATH}/documents/${encodeURIComponent(documentId)}`,
  );
}

/** ``POST /ingestion/documents`` —— 内容以 base64 提交，后端负责 sha256 去重。 */
export function createDocument(input: CreateDocumentInput): Promise<DocumentOut> {
  // base64 会把 2MB 文件撑到约 2.7MB，上传给更长超时（默认 20s 对慢速链路偏紧）。
  return api.post<DocumentOut>(`${INGESTION_PATH}/documents`, input, {
    timeoutMs: 60_000,
  });
}

/**
 * ``POST /ingestion/documents/{id}/parse``
 *
 * 只入队并立即返回（202）；真正的推进在 FastAPI ``BackgroundTasks`` 里完成。
 * 后端 ``ParseRequest`` 是必填 body，因此这里始终发送 ``{}`` 或显式字段。
 */
export function submitParse(
  documentId: string,
  input: SubmitParseInput = {},
): Promise<ParseSubmitOut> {
  return api.post<ParseSubmitOut>(
    `${INGESTION_PATH}/documents/${encodeURIComponent(documentId)}/parse`,
    input,
  );
}

/** ``GET /ingestion/parse-tasks/{task_id}`` */
export function getParseTask(taskId: string): Promise<ParseTaskOut> {
  return api.get<ParseTaskOut>(
    `${INGESTION_PATH}/parse-tasks/${encodeURIComponent(taskId)}`,
  );
}

/** ``GET /ingestion/parse-tasks``（可按 status 过滤，便于排障）。 */
export function listParseTasks(
  status?: string,
  limit = 20,
  offset = 0,
): Promise<ParseTaskListResponse> {
  return api.get<ParseTaskListResponse>(`${INGESTION_PATH}/parse-tasks`, {
    query: { status, limit, offset },
  });
}

/**
 * ``POST /ingestion/parse-tasks/{task_id}/retry``
 *
 * 仅 ``failed`` / ``cancelled`` 可重试（后端会做状态机校验），
 * 次数用尽时返回 409 ``retry_exhausted``。
 */
export function retryParseTask(taskId: string): Promise<ParseTaskOut> {
  return api.post<ParseTaskOut>(
    `${INGESTION_PATH}/parse-tasks/${encodeURIComponent(taskId)}/retry`,
  );
}

/** ``POST /ingestion/retrieval/search`` —— 关键词 + 向量 + 元数据 RRF 融合。 */
export function searchChunks(query: string, topK = 20): Promise<SearchResponse> {
  return api.post<SearchResponse>(`${INGESTION_PATH}/retrieval/search`, {
    query,
    top_k: topK,
  });
}

/** ``GET /ingestion/parse/config`` —— 当前 space 的解析路由与预算（不含密钥）。 */
export function getParseConfig(): Promise<Record<string, unknown>> {
  return api.get<Record<string, unknown>>(`${INGESTION_PATH}/parse/config`);
}