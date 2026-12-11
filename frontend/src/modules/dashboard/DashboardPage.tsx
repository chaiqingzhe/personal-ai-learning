import { useState } from 'react';
import type { ReactElement, ReactNode } from 'react';
import { Link } from 'react-router-dom';

import { useAuth } from '../../kernel/auth/useAuth';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { knowledgeLabel, useKnowledgeNames } from '../../kernel/hooks/useKnowledgeNames';
import { EmptyState } from '../../kernel/ui/EmptyState';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { MasteryBadge, MasteryBar } from '../../kernel/ui/MasteryBadge';
import { getCapacityToday, listKnowledgeStates, listTodayTasks } from './api';
import {
  extractKnowledgePointId,
  extractQuestionId,
  formatDateTime,
  percent,
  taskStatusLabel,
  taskTypeMeta,
} from './labels';
import './dashboard.css';

function greeting(): string {
  const hour = new Date().getHours();
  if (hour < 6) return '夜深了';
  if (hour < 11) return '早上好';
  if (hour < 14) return '中午好';
  if (hour < 18) return '下午好';
  return '晚上好';
}

export default function DashboardPage(): ReactElement {
  const { user, currentSpaceId, role, spaces } = useAuth();
  const [emptyHintDismissed, setEmptyHintDismissed] = useState(false);

  const currentStageTag = spaces.find(
    (item) => item.space.space_id === currentSpaceId,
  )?.space.stage_tag;

  const tasks = useAsyncData(listTodayTasks, [currentSpaceId]);
  const states = useAsyncData(listKnowledgeStates, [currentSpaceId]);
  const capacity = useAsyncData(getCapacityToday, [currentSpaceId]);
  const { names } = useKnowledgeNames(Boolean(currentSpaceId));

  const taskList = tasks.data ?? [];
  const doneCount = taskList.filter((task) => task.status === 'done').length;
  const openCount = taskList.filter(
    (task) => task.status !== 'done' && task.status !== 'cancelled',
  ).length;

  const stateList = [...(states.data?.items ?? [])].sort(
    (left, right) => right.mastery_prob - left.mastery_prob,
  );
  const trackedCount = stateList.filter((item) => item.independent_sample_count > 0).length;
  const averageMastery =
    stateList.length === 0
      ? 0
      : stateList.reduce((sum, item) => sum + item.mastery_prob, 0) / stateList.length;

  return (
    <div className="page">
      <header className="page__header">
        <div>
          <h1 className="page__title">
            {greeting()}
            {user?.display_name ? `，${user.display_name}` : ''}
          </h1>
          <p className="page__subtitle">
            {role ? `当前身份 ${role} · ` : ''}
            任务与配额由后端调度器给出，前端只负责展示与跳转。
          </p>
        </div>
        <div className="row">
          <Link to="/practice" className="btn btn--primary">
            开始练习
          </Link>
          <Link to="/questions" className="btn btn--ghost">
            浏览题库
          </Link>
        </div>
      </header>

      {!emptyHintDismissed &&
      !tasks.loading &&
      !tasks.error &&
      !states.loading &&
      !states.error &&
      taskList.length === 0 &&
      stateList.length === 0 ? (
        <div className="notice notice--warn dash-empty-hint" role="status">
          <div>
            <strong>当前空间还没有学习内容</strong>
            <p className="muted">
              {currentStageTag
                ? `你的空间学段是「${currentStageTag}」，该学段可能还没有导入题目或知识点。`
                : '还没有为当前空间导入题目或知识点。'}
              这不是系统故障——导入题目后即可开始练习与诊断。
            </p>
          </div>
          <div className="row">
            <Link to="/questions/import" className="btn btn--primary btn--sm">
              去导入题目
            </Link>
            <Link to="/settings" className="btn btn--ghost btn--sm">
              检查学段
            </Link>
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={() => setEmptyHintDismissed(true)}
              aria-label="关闭提示"
            >
              关闭
            </button>
          </div>
        </div>
      ) : null}

      <section className="dash-stats" aria-label="今日概览">
        <StatCard
          label="今日任务"
          value={String(taskList.length)}
          hint={taskList.length > 0 ? `${doneCount} 已完成 · ${openCount} 待办` : '还没有安排'}
        />
        <StatCard
          label="配额 / 剩余"
          value={
            capacity.data
              ? `${capacity.data.total}/${capacity.data.quota}`
              : capacity.loading
                ? '…'
                : '—'
          }
          hint={
            capacity.error ? (
              <span className="dash-stat__retry">
                配额接口暂不可用（不影响任务列表）
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={capacity.reload}
                  aria-label="重试加载今日配额"
                >
                  重试
                </button>
              </span>
            ) : capacity.data ? (
              `剩余 ${capacity.data.remaining} · 已用 ${capacity.data.used_minutes} 分钟`
            ) : (
              '正在读取容量账本'
            )
          }
        />
        <StatCard
          label="知识点状态"
          value={String(trackedCount)}
          hint={`平均掌握度 ${percent(averageMastery)}（含无证据知识点）`}
        />
      </section>

      <div className="grid-2">
        <section className="card">
          <div className="card__header">
            <h2 className="card__title">今日任务</h2>
            {taskList.length > 0 ? (
              <span className="muted">共 {taskList.length} 项</span>
            ) : null}
          </div>

          {tasks.loading ? <LoadingBlock label="加载今日任务…" /> : null}
          {!tasks.loading && tasks.error ? (
            <ErrorState
              error={tasks.error}
              title="今日任务加载失败"
              onRetry={tasks.reload}
              hint="若刚登录，请确认后端 /planning 模块已挂载且 space_id 有效。"
            />
          ) : null}
          {!tasks.loading && !tasks.error && taskList.length === 0 ? (
            <EmptyState
              glyph="🗓️"
              title="今天没有安排任务"
              description="调度器还没有为今天分配任务。可以先做一组自由练习，或稍后再看。"
              action={
                <Link to="/practice" className="btn btn--primary btn--sm">
                  自由练习
                </Link>
              }
            />
          ) : null}

          {taskList.length > 0 ? (
            <ul className="task-list">
              {taskList.map((task) => {
                const type = taskTypeMeta(task.task_type);
                const questionId = extractQuestionId(task.payload);
                const knowledgePointId = extractKnowledgePointId(task.payload);
                return (
                  <li key={task.task_id} className="task-item">
                    <div className="task-item__main">
                      <div className="row">
                        <span className={`badge badge--${type.tone}`}>{type.label}</span>
                        <span className="task-item__title">{task.title}</span>
                        {task.status === 'done' ? (
                          <span className="badge badge--outline">已完成</span>
                        ) : null}
                      </div>
                      <p className="task-item__meta">
                        {taskStatusLabel(task.status)} · {formatDateTime(task.due_at)}
                        {knowledgePointId
                          ? ` · ${knowledgeLabel(names, knowledgePointId)}`
                          : ''}
                      </p>
                    </div>
                    {questionId ? (
                      <Link
                        to={`/practice?questionId=${encodeURIComponent(questionId)}`}
                        className="btn btn--ghost btn--sm"
                      >
                        去做
                      </Link>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          ) : null}
        </section>

        <section className="card">
          <div className="card__header">
            <h2 className="card__title">学习状态</h2>
            {stateList.length > 0 ? (
              <span className="muted">五级状态 · 后验概率</span>
            ) : null}
          </div>

          {states.loading ? <LoadingBlock label="加载知识点状态…" /> : null}
          {!states.loading && states.error ? (
            <ErrorState
              error={states.error}
              title="知识点状态加载失败"
              onRetry={states.reload}
              hint="/attempts/states/knowledge 是账号级接口，仍需 space 上下文。"
            />
          ) : null}
          {!states.loading && !states.error && stateList.length === 0 ? (
            <EmptyState
              glyph="📈"
              title="还没有作答证据"
              description="做完第一道题后，这里会出现该知识点的掌握状态与证据条数。"
              action={
                <Link to="/practice" className="btn btn--primary btn--sm">
                  去做第一题
                </Link>
              }
            />
          ) : null}

          {stateList.length > 0 ? (
            <ul className="mastery-list">
              {stateList.slice(0, 8).map((state) => (
                <li key={state.knowledge_point_id} className="mastery-item">
                  <div className="spread">
                    <span className="mastery-item__name">
                      {knowledgeLabel(names, state.knowledge_point_id)}
                    </span>
                    <MasteryBadge level={state.mastery_level} size="sm" />
                  </div>
                  <MasteryBar probability={state.mastery_prob} />
                  <div className="spread mastery-item__meta">
                    <span>
                      独立证据 {state.independent_sample_count} 条
                      {state.provisional ? ' · 待复测确认' : ''}
                    </span>
                    <span>{percent(state.mastery_prob)}</span>
                  </div>
                </li>
              ))}
            </ul>
          ) : null}
        </section>
      </div>

      <section className="card dash-tip">
        <h2 className="card__title">口径说明</h2>
        <p className="card__subtitle">
          「掌握概率」是 Beta 后验的读时派生值，不是考试分数；只有 E1/E4/E5
          （独立、延迟复测、变式）计入独立证据条数，提示后作答（E2）与看过解析（E3）不计入。
        </p>
      </section>
    </div>
  );
}

function StatCard({
  label,
  value,
  hint,
}: {
  label: string;
  value: string;
  hint: ReactNode;
}): ReactElement {
  return (
    <div className="card dash-stat">
      <span className="stat__label">{label}</span>
      <span className="stat__value">{value}</span>
      <span className="dash-stat__hint">{hint}</span>
    </div>
  );
}