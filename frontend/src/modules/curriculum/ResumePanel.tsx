/**
 * 课程页顶部的「继续上次 / 配套材料 / 缺题出口」。
 *
 * 单独成组件是为了能直接渲染断言（页面本身靠 effect 取数，SSR 渲染不出这些块）。
 * 三条信息都来自同一个 ``course_next`` 响应，避免「继续上次」与材料定位各读一份、
 * 刷新后对不上。
 */
import { Link } from 'react-router-dom';
import type { ReactElement } from 'react';

import type { CourseNext } from './api';

interface Props {
  next: CourseNext | null;
  onResume: () => void;
}

export default function CourseResumePanel({ next, onResume }: Props): ReactElement | null {
  if (!next) return null;
  const resume = next.resume;

  return (
    <>
      {resume ? (
        <div className="curriculum__resume" role="status">
          <p>
            <strong>继续上次</strong>：{resume.name}（第 {resume.position} 节）
            {resume.last_active_at
              ? ` · 上次学习 ${new Date(resume.last_active_at).toLocaleString('zh-CN')}`
              : ''}
          </p>
          <div className="row">
            <button type="button" className="btn btn--primary btn--sm" onClick={onResume}>
              继续这一节
            </button>
            <Link className="btn btn--ghost btn--sm" to={`/tutor/${resume.session_id}`}>
              回到上次的对话
            </Link>
          </div>
        </div>
      ) : null}
      {next.sources.length > 0 ? (
        <p className="curriculum__materials">
          <strong>配套材料</strong>
          {next.sources.map((source) =>
            source.href ? (
              <a key={source.chunk_id} className="curriculum__material-link" href={source.href}>
                {source.title ?? '材料'}
                {source.page ? ` · 第 ${source.page} 页` : ''}
              </a>
            ) : (
              <span key={source.chunk_id} className="muted">
                {source.locator ?? '位置未知'}
              </span>
            ),
          )}
        </p>
      ) : null}
      {next.content_gap ? (
        <p className="curriculum__gap">
          <span className="badge badge--sm badge--amber">这一节暂时没有可练习题</span>
          {next.content_gap_reason ? (
            <span className="muted">{next.content_gap_reason}</span>
          ) : null}
          <Link className="curriculum__gap-link" to="/practice">
            去题库自选一题
          </Link>
        </p>
      ) : null}
    </>
  );
}