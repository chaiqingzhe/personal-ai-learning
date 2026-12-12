/**
 * B2 回归：本地判分的**降级**行为。
 *
 * 后端 ``QuestionOut`` 目前把 ``answer`` / ``solution_steps`` 一并返回给取题方
 * （``backend/app/modules/questions/schemas.py:61-79``）。B2 的验收要求「学生取题
 * 响应无标准答案」，一旦 A3 契约把 ``answer`` 摘掉，前端不能再假设它一定存在，
 * 必须干净地退化成「无法自动判分 → 用户自评」，而不是抛异常白屏。
 */
import { describe, expect, it } from 'vitest';

import { judgeAnswer } from './judge';

describe('judgeAnswer：answer 缺失时退化，而不是崩', () => {
  it('undefined / null / 数组 → 不可判分', () => {
    for (const value of [undefined, null, [], 'answer', 42]) {
      const result = judgeAnswer(value, '2');
      expect(result.gradable, String(value)).toBe(false);
      expect(result.correct).toBe(false);
      expect(result.expected).toBeNull();
    }
  });

  it('空对象（后端把答案摘成 {}）→ 不可判分', () => {
    expect(judgeAnswer({}, '2').gradable).toBe(false);
  });
});

describe('judgeAnswer：可判分时的比对口径', () => {
  it('单值精确匹配', () => {
    const result = judgeAnswer({ value: '2' }, '2');
    expect(result.gradable).toBe(true);
    expect(result.correct).toBe(true);
    expect(result.expected).toBe('2');
  });

  it('数值等价：2 / 2.0 / 带空格 都算对', () => {
    for (const response of ['2', '2.0', ' 2 ', '+2']) {
      expect(judgeAnswer({ value: 2 }, response).correct, response).toBe(true);
    }
  });

  it('大小写与全角空格归一化', () => {
    expect(judgeAnswer({ value: 'A' }, ' a ').correct).toBe(true);
    expect(judgeAnswer({ value: 'x=1' }, 'X=1').correct).toBe(true);
  });

  it('空作答 → 判为错（expected 只留在内部，页面提交前不渲染）', () => {
    const result = judgeAnswer({ value: '2' }, '   ');
    expect(result.gradable).toBe(true);
    expect(result.correct).toBe(false);
    expect(result.expected).toBe('2');
  });

  it('多值答案用 " / " 连接', () => {
    const result = judgeAnswer({ values: ['A', 'B'] }, 'C');
    expect(result.correct).toBe(false);
    expect(result.expected).toBe('A / B');
  });

  it('带 rubric 的题不做字符串比对，交给自评', () => {
    const result = judgeAnswer({ value: 'x=1', rubric: ['写出换元', '算出 x=1'] }, 'x=1');
    expect(result.gradable).toBe(false);
    expect(result.expected).toBeNull();
  });

  it('有主字段时不用 text 兜底（解析文本不能当成答案）', () => {
    const result = judgeAnswer({ value: '2', text: '因为 2+2=4，所以答案是 2' }, '2');
    expect(result.correct).toBe(true);
    expect(result.expected).toBe('2');
  });
});

// S3 修复：``expected`` 键 / 分数写法 / 全角半角 / 空白归一。
describe('judgeAnswer：expected 键（S3）', () => {
  it('认 {expected: "A"} 这种键（正例）', () => {
    const result = judgeAnswer({ expected: 'A' }, 'A');
    expect(result.gradable).toBe(true);
    expect(result.correct).toBe(true);
    expect(result.expected).toBe('A');
  });

  it('expected 支持数组多值，任一命中即算对（正例）', () => {
    const result = judgeAnswer({ expected: ['A', 'B'] }, 'b');
    expect(result.gradable).toBe(true);
    expect(result.correct).toBe(true);
    expect(result.expected).toBe('A / B');
  });

  it('expected 是数值时按数值比较（正例）', () => {
    expect(judgeAnswer({ expected: 0.5 }, '1/2').correct).toBe(true);
  });

  it('expected 与 value 同时存在时都作为候选（正例）', () => {
    const result = judgeAnswer({ value: 'A', expected: 'B' }, 'B');
    expect(result.correct).toBe(true);
    expect(result.expected).toBe('A / B');
  });

  it('expected 存在时不拿 text 兜底（正例：text 不是答案）', () => {
    const result = judgeAnswer({ expected: 'A', text: '解析：选 A' }, 'A');
    expect(result.correct).toBe(true);
    expect(result.expected).toBe('A');
  });

  it('带 rubric 的题即使有 expected 也交给自评', () => {
    const result = judgeAnswer({ expected: 'A', rubric: ['写出依据'] }, 'A');
    expect(result.gradable).toBe(false);
    expect(result.expected).toBeNull();
  });
});

describe('judgeAnswer：分数写法（S3）', () => {
  it('1/2 与 1/2 相等（正例）', () => {
    expect(judgeAnswer({ value: '1/2' }, '1/2').correct).toBe(true);
  });

  it('1/2 与 1 / 2（带空格）相等（正例）', () => {
    expect(judgeAnswer({ value: '1/2' }, '1 / 2').correct).toBe(true);
  });

  it('分数与小数等价：1/2 == 0.5（正例）', () => {
    expect(judgeAnswer({ value: '1/2' }, '0.5').correct).toBe(true);
    expect(judgeAnswer({ value: '0.5' }, '1/2').correct).toBe(true);
  });

  it('全角分数与全角小数也能等比：１／２ == ０.５（正例）', () => {
    expect(judgeAnswer({ value: '１／２' }, '０.５').correct).toBe(true);
  });

  it('不同分数不相等：1/2 vs 2/3（反例）', () => {
    expect(judgeAnswer({ value: '1/2' }, '2/3').correct).toBe(false);
  });

  it('分数与近似小数不相等：1/2 vs 0.6（反例）', () => {
    expect(judgeAnswer({ value: '1/2' }, '0.6').correct).toBe(false);
  });

  it('非法分母 1/0 不崩且判错（反例）', () => {
    const result = judgeAnswer({ value: '1/2' }, '1/0');
    expect(result.gradable).toBe(true);
    expect(result.correct).toBe(false);
  });

  it('分母为 0 的标准答案不参与数值比较（反例）', () => {
    // 字符串本身不相等（1/0 vs 2/0），且 1/0 解析失败 → 判错，不抛异常。
    expect(judgeAnswer({ value: '1/0' }, '2/0').correct).toBe(false);
  });
});

describe('judgeAnswer：全角/半角与空白归一（S3）', () => {
  it('全角字母 Ａ 等价半角 A（正例）', () => {
    expect(judgeAnswer({ value: 'A' }, 'Ａ').correct).toBe(true);
  });

  it('全角冒号/等号与半角等价：ｘ：１ == x:1（正例）', () => {
    expect(judgeAnswer({ value: 'x:1' }, 'ｘ：１').correct).toBe(true);
    expect(judgeAnswer({ value: 'x=1' }, 'Ｘ＝１').correct).toBe(true);
  });

  it('空白归一：任意空格/全角空格都不影响比较（正例）', () => {
    expect(judgeAnswer({ value: 'x = 1' }, ' Ｘ ＝ １ ').correct).toBe(true);
  });

  it('全角数字 ２ 等价半角 2（正例）', () => {
    expect(judgeAnswer({ value: '2' }, '２').correct).toBe(true);
  });

  it('句末标点归一：x=1. 与 x=1 视为同一答案（正例）', () => {
    expect(judgeAnswer({ value: 'x=1' }, 'x=1。').correct).toBe(true);
  });

  it('全角化不能把不同答案抹平：A vs Ｂ（反例）', () => {
    expect(judgeAnswer({ value: 'A' }, 'Ｂ').correct).toBe(false);
  });

  it('全角化后仍然不同的内容判错：x:1 vs x:2（反例）', () => {
    expect(judgeAnswer({ value: 'x:1' }, 'ｘ：２').correct).toBe(false);
  });

  it('空白归一不改变数值大小：2 vs 3（反例）', () => {
    expect(judgeAnswer({ value: '２' }, ' 3 ').correct).toBe(false);
  });

  it('空作答（含全角空格）判错且 gradable（反例）', () => {
    const result = judgeAnswer({ expected: 'A' }, '　');
    expect(result.gradable).toBe(true);
    expect(result.correct).toBe(false);
    expect(result.expected).toBe('A');
  });
});