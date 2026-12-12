/**
 * 数学公式渲染：把题干/选项里的 LaTeX（``$...$`` 行内、``$$...$$`` 独占行）
 * 交给 KaTeX 渲染，其余文字原样输出。
 *
 * 为什么放在 kernel/ui：题库导入的题干几乎全是 LaTeX（``$$2{x}^{5}+...$$``），
 * 不渲染时页面上就是一堆美元符号；这是「看得懂题」的前置条件，不属于某个业务模块。
 *
 * 失败降级：KaTeX 解析不了的片段退回原文字（``throwOnError: false`` + try/catch），
 * 宁可看到源码也不能因为一条畸形公式把整页打崩。
 */
import katex from 'katex';
import type { ReactElement, ReactNode } from 'react';

import 'katex/dist/katex.min.css';

/** 一段文本或一段公式。``display`` 对应 ``$$...$$``（独占行）。 */
export interface MathSegment {
  kind: 'text' | 'math';
  value: string;
  display: boolean;
}

/** ``$$...$$`` 优先于 ``$...$``；不匹配换行内的行内公式（避免吃掉整段文字）。 */
const SEPARATOR = /(\$\$[\s\S]+?\$\$|\$[^$\n]+?\$)/g;

/** 拆分文本与公式。纯函数，便于单测。 */
export function splitMath(text: string): MathSegment[] {
  const segments: MathSegment[] = [];
  let last = 0;
  for (const match of text.matchAll(SEPARATOR)) {
    const index = match.index ?? 0;
    if (index > last) {
      segments.push({ kind: 'text', value: text.slice(last, index), display: false });
    }
    const raw = match[0];
    const display = raw.startsWith('$$');
    segments.push({
      kind: 'math',
      value: display ? raw.slice(2, -2) : raw.slice(1, -1),
      display,
    });
    last = index + raw.length;
  }
  if (last < text.length) {
    segments.push({ kind: 'text', value: text.slice(last), display: false });
  }
  return segments;
}

/** 渲染一段公式为 HTML；失败返回 ``null`` 由调用方降级成纯文本。 */
export function renderMathHtml(tex: string, display: boolean): string | null {
  try {
    return katex.renderToString(tex, {
      displayMode: display,
      throwOnError: false,
      strict: 'ignore',
      trust: false,
      output: 'html',
    });
  } catch {
    return null;
  }
}

function mathNode(segment: MathSegment, key: string): ReactNode {
  const html = renderMathHtml(segment.value, segment.display);
  if (html === null) {
    // 解析失败：原样显示（含美元符号），至少不丢信息。
    return <span key={key}>{segment.display ? `$$${segment.value}$$` : `$${segment.value}$`}</span>;
  }
  return <span key={key} dangerouslySetInnerHTML={{ __html: html }} />;
}

export interface MathTextProps {
  text: string;
  className?: string;
}

/** 渲染含 LaTeX 的题干/选项/解析。外层固定 ``span``，可安全放进 h1/p/li。 */
export function MathText({ text, className }: MathTextProps): ReactElement {
  return (
    <span className={className}>
      {splitMath(text).map((segment, index) =>
        segment.kind === 'text' ? (
          <span key={index}>{segment.value}</span>
        ) : (
          mathNode(segment, String(index))
        ),
      )}
    </span>
  );
}