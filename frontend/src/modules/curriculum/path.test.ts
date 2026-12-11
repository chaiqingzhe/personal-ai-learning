import { describe, expect, it } from 'vitest';

import type { PathNode, StudyPath } from './api';
import {
  handoffFor,
  LOCATOR_MAX,
  masteryHint,
  REASON_MAX,
  startButtonLabel,
  stepLocator,
} from './path';

function node(overrides: Partial<PathNode> = {}): PathNode {
  return {
    code: 'a',
    name: '一元一次方程',
    difficulty: 1,
    depth: 0,
    knowledge_point_id: '6f1e6a4e-0000-4000-8000-000000000001',
    mastery_level: null,
    mastery_prob: null,
    mastered: false,
    question_count: 3,
    ...overrides,
  };
}

function path(overrides: Partial<StudyPath> = {}): StudyPath {
  return {
    topic_id: 't1',
    ordered_codes: ['a', 'b'],
    nodes: [node(), node({ code: 'b', name: '去分母', depth: 1 })],
    total: 2,
    start_code: 'a',
    mastery_source: 'states',
    ...overrides,
  };
}

describe('startButtonLabel', () => {
  it('没有任何已掌握节点时是「从这里开始」', () => {
    expect(startButtonLabel(path())).toBe('从这里开始');
  });

  it('有节点已掌握时是「从这里继续」', () => {
    const withMastered = path({
      nodes: [node({ mastered: true, mastery_level: 'proficient' }), node({ code: 'b' })],
      start_code: 'b',
    });
    expect(startButtonLabel(withMastered)).toBe('从这里继续');
  });
});

describe('stepLocator', () => {
  it('带步骤号与节点名', () => {
    expect(stepLocator(2, node({ name: '去分母' }))).toBe('第 2 步 · 去分母');
  });

  it('超长名字截断到上限，避免后端 422', () => {
    const locator = stepLocator(1, node({ name: '很'.repeat(LOCATOR_MAX) }));
    expect(locator.length).toBe(LOCATOR_MAX);
    expect(locator.endsWith('…')).toBe(true);
  });
});

describe('masteryHint', () => {
  it('正常读到掌握度且还有未掌握节点时不提示', () => {
    expect(masteryHint(path())).toBeNull();
  });

  it('跳过了前面节点时说明「继续」不是恢复会话', () => {
    const skipped = path({
      nodes: [node({ mastered: true }), node({ code: 'b', name: '去分母' })],
      start_code: 'b',
      mastery_source: 'states',
    });
    const hint = masteryHint(skipped);
    expect(hint).toContain('跳过前 1 个节点');
    expect(hint).toContain('不会恢复上次的会话');
  });

  it('服务缺失时明确说读不到', () => {
    expect(masteryHint(path({ mastery_source: 'unavailable' }))).toContain('读不到你的掌握度');
  });

  it('未写入图谱时明确说按顺序', () => {
    expect(masteryHint(path({ mastery_source: 'unmapped' }))).toContain('还没写入知识图谱');
  });

  it('全部掌握时提示可任选复习', () => {
    const allDone = path({
      start_code: null,
      nodes: [node({ mastered: true }), node({ code: 'b', mastered: true })],
    });
    expect(masteryHint(allDone)).toContain('都已掌握');
  });
});

describe('handoffFor', () => {
  it('产出结构化交接包，节点 id 透传', () => {
    const handoff = handoffFor('方程入门', 2, node({ name: '去分母' }));
    expect(handoff).not.toBeNull();
    expect(handoff!.selection_reason).toContain('方程入门');
    expect(handoff!.selection_reason).toContain('去分母');
    expect(handoff!.material.title).toBe('方程入门');
    expect(handoff!.material.locator).toBe('第 2 步 · 去分母');
    expect(handoff!.node_id).toBe('6f1e6a4e-0000-4000-8000-000000000001');
  });

  it('未写入图谱的节点不带 node_id', () => {
    expect(handoffFor('方程入门', 1, node({ knowledge_point_id: null }))!.node_id).toBeNull();
  });

  it('标题为空时拒绝交接', () => {
    expect(handoffFor('   ', 1, node())).toBeNull();
  });

  it('超长标题截断到 200，理由截断到 500', () => {
    const handoff = handoffFor('题'.repeat(400), 1, node({ name: '节'.repeat(400) }));
    expect(handoff!.material.title.length).toBeLessThanOrEqual(200);
    expect(handoff!.selection_reason.length).toBeLessThanOrEqual(REASON_MAX);
  });
});