/**
 * 刷新恢复：后端已落库的回合 → 聊天气泡（B3 验收 4）。
 *
 * 会话态接口（``GET /tutor/sessions/{id}``）不含对话，对话在 ``tutor_turns`` 表里。
 * 这里只做纯映射，方便单测：不碰 DOM、不发请求。
 */
import type { TutorTurnRecord } from './api';

export interface RestoredTurn {
  id: string;
  role: 'learner' | 'tutor';
  text: string;
  at: string;
  /** 标记「这是从后端读回来的历史」，UI 上显示「已恢复」而不是当成刚发生的回合。 */
  restored: true;
}

/**
 * 把一条已落库回合变成聊天气泡。
 *
 * 历史回合没有当次请求的进度判定（``progress`` / ``evidence_type``），
 * 因此**不伪造**这些字段；只还原「谁说的、说了什么、什么时候」。
 * ``system`` 角色（系统提示）对学习者不可见，调用方应过滤掉。
 */
export function turnToEntry(turn: TutorTurnRecord): RestoredTurn {
  return {
    id: turn.turn_id,
    role: turn.role === 'assistant' ? 'tutor' : 'learner',
    text: turn.content.trim() ? turn.content : '（空回合）',
    at: turn.created_at ?? new Date().toISOString(),
    restored: true,
  };
}

/**
 * 历史在前、本地已发出的回合保留在后，按 ``id`` 去重。
 *
 * 竞态：页面刚加载时用户可能已经发出一条消息，此时历史才回来。
 * 直接覆盖会吞掉用户刚发的内容，所以用「前插 + 去重」而不是「替换」。
 */
export function prependRestored<T extends { id: string }>(
  previous: readonly T[],
  restored: readonly T[],
): T[] {
  if (restored.length === 0) return [...previous];
  const known = new Set(previous.map((item) => item.id));
  const head = restored.filter((item) => !known.has(item.id));
  if (head.length === 0) return [...previous];
  return [...head, ...previous];
}