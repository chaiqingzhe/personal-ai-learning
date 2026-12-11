/**
 * 学习路径面板的纯函数：起点文案、材料定位、导师交接包。
 *
 * 只依赖本模块的类型，不 import 其他 feature（`curriculum/api.ts` 的模块约定）。
 * 交接包是**结构化数据**，由 tutor 侧自行解析并决定是否开会话——curriculum 不
 * 直接调用 tutor 的接口。
 */
import type { PathNode, StudyPath } from './api';

/** 会话 `selection_reason` 上限（tutor/schemas.py `max_length=500`）。 */
export const REASON_MAX = 500;
/** 会话 `material.locator` 上限（tutor/schemas.py `max_length=200`）。 */
export const LOCATOR_MAX = 200;
/** 会话首句上限（tutor/schemas.py `message` `max_length=8000`，这里留余量）。 */
export const MESSAGE_MAX = 500;

export interface SessionHandoff {
  selection_reason: string;
  material: { title: string; locator: string };
  initial_message: string;
  /** 挂到知识节点上的真实 id；未写入图谱时为 null。 */
  node_id: string | null;
}

function clip(value: string, limit: number): string {
  const trimmed = value.trim();
  return trimmed.length <= limit ? trimmed : `${trimmed.slice(0, limit - 1)}…`;
}

/** 有任一节点已掌握 →「从这里继续」，否则「从这里开始」。 */
export function startButtonLabel(path: StudyPath): string {
  return path.nodes.some((node) => node.mastered) ? '从这里继续' : '从这里开始';
}

/** 材料定位：第 N 步 · 节点名（截断到 200，否则后端 422）。 */
export function stepLocator(step: number, node: PathNode): string {
  return clip(`第 ${step} 步 · ${node.name}`, LOCATOR_MAX);
}

/** 起点为什么在这里：读不到掌握度时必须说清楚，不能假装从零开始。 */
export function masteryHint(path: StudyPath): string | null {
  if (path.mastery_source === 'unavailable') {
    return '暂时读不到你的掌握度，已按知识图谱顺序给出起点。';
  }
  if (path.mastery_source === 'unmapped') {
    return '这门课还没写入知识图谱，先从第一步开始；写入后可按掌握度跳过已会的内容。';
  }
  if (path.start_code === null) {
    return '这门课的节点都已掌握，可以任选一节复习。';
  }
  const startIndex = path.nodes.findIndex((node) => node.code === path.start_code);
  if (startIndex > 0) {
    // 「继续」指继续这门课，不是恢复上次那个会话；说清楚避免误解。
    return `已按你的掌握度跳过前 ${startIndex} 个节点；「继续」是继续这门课，不会恢复上次的会话。`;
  }
  return null;
}

/** 交给 tutor 的会话上下文；`title` 为空时返回 null（不发起会话）。 */
export function handoffFor(
  topicTitle: string,
  step: number,
  node: PathNode,
): SessionHandoff | null {
  const title = topicTitle.trim();
  if (!title) return null;
  const locator = stepLocator(step, node);
  return {
    selection_reason: clip(
      `按学习路径学「${title}」：${node.name}（第 ${step} 步）`,
      REASON_MAX,
    ),
    material: { title: clip(title, 200), locator },
    initial_message: clip(`我想学「${node.name}」，请从最容易上手的地方开始。`, MESSAGE_MAX),
    node_id: node.knowledge_point_id,
  };
}