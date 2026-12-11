import { describe, expect, it } from 'vitest';

import type { Question } from '../../kernel/api/types';
import { materialFor, selectionReasonFor, sessionContextFor } from './selection';

function question(overrides: Partial<Question> = {}): Question {
  return {
    question_id: '22222222-2222-4222-8222-222222222222',
    scope: 'space',
    stage_tag: 'middle',
    subject: 'math',
    question_type: 'single_choice',
    stem: '解方程：2x + 3 = 7，求 x。',
    options: null,
    answer: { value: '2' },
    solution_steps: [],
    error_taxonomy: [],
    knowledge_point_ids: [],
    difficulty: 2,
    quality_grade: 'A',
    status: 'published',
    version: 1,
    source: '人教版七上',
    source_ref: { chapter: '第三章', unit: '3.1', page: 82 },
    parent_question_id: null,
    space_id: null,
    owner_user_id: null,
    created_by: null,
    created_at: '2026-12-11T00:00:00Z',
    updated_at: '2026-12-11T00:00:00Z',
    ...overrides,
  };
}

describe('materialFor', () => {
  it('把教材、章节、单元、页码拼成定位串', () => {
    const material = materialFor(question());
    expect(material.title).toBe('人教版七上');
    expect(material.locator).toBe('第三章 · 3.1 · 第 82 页');
  });

  it('缺 source_ref 时用题干前 60 字当标题，且不编造位置', () => {
    const material = materialFor(question({ source: '', source_ref: null }));
    expect(material.title.length).toBeLessThanOrEqual(60);
    expect(material.title.startsWith('解方程')).toBe(true);
    expect(material.locator).toBeNull();
  });

  it('只有页码也能定位', () => {
    expect(materialFor(question({ source_ref: { page: '12' } })).locator).toBe('第 12 页');
  });

  it('空字符串字段被忽略', () => {
    const material = materialFor(question({ source_ref: { chapter: '  ', unit: '' } }));
    expect(material.locator).toBeNull();
  });
});

describe('selectionReasonFor', () => {
  it('写清来源、学科与难度', () => {
    expect(selectionReasonFor(question())).toBe(
      '你在题库里主动选的这道题（math · 难度 2）',
    );
  });

  it('难度缺失时显示未标注，而不是 null', () => {
    expect(selectionReasonFor(question({ difficulty: null }))).toContain('难度 未标注');
  });
});

describe('sessionContextFor', () => {
  it('原因与材料一起返回', () => {
    const context = sessionContextFor(question());
    expect(context.selectionReason).toContain('题库');
    expect(context.material?.locator).toContain('第 82 页');
  });
});