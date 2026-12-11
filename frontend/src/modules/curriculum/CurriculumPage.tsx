/**
 * 「从零学一个新主题」页面。
 *
 * 流程刻意做成四步可见：建主题 → 生成大纲 → 写入知识图谱 → 看学习顺序。
 * 每一步都能单独失败并单独重试，因为模型产出不可用是常态而不是异常。
 */
import { useCallback, useEffect, useState, type ReactElement } from 'react';
import { useNavigate } from 'react-router-dom';

import { ApiError } from '../../kernel/api/client';
import { useAuth } from '../../kernel/auth/useAuth';
import { stageLabel } from '../../kernel/stage';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { MasteryBadge } from '../../kernel/ui/MasteryBadge';
import { EmptyState } from '../../kernel/ui/EmptyState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { useToast } from '../../kernel/ui/Toast';
import {
  createTopic,
  fetchCourseNext,
  fetchStudyPath,
  generateOutline,
  listTopics,
  materializeTopic,
  type CourseNext,
  type CurriculumTopic,
  type Outline,
  type StudyPath,
} from './api';
import { handoffFor, masteryHint, startButtonLabel, stepLocator } from './path';
import CourseResumePanel from './ResumePanel';
import './curriculum.css';

/**
 * 学科下拉。键与后端 ``questions.subject`` 同口径（小写英文），
 * 加中文标签；``general`` 是「不分学科」的通用主题。
 */
const SUBJECT_OPTIONS: readonly { value: string; label: string }[] = [
  { value: 'math', label: '数学' },
  { value: 'chinese', label: '语文' },
  { value: 'english', label: '英语' },
  { value: 'physics', label: '物理' },
  { value: 'chemistry', label: '化学' },
  { value: 'biology', label: '生物' },
  { value: 'history', label: '历史' },
  { value: 'geography', label: '地理' },
  { value: 'politics', label: '道德与法治' },
  { value: 'science', label: '科学' },
  { value: 'general', label: '通用（不分学科）' },
];

export default function CurriculumPage(): ReactElement {
  const toast = useToast();
  const navigate = useNavigate();
  const { spaces, currentSpaceId } = useAuth();
  // B3 验收 1：学段只能来自当前学习空间，前端不再自己挑一个。
  const space = spaces.find((item) => item.space.space_id === currentSpaceId)?.space ?? null;
  const stageTag = space?.stage_tag ?? '';
  const [subject, setSubject] = useState('');
  const [topics, setTopics] = useState<CurriculumTopic[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [title, setTitle] = useState('');
  const [goal, setGoal] = useState('');
  const [active, setActive] = useState<CurriculumTopic | null>(null);
  const [outline, setOutline] = useState<Outline | null>(null);
  const [path, setPath] = useState<StudyPath | null>(null);
  // Z2/Z7：上次学到哪 + 材料定位 + 缺题原因，一次请求拿全，避免多处口径不一。
  const [next, setNext] = useState<CourseNext | null>(null);
  // 读不到主题列表时必须显式报错，不能落到「还没有学习主题」——那是在假装从零开始。
  const [listError, setListError] = useState<ApiError | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const result = await listTopics();
      setTopics(result.items);
      setListError(null);
    } catch (error) {
      setListError(error instanceof ApiError ? error : new ApiError({ status: 0, code: 'unexpected_error', message: errorMessage(error) }));
      toast.error(errorMessage(error));
    } finally {
      setLoading(false);
    }
  }, [toast]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const onCreate = async (): Promise<void> => {
    const trimmed = title.trim();
    if (!trimmed) {
      toast.error('先输入一个学习主题');
      return;
    }
    if (!stageTag) {
      toast.error('当前空间没有学段信息，无法创建课程');
      return;
    }
    if (!subject) {
      toast.error('先选一个学科');
      return;
    }
    setBusy('create');
    try {
      const topic = await createTopic({
        title: trimmed,
        stage_tag: stageTag,
        subject,
        goal: goal.trim() || null,
      });
      setTitle('');
      setGoal('');
      setActive(topic);
      setOutline(null);
      setPath(null);
      toast.success('主题已创建');
      await refresh();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const onGenerate = async (topic: CurriculumTopic): Promise<void> => {
    setBusy('generate');
    setActive(topic);
    setPath(null);
    try {
      const result = await generateOutline(topic.id);
      setOutline(result);
      toast.success(`已生成 ${result.nodes.length} 个知识点`);
      await refresh();
    } catch (error) {
      setOutline(null);
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const onMaterialize = async (topic: CurriculumTopic): Promise<void> => {
    setBusy('materialize');
    try {
      const result = await materializeTopic(topic.id);
      toast.success(
        `已写入 ${result.nodes_written} 个知识点、${result.edges_written} 条前置关系`,
      );
      await refresh();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const onShowPath = async (topic: CurriculumTopic): Promise<void> => {
    setBusy('path');
    try {
      const [result, nextStep] = await Promise.all([
        fetchStudyPath(topic.id),
        // 课程页的「继续上次」与材料定位都来自 next；它失败不应让整页路径消失。
        fetchCourseNext(topic.id).catch(() => null),
      ]);
      setPath(result);
      setNext(nextStep);
      // 起点按钮要带课程标题，先把当前主题记下来。
      setActive(topic);
    } catch (error) {
      // 别把上一个主题的路径留在面板上，让人以为它是刚点的这门课。
      setPath(null);
      setNext(null);
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const onStart = (node: StudyPath['nodes'][number], step: number): void => {
    if (!path || !active) return;
    const handoff = handoffFor(active.title, step, node);
    if (!handoff) {
      toast.error('这门主题缺少标题，暂时无法开始学习');
      return;
    }
    // 只做路由交接，会话由 tutor 侧创建（它负责 recent-session 记账）。
    navigate('/tutor', { state: handoff });
  };

  /** Z2：回到本人上次学的节点；读不到节点时直接回到那次会话。 */
  const onResume = (): void => {
    const resume = next?.resume;
    if (!resume) return;
    const node = path?.nodes.find((item) => item.code === resume.code);
    if (node && active) {
      const handoff = handoffFor(active.title, resume.position, node);
      if (handoff) {
        navigate('/tutor', { state: handoff });
        return;
      }
    }
    navigate(`/tutor/${resume.session_id}`);
  };

  return (
    <section className="curriculum">
      <header className="curriculum__head">
        <h1>从零学一个新主题</h1>
        <p className="curriculum__lede">
          输入任何你想学的东西，系统会拆成一张概念图，并排出「先学什么、再学什么」。
        </p>
      </header>

      <div className="curriculum__form">
        <div className="curriculum__stage">
          <span className="muted">学段</span>
          <strong>{stageTag ? stageLabel(stageTag) : '未设置'}</strong>
          <span className="muted">
            {stageTag
              ? '来自当前学习空间，课程内不可更改'
              : '当前空间没有学段信息，请先在空间设置里选择'}
          </span>
        </div>
        <input
          className="curriculum__input"
          placeholder="例如：傅里叶变换 / 日本战国史 / Kubernetes 网络"
          value={title}
          onChange={(event) => setTitle(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') void onCreate();
          }}
        />
        <select
          className="curriculum__input"
          aria-label="学科"
          value={subject}
          onChange={(event) => setSubject(event.target.value)}
        >
          <option value="">选择学科…</option>
          {SUBJECT_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
        <input
          className="curriculum__input"
          placeholder="可选：你想达到什么程度"
          value={goal}
          onChange={(event) => setGoal(event.target.value)}
        />
        <button
          type="button"
          className="curriculum__btn"
          disabled={busy === 'create' || !stageTag || !subject.trim()}
          onClick={() => void onCreate()}
        >
          {busy === 'create' ? '创建中…' : '创建主题'}
        </button>
      </div>

      {loading ? (
        <LoadingBlock label="正在读取主题…" />
      ) : listError ? (
        <ErrorState
          error={listError}
          title="主题列表读取失败"
          hint="这不代表你还没有主题；网络或后端恢复后点「重试」。"
          onRetry={() => void refresh()}
        />
      ) : topics.length === 0 ? (
        <EmptyState
          title="还没有学习主题"
          description="在上面输入一个你想学的主题，系统会帮你拆成从零开始的路线。"
          glyph="🧭"
        />
      ) : (
        <ul className="curriculum__list">
          {topics.map((topic) => (
            <li key={topic.id} className="curriculum__item">
              <div className="curriculum__item-main">
                <strong>{topic.title}</strong>
                <span className={`curriculum__status curriculum__status--${topic.status}`}>
                  {statusLabel(topic.status)}
                </span>
                {topic.error ? (
                  <span className="curriculum__error" title={topic.error}>
                    {topic.error.slice(0, 60)}
                  </span>
                ) : null}
              </div>
              <div className="curriculum__actions">
                <button
                  type="button"
                  className="curriculum__btn curriculum__btn--ghost"
                  disabled={busy !== null}
                  onClick={() => void onGenerate(topic)}
                >
                  生成大纲
                </button>
                <button
                  type="button"
                  className="curriculum__btn curriculum__btn--ghost"
                  disabled={busy !== null || topic.status === 'draft'}
                  onClick={() => void onMaterialize(topic)}
                >
                  写入图谱
                </button>
                <button
                  type="button"
                  className="curriculum__btn curriculum__btn--ghost"
                  disabled={busy !== null || topic.status === 'draft'}
                  onClick={() => void onShowPath(topic)}
                >
                  看学习顺序
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}

      {outline ? (
        <article className="curriculum__panel">
          <h2>
            {outline.title} · 共 {outline.nodes.length} 个知识点
            <small>（第 {outline.version} 版）</small>
          </h2>
          <ol className="curriculum__nodes">
            {outline.nodes.map((node) => (
              <li key={node.code}>
                <strong>{node.name}</strong>
                <span className="curriculum__difficulty">难度 {node.difficulty}</span>
                {node.summary ? <p>{node.summary}</p> : null}
                {node.prereqs.length > 0 ? (
                  <small>前置：{node.prereqs.join('、')}</small>
                ) : (
                  <small>起点，无前置</small>
                )}
              </li>
            ))}
          </ol>
        </article>
      ) : null}

      {path ? (
        <article className="curriculum__panel">
          <h2>
            学习顺序{active ? ` · ${active.title}` : ''}（共 {path.total} 步）
          </h2>
          <CourseResumePanel next={next} onResume={onResume} />
          {masteryHint(path) ? (
            <p className="curriculum__hint">{masteryHint(path)}</p>
          ) : null}
          <ol className="curriculum__path">
            {path.nodes.map((node, index) => {
              // 全部掌握时没有「起点」，但每节都可复习——不让用户无路可走。
              const allMastered = path.start_code === null;
              const isStart = node.code === path.start_code;
              const next = path.nodes[index + 1] ?? null;
              const noQuestions = node.question_count === 0;
              return (
                <li
                  key={node.code}
                  id={`node-${node.code}`}
                  className={isStart ? 'curriculum__path-item curriculum__path-item--start' : 'curriculum__path-item'}
                >
                  <span className="curriculum__step">{index + 1}</span>
                  <strong>{node.name}</strong>
                  <span className="curriculum__difficulty">第 {node.depth} 层</span>
                  {node.mastered ? (
                    <>
                      {/* 没有展示用等级时不画徽标：MasteryBadge 对 null 会回落成「未掌握」，
                          和旁边的「已掌握」自相矛盾。 */}
                      {node.mastery_level ? (
                        <MasteryBadge level={node.mastery_level} size="sm" />
                      ) : null}
                      <span className="curriculum__mastered" title="已读到本人掌握度">
                        已掌握
                      </span>
                    </>
                  ) : null}
                  {noQuestions ? (
                    <p className="curriculum__gap">
                      <span className="badge badge--sm badge--amber">暂无配套题</span>
                      {next ? (
                        <a className="curriculum__gap-link" href={`#node-${next.code}`}>
                          跳到下一节「{next.name}」
                        </a>
                      ) : (
                        <span className="muted">这是最后一节；可以先复习前面的节点，题目补齐后会出现在这里。</span>
                      )}
                    </p>
                  ) : null}
                  {isStart || allMastered ? (
                    <button
                      type="button"
                      className="curriculum__btn curriculum__btn--start"
                      onClick={() => onStart(node, index + 1)}
                      title={stepLocator(index + 1, node)}
                      aria-label={`${allMastered ? '复习' : startButtonLabel(path)}：第 ${index + 1} 步「${node.name}」`}
                    >
                      {allMastered ? '复习这一节' : startButtonLabel(path)}
                    </button>
                  ) : null}
                </li>
              );
            })}
          </ol>
        </article>
      ) : null}

      {active && !outline && !path ? (
        <p className="curriculum__hint">
          当前选中「{active.title}」。点「生成大纲」让 AI 拆解。
        </p>
      ) : null}
    </section>
  );
}

function statusLabel(status: CurriculumTopic['status']): string {
  switch (status) {
    case 'draft':
      return '待生成';
    case 'generating':
      return '生成中';
    case 'ready':
      return '已就绪';
    case 'failed':
      return '生成失败';
    default:
      return status;
  }
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    return error.message;
  }
  return error instanceof Error ? error.message : '操作失败，请重试';
}
