/**
 * Z2/Z7 页面级回归：课程页顶部这三块必须是**真渲染**出来的，
 * 而不是「后端字段存在、前端没接」。
 *
 * 断言对象刻意选可证伪的细节：
 * - 恢复入口要带上次的节号（不是泛泛一句「继续」）；
 * - 材料链接必须是 ``/library/search?chunk=…`` 这种可验证地址，且带页码；
 * - 缺题时必须给出明确出口链接，而不是空白。
 */
import { renderToStaticMarkup } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import CourseResumePanel from './ResumePanel';
import type { CourseNext } from './api';

function next(overrides: Partial<CourseNext> = {}): CourseNext {
  return {
    topic_id: 'topic-1',
    graph_version: 2,
    next_node: {
      node_id: 'node-a',
      code: 'a',
      name: '一元一次方程',
      summary: null,
      difficulty: 1,
      position: 2,
    },
    reason: '继续学习',
    sources: [],
    content_gap: false,
    content_gap_reason: null,
    progress: { completed: 1, total: 3, current: 'a', percent: 33, resumed: true },
    resume: null,
    style: null,
    ...overrides,
  };
}

function render(data: CourseNext | null): string {
  return renderToStaticMarkup(
    <MemoryRouter>
      <CourseResumePanel next={data} onResume={() => undefined} />
    </MemoryRouter>,
  );
}

describe('CourseResumePanel', () => {
  it('shows the last studied node with its real position and session link', () => {
    const html = render(
      next({
        resume: {
          code: 'b',
          name: '移项与合并同类项',
          position: 3,
          session_id: 's-42',
          last_active_at: '2026-12-11T10:00:00Z',
        },
      }),
    );
    expect(html).toContain('继续上次');
    expect(html).toContain('移项与合并同类项');
    expect(html).toContain('第 3 节');
    expect(html).toContain('/tutor/s-42');
  });

  it('links every material to a verifiable library location with its page', () => {
    const html = render(
      next({
        sources: [
          {
            chunk_id: 'c-1',
            locator: '第 12 页',
            page: 12,
            bbox: [0.1, 0.2, 0.3, 0.4],
            precision: 'bbox',
            source_version: 'v1',
            title: '教材.pdf',
            href: '/library/search?chunk=c-1',
          },
        ],
      }),
    );
    expect(html).toContain('/library/search?chunk=c-1');
    expect(html).toContain('第 12 页');
  });

  it('gives an explicit exit when the node has no qualified question', () => {
    const html = render(
      next({
        content_gap: true,
        content_gap_reason: '这一节只有 C 级题，暂不用于新学',
      }),
    );
    expect(html).toContain('这一节暂时没有可练习题');
    expect(html).toContain('这一节只有 C 级题，暂不用于新学');
    expect(html).toContain('/practice');
  });

  it('renders nothing before course_next is loaded', () => {
    expect(render(null)).toBe('');
  });
});