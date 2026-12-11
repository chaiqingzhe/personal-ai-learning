/**
 * 课程 → 导师的交接协议（纯函数）。
 *
 * curriculum 侧只做 `navigate('/tutor', { state })`，本模块负责把这份不可信的
 * history state 解析成 `createTutorSession` 的参数：
 *
 * * 不是对象 / 缺 `material.title` → ``null``（**不自动开会话**，宁可不跳）；
 * * 超长字段按后端上限截断，而不是让请求 422；
 * * 未知字段忽略。
 *
 * 这样 tutor 仍是唯一创建会话的地方（带 recent-session 记账），curriculum 也
 * 不需要 import 别的 feature。
 */
import { isUuid } from '../../kernel/utils/uuid';
import type { CreateSessionOptions } from './api';

/** 与后端 ``SessionCreateRequest`` / ``SessionMaterial`` 的上限一致。 */
export const REASON_MAX = 500;
export const TITLE_MAX = 200;
export const LOCATOR_MAX = 200;
export const MESSAGE_MAX = 8000;

export interface SessionHandoffInput {
  selection_reason?: unknown;
  material?: { title?: unknown; locator?: unknown } | null;
  initial_message?: unknown;
  node_id?: unknown;
}

export interface ParsedHandoff {
  options: CreateSessionOptions;
  initialMessage?: string;
}

function text(value: unknown, limit: number): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  return trimmed.length <= limit ? trimmed : `${trimmed.slice(0, limit - 1)}…`;
}

/** ``location.state`` → 会话参数；无法安全开会话时返回 ``null``。 */
export function parseSessionHandoff(state: unknown): ParsedHandoff | null {
  if (state === null || typeof state !== 'object') return null;
  const handoff = state as SessionHandoffInput;
  const material = handoff.material;
  if (material === null || typeof material !== 'object') return null;
  const title = text(material.title, TITLE_MAX);
  if (!title) return null;

  const options: CreateSessionOptions = { material: { title } };
  const locator = text(material.locator, LOCATOR_MAX);
  if (locator) options.material!.locator = locator;
  const reason = text(handoff.selection_reason, REASON_MAX);
  if (reason) options.selectionReason = reason;
  // node_id 直接进后端 ``UUID`` 字段：不是 UUID 就整个丢掉，否则会让建会话 422。
  const nodeId = text(handoff.node_id, 64);
  if (nodeId && isUuid(nodeId)) options.nodeId = nodeId;

  const initialMessage = text(handoff.initial_message, MESSAGE_MAX);
  return initialMessage ? { options, initialMessage } : { options };
}