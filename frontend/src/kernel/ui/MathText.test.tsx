/**
 * MathText：题干里的 LaTeX 必须真的渲染成公式（而不是把 ``$`` 原样印在页面上）。
 *
 * 用 SSR 渲染（项目测试统一用 ``react-dom/server``，没有 jsdom）；
 * KaTeX 的 ``renderToString`` 本身在 Node 下可用，所以断言看得到 katex 结构。
 */
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { MathText, splitMath } from './MathText';

describe('splitMath', () => {
  it('拆出行内公式与普通文字', () => {
    expect(splitMath('求 $x^2$ 的最小值')).toEqual([
      { kind: 'text', value: '求 ', display: false },
      { kind: 'math', value: 'x^2', display: false },
      { kind: 'text', value: ' 的最小值', display: false },
    ]);
  });

  it('$$...$$ 视为独占行公式', () => {
    const segments = splitMath('$$2x+1=0$$');
    expect(segments).toEqual([{ kind: 'math', value: '2x+1=0', display: true }]);
  });

  it('不成对的 $ 原样保留，不吞掉后面的文字', () => {
    expect(splitMath('单价 $ 5 元')).toEqual([
      { kind: 'text', value: '单价 $ 5 元', display: false },
    ]);
  });

  it('没有公式时整段是文字', () => {
    expect(splitMath('1 + 1 = 2')).toEqual([
      { kind: 'text', value: '1 + 1 = 2', display: false },
    ]);
  });
});

describe('MathText', () => {
  it('把 $...$ 渲染成 katex 结构，页面上不再出现裸 $', () => {
    const html = renderToStaticMarkup(<MathText text={'方程 $2x+1=0$ 的解'} />);
    expect(html).toContain('katex');
    expect(html).not.toContain('$2x+1=0$');
  });

  it('$$...$$ 渲染成独占行公式', () => {
    const html = renderToStaticMarkup(<MathText text={'$$\\sqrt{5}+\\sqrt{3}$$'} />);
    expect(html).toContain('katex-display');
  });

  it('无公式时原样输出文字', () => {
    const html = renderToStaticMarkup(<MathText text={'选择题：以下哪项正确？'} />);
    expect(html).toContain('选择题');
    expect(html).not.toContain('katex');
  });
});