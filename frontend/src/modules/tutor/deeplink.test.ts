import { describe, expect, it } from 'vitest';

import {
  LOCATOR_MAX,
  MESSAGE_MAX,
  parseSessionHandoff,
  REASON_MAX,
  TITLE_MAX,
} from './deeplink';

const valid = {
  selection_reason: '按学习路径学「方程入门」：一元一次方程（第 1 步）',
  material: { title: '方程入门', locator: '第 1 步 · 一元一次方程' },
  initial_message: '我想学「一元一次方程」。',
  node_id: '6f1e6a4e-0000-4000-8000-000000000001',
};

describe('parseSessionHandoff', () => {
  it('解析完整交接包', () => {
    const parsed = parseSessionHandoff(valid);
    expect(parsed).not.toBeNull();
    expect(parsed!.options.selectionReason).toContain('方程入门');
    expect(parsed!.options.material).toEqual({
      title: '方程入门',
      locator: '第 1 步 · 一元一次方程',
    });
    expect(parsed!.options.nodeId).toBe(valid.node_id);
    expect(parsed!.initialMessage).toBe('我想学「一元一次方程」。');
  });

  it('null / 非对象 / 缺 material.title → 不自动开会话', () => {
    expect(parseSessionHandoff(null)).toBeNull();
    expect(parseSessionHandoff(undefined)).toBeNull();
    expect(parseSessionHandoff('x')).toBeNull();
    expect(parseSessionHandoff({})).toBeNull();
    expect(parseSessionHandoff({ material: null })).toBeNull();
    expect(parseSessionHandoff({ material: { locator: 'P1' } })).toBeNull();
    expect(parseSessionHandoff({ material: { title: '   ' } })).toBeNull();
    expect(parseSessionHandoff({ material: { title: 42 } })).toBeNull();
  });

  it('只有标题也能开会话（理由/首句可选）', () => {
    const parsed = parseSessionHandoff({ material: { title: '方程入门' } });
    expect(parsed).not.toBeNull();
    expect(parsed!.options.selectionReason).toBeUndefined();
    expect(parsed!.options.nodeId).toBeUndefined();
    expect(parsed!.initialMessage).toBeUndefined();
  });

  it('超长字段被截断，不会让请求 422', () => {
    const parsed = parseSessionHandoff({
      selection_reason: '理'.repeat(REASON_MAX + 50),
      material: { title: '题'.repeat(TITLE_MAX + 50), locator: '位'.repeat(LOCATOR_MAX + 50) },
      initial_message: '话'.repeat(MESSAGE_MAX + 50),
      node_id: valid.node_id,
    });
    expect(parsed!.options.selectionReason!.length).toBeLessThanOrEqual(REASON_MAX);
    expect(parsed!.options.material!.title.length).toBeLessThanOrEqual(TITLE_MAX);
    expect(parsed!.options.material!.locator!.length).toBeLessThanOrEqual(LOCATOR_MAX);
    expect(parsed!.initialMessage!.length).toBeLessThanOrEqual(MESSAGE_MAX);
    // node_id 不做截断——非法就直接丢（见上一个用例）。
    expect(parsed!.options.nodeId).toBe(valid.node_id);
  });

  it('未知字段被忽略而不报错', () => {
    const parsed = parseSessionHandoff({ ...valid, evil: '<script>', nested: { a: 1 } });
    expect(parsed).not.toBeNull();
    expect(parsed!.options).not.toHaveProperty('evil');
  });

  it('node_id 不是 UUID 时丢掉（否则建会话会 422）', () => {
    const parsed = parseSessionHandoff({
      material: { title: '方程入门' },
      node_id: 'not-a-uuid',
    });
    expect(parsed).not.toBeNull();
    expect(parsed!.options.nodeId).toBeUndefined();
  });
});