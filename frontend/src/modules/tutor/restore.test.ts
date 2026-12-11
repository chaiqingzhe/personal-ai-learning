import { describe, expect, it } from 'vitest';

import type { TutorTurnRecord } from './api';
import { prependRestored, turnToEntry } from './restore';

function record(overrides: Partial<TutorTurnRecord> = {}): TutorTurnRecord {
  return {
    turn_id: '11111111-1111-4111-8111-111111111111',
    turn_index: 1,
    role: 'user',
    content: '我先试着做',
    hint_level: 'L0',
    degraded: false,
    created_at: '2026-12-11T06:00:00Z',
    ...overrides,
  };
}

describe('turnToEntry', () => {
  it('把用户回合映射成 learner，导师回合映射成 tutor', () => {
    expect(turnToEntry(record({ role: 'user' })).role).toBe('learner');
    expect(turnToEntry(record({ role: 'assistant' })).role).toBe('tutor');
  });

  it('保留原文、时间，并标记 restored', () => {
    const entry = turnToEntry(
      record({ turn_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', content: '还是不对' }),
    );
    expect(entry.id).toBe('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa');
    expect(entry.text).toBe('还是不对');
    expect(entry.at).toBe('2026-12-11T06:00:00Z');
    expect(entry.restored).toBe(true);
  });

  it('空内容不渲染成空白气泡', () => {
    expect(turnToEntry(record({ content: '   ' })).text).toBe('（空回合）');
  });

  it('时间缺失时退化成当前时间而不是空字符串', () => {
    const entry = turnToEntry(record({ created_at: null }));
    expect(Number.isNaN(Date.parse(entry.at))).toBe(false);
  });
});

describe('prependRestored', () => {
  it('历史在前、本地回合在后', () => {
    const merged = prependRestored(
      [{ id: 'local' }],
      [{ id: 'h1' }, { id: 'h2' }],
    );
    expect(merged.map((item) => item.id)).toEqual(['h1', 'h2', 'local']);
  });

  it('按 id 去重，避免刷新后同一条回合出现两次', () => {
    const merged = prependRestored([{ id: 'h1' }], [{ id: 'h1' }, { id: 'h2' }]);
    expect(merged.map((item) => item.id)).toEqual(['h2', 'h1']);
  });

  it('没有历史时原样返回本地回合（顺序不变）', () => {
    const previous = [{ id: 'a' }, { id: 'b' }];
    expect(prependRestored(previous, []).map((item) => item.id)).toEqual(['a', 'b']);
  });

  it('历史全部重复时不产生副本引用', () => {
    const previous = [{ id: 'a' }];
    const merged = prependRestored(previous, [{ id: 'a' }]);
    expect(merged).toEqual(previous);
    expect(merged).not.toBe(previous);
  });
});