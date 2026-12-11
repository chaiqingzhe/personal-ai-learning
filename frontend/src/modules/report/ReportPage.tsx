/**
 * 学习报告页（成长报告）。
 *
 * 数据来源（全部只读后端，前端不重算）：
 * - ``GET /platform/growth/overview?period=week|month|day``
 * - ``GET /platform/growth/report?period=…``（overview + ``suggestions``）
 * - ``GET /platform/growth/snapshots?limit=12``
 *
 * 数字一律经 ``selectors.ts`` **直读后端字段**，并且严格区分三种情况：
 * 请求中 → ``…``；请求失败 → 「加载失败」（绝不写 0）；字段缺失 → 「—」；
 * 后端真的返回 0（例如本周期确实排了 0 个任务）→ 显示 ``0``。
 *
 * 为什么不用 ``labels.ts`` 的旧口径：那里曾用 ``countOf`` / ``percentOf``
 * 「猜字段名 + 兜底 0」，把「没数据」「请求失败」和「真实的 0」画成同一个 0。
 */
import { useState } from 'react';
import type { ReactElement } from 'react';

import { useAuth } from '../../kernel/auth/useAuth';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { getGrowthOverview, getGrowthReport, listGrowthSnapshots } from './api';
import type { GrowthPeriod, GrowthSectionKey } from './api';
import {
  formatMoment,
  isBackendDisabled,
  isRecord,
  normalizeSection,
  PERIOD_OPTIONS,
} from './labels';
import type { SectionShape } from './labels';
import {
  formatCount,
  formatPercent,
  hasCompleteMetrics,
  readEvidence,
  readMastery,
  readSnapshotItems,
  readSnapshotPeriod,
  readTasks,
  readWeakPointCount,
  statStateOf,
  statText,
} from './selectors';
import './report.css';

/** 报告六个分区：标题、口径说明与渲染顺序。 */
const SECTION_DEFS: ReadonlyArray<{
  key: GrowthSectionKey;
  title: string;
  subtitle: string;
  glyph: string;
}> = [
  {
    key: 'evidence',
    title: '证据',
    subtitle: '本期新增的作答证据：全部条数与其中的独立证据（E1/E4/E5）。',
    glyph: '🧾',
  },
  {
    key: 'mastery',
    title: '掌握度',
    subtitle: '知识点个数、平均掌握概率（Beta 后验读时派生值）与五级分布。',
    glyph: '📈',
  },
  {
    key: 'tasks',
    title: '任务',
    subtitle: '调度器本期分配的任务与完成情况。',
    glyph: '🗂️',
  },
  {
    key: 'weak_points',
    title: '薄弱点',
    subtitle: '掌握概率偏低且独立样本足够的知识点；后端每期最多返回 5 条。',
    glyph: '⚠️',
  },
  {
    key: 'top_gains',
    title: '进步',
    subtitle: '与上一张同周期快照相比，掌握度提升最多的知识点。',
    glyph: '🚀',
  },
  {
    key: 'suggestions',
    title: '行动建议',
    subtitle: '后端给出的确定性建议（只报告，不自动排任务）。',
    glyph: '💡',
  },
];

export default function ReportPage(): ReactElement {
  const { currentSpaceId } = useAuth();
  const [period, setPeriod] = useState<GrowthPeriod>('week');

  // 周期变化 → overview / report 重取；snapshots 与周期无关，只随 space 重取。
  const overview = useAsyncData(() => getGrowthOverview(period), [currentSpaceId, period]);
  const report = useAsyncData(() => getGrowthReport(period), [currentSpaceId, period]);
  const snapshots = useAsyncData(() => listGrowthSnapshots(12), [currentSpaceId]);

  const overviewDisabled = isBackendDisabled(overview.error);
  const reportDisabled = isBackendDisabled(report.error);
  const snapshotsDisabled = isBackendDisabled(snapshots.error);
  const anyDisabled = overviewDisabled || reportDisabled || snapshotsDisabled;

  const loading = overview.loading || report.loading;
  // 数字与分区**只取一个来源**，不做跨接口混用：混用会出现「卡片 0 / 分区 12」
  // 的自相矛盾（overview 返回局部 ``evidence:{total:0}``、report 返回完整数据时）。
  // 规则：overview 三个分区都读得出才用它；否则整体退到 report；两者都读不出才退回
  // 「有数据但读不懂」的那个对象（显示「—」），一个都没有才算失败。
  const source = hasCompleteMetrics(overview.data)
    ? overview.data
    : hasCompleteMetrics(report.data)
      ? report.data
      : (overview.data ?? report.data ?? null);
  const sourceIsOverview = source !== null && source === overview.data;
  const failed = !loading && source === null && (overview.error !== null || report.error !== null);
  // 分区正文的「接口未返回该分区」在两种情况下是错的：报告接口失败（那是请求失败），
  // 以及两个接口都失败（页面已经显示「加载失败」，正文不能再谎称「未返回」）。
  const sectionHint =
    sourceIsOverview && !report.loading && report.error !== null
      ? '报告接口加载失败，暂时无法显示该分区（不代表 0）'
      : source === null && (overview.error !== null || report.error !== null)
        ? '指标接口请求失败，无法显示该分区（不代表 0）'
        : null;

  const evidence = readEvidence(source?.evidence);
  const mastery = readMastery(source?.mastery);
  const tasks = readTasks(source?.tasks);
  // 角标与正文同源，否则会出现标题「5 个」配正文「—」的自相矛盾。
  const weakCount = readWeakPointCount(source?.weak_points);

  const snapshotItems = readSnapshotItems(snapshots.data);
  const snapshotList = snapshotItems === null ? [] : snapshotItems.slice(0, 12);
  const periodLabel = PERIOD_OPTIONS.find((option) => option.value === period)?.label ?? period;

  const reloadAll = (): void => {
    overview.reload();
    report.reload();
    snapshots.reload();
  };

  return (
    <div className="page">
      <header className="page__header">
        <div>
          <h1 className="page__title">学习报告</h1>
          <p className="page__subtitle">
            {periodLabel}的成长报告 · 数据来自 <code>/platform/growth</code>
            ，前端只做展示，指标口径由后端决定。
          </p>
        </div>
        <div className="row">
          <div className="report-periods" role="group" aria-label="报告周期">
            {PERIOD_OPTIONS.map((option) => (
              <button
                key={option.value}
                type="button"
                className={`report-period${period === option.value ? ' report-period--active' : ''}`}
                aria-pressed={period === option.value}
                title={option.hint}
                onClick={() => setPeriod(option.value)}
              >
                {option.label}
              </button>
            ))}
          </div>
          <button type="button" className="btn btn--ghost" onClick={reloadAll}>
            刷新
          </button>
        </div>
      </header>

      {anyDisabled ? (
        <div className="notice notice--warn" role="status">
          <strong>后端未启用：/platform/growth 接口暂不可用</strong>
          <span>
            overview / report / snapshots 至少一个返回 404 或 403（后端模块未挂载，或当前账号没有
            platform 权限）。此时不会把「查不到」写成 0：哪个接口不可用，对应位置就显示「加载失败」
            或「—」；仍可用的接口照常显示真实数字。接口上线后刷新即可看到完整数据。
          </span>
        </div>
      ) : null}

      <section className="report-stats" aria-label="本期概览">
        <StatCard
          label="证据条数（全部）"
          value={evidence.total}
          format={formatCount}
          hint="本周期新增的作答证据总数，含看过解析的辅助证据。"
          loading={loading}
          failed={failed}
        />
        <StatCard
          label="独立证据"
          value={evidence.independent}
          format={formatCount}
          hint="只统计 E1/E4/E5：没有提示、没有看解析的独立作答。"
          loading={loading}
          failed={failed}
        />
        <StatCard
          label="掌握度"
          value={mastery.avgProb}
          format={formatPercent}
          hint={
            mastery.pointCount === 0
              ? '尚无知识点掌握状态，接口返回的 0.0 是兜底值，故显示「—」。'
              : '纳入统计知识点的平均掌握概率，不是考试分数。'
          }
          loading={loading}
          failed={failed}
        />
        <StatCard
          label="计划任务"
          value={tasks.planned}
          format={formatCount}
          hint={
            tasks.planned === 0
              ? '本周期确实没有排任务（这是真实的 0，不是缺数据）。'
              : '调度器本周期分配的任务数。'
          }
          loading={loading}
          failed={failed}
        />
      </section>

      {!overview.loading && overview.error && !overviewDisabled && source === report.data ? (
        <p className="report-inline-warn">
          概览接口暂不可用（{overview.error.message}），数字已回退到报告接口。
        </p>
      ) : null}

      {report.loading ? (
        <section className="card">
          <LoadingBlock label="正在生成学习报告…" />
        </section>
      ) : null}

      {!report.loading && report.error ? (
        <ErrorState
          error={report.error}
          title="学习报告加载失败"
          onRetry={report.reload}
          hint={
            reportDisabled
              ? '后端未启用：/platform/growth/report 返回 404/403。下方分区显示「—」，接口挂载后会自动出现数据。'
              : '请求失败时不上报 0，避免把「没查到」误读成「这周 0 条」；可稍后重试。'
          }
        />
      ) : null}

      <div className="grid-2">
        {SECTION_DEFS.map((section) => (
          <section className="card report-card" key={section.key}>
            <div className="card__header">
              <h2 className="card__title">
                <span className="report-card__glyph" aria-hidden="true">
                  {section.glyph}
                </span>
                {section.title}
              </h2>
              {section.key === 'weak_points' && weakCount !== null ? (
                <span className="muted" title="后端每期最多返回 5 条薄弱点">
                  {weakCount} 个{weakCount >= 5 ? '（上限 5）' : ''}
                </span>
              ) : null}
            </div>
            <p className="card__subtitle">{section.subtitle}</p>
            {report.loading ? (
              <p className="report-pending">正在汇总…</p>
            ) : (
              <SectionBody
                sectionKey={section.key}
                section={
                  // 「行动建议」只存在于 GrowthReportResponse，overview 里没有；它也没有
                  // 任何数字孪生（没有计数角标），所以可以安全地从 report 补一条，
                  // 不会造成「卡片 12 / 分区 0」那种自相矛盾。其余分区严格同源。
                  section.key === 'suggestions'
                    ? (report.data?.suggestions ?? source?.suggestions)
                    : source?.[section.key]
                }
                hint={sectionHint}
              />
            )}
          </section>
        ))}
      </div>

      <section className="card">
        <div className="card__header">
          <h2 className="card__title">历史快照</h2>
          {!snapshots.loading && !snapshots.error && snapshotItems !== null ? (
            <span className="muted">最近 {snapshotList.length} 条 · 上限 12</span>
          ) : null}
        </div>
        <p className="card__subtitle">
          每次快照是当时的指标切片（<code>/platform/growth/snapshots?limit=12</code>），
          标题直接取 <code>period_start</code>，用于对比周期间变化。
        </p>

        {snapshots.loading ? <LoadingBlock label="加载历史快照…" /> : null}
        {!snapshots.loading && snapshots.error ? (
          <ErrorState
            error={snapshots.error}
            title="历史快照加载失败"
            onRetry={snapshots.reload}
            hint={
              snapshotsDisabled
                ? '后端未启用：/platform/growth/snapshots 返回 404/403，接口挂载后会自动出现。'
                : '可稍后重试；不影响上方报告内容。'
            }
          />
        ) : null}
        {!snapshots.loading && !snapshots.error ? (
          snapshotItems === null ? (
            // 快照接口返回了、但信封形状读不懂（`{items:null}` / `{total:0}` / 换了字段名）：
            // 这是「未知」，不是「0 条」。`{items: []}` 才是真的 0 条。
            <EmptyBody emptiness="missing" />
          ) : snapshotList.length === 0 ? (
            <EmptyBody
              emptiness="zero"
              zeroText="还没有历史快照；后端生成第一张后会出现在这里。"
            />
          ) : (
            <ul className="report-list">
              {snapshotList.map((item, index) => (
                <SnapshotRow key={`snapshot-${index}`} item={item} index={index} />
              ))}
            </ul>
          )
        ) : null}
      </section>

      <section className="card report-tip">
        <h2 className="card__title">口径说明</h2>
        <p className="card__subtitle">
          报告由后端按周期聚合：证据条数是六档（E1–E6）之和，其中「独立证据」单独按 E1/E4/E5
          统计（看过提示/解析的作答不计入）；掌握度是 Beta 后验的读时派生值而非考试分数；
          前端不重算任何指标，也不把「字段缺失」或「请求失败」写成 0——缺失显示「—」，失败显示「加载失败」。
          404/403 通常意味着 <code>/platform/growth</code> 尚未挂载，不是前端故障。
        </p>
      </section>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* 统计卡                                                                      */
/* -------------------------------------------------------------------------- */

function StatCard({
  label,
  value,
  format,
  hint,
  loading,
  failed,
}: {
  label: string;
  value: number | null;
  format: (input: number | null) => string;
  hint: string;
  loading: boolean;
  failed: boolean;
}): ReactElement {
  const state = statStateOf(loading, failed, value);
  const text = statText(state, value, format);
  const tone =
    state === 'error' ? ' report-stat--error' : state === 'empty' ? ' report-stat--empty' : '';
  return (
    <div className={`card report-stat${tone}`}>
      <span className="stat__label">{label}</span>
      <span className="stat__value" data-state={state}>
        {text}
      </span>
      <span className="report-stat__hint">{hint}</span>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* 分区渲染                                                                    */
/* -------------------------------------------------------------------------- */

/**
 * 分区的空态：「缺失」画「—」，「确实是空集合」画 0。
 * 注意：对象存在但一个可读字段都没有（``{}`` / 形状漂移）也算「缺失」——
 * 读不出数字时画 0 只是另一种假零。
 */
function sectionEmptiness(section: unknown): 'missing' | 'zero' {
  if (section === null || section === undefined) return 'missing';
  if (isRecord(section)) {
    if (Object.keys(section).length === 0) return 'missing';
    // ``{items: null}`` / ``{items: {}}``：字段在、但一条可读记录都没有 → 未知，不是「0 条」。
    if ('items' in section && !Array.isArray(section.items)) return 'missing';
  }
  return 'zero';
}

/**
 * 分区正文：三个数字分区走字段直读（evidence / mastery / tasks），
 * 其余（weak_points / top_gains / suggestions）走通用归一。
 */
function SectionBody({
  sectionKey,
  section,
  hint = null,
}: {
  sectionKey: GrowthSectionKey | null;
  section: unknown;
  hint?: string | null;
}): ReactElement {
  if (sectionKey === 'evidence') return <EvidenceBody section={section} hint={hint} />;
  if (sectionKey === 'mastery') return <MasteryBody section={section} hint={hint} />;
  if (sectionKey === 'tasks') return <TasksBody section={section} hint={hint} />;
  if (sectionKey === 'weak_points' || sectionKey === 'top_gains') {
    return <TraceBody section={section} hint={hint} />;
  }

  const shape: SectionShape = normalizeSection(section);
  if (shape.kind === 'empty') return <EmptyBody emptiness={sectionEmptiness(section)} hint={hint} />;
  return <ShapeBody shape={shape} />;
}

function EmptyBody({
  emptiness,
  hint = null,
  zeroText = '该周期暂无数据',
}: {
  emptiness: 'missing' | 'zero';
  hint?: string | null;
  /** 「确实是 0 条」时的说明：快照不是周期数据，不能复用「该周期暂无数据」。 */
  zeroText?: string;
}): ReactElement {
  const text =
    emptiness === 'missing'
      ? (hint ?? '接口未返回该分区，不代表 0')
      : zeroText;
  return (
    <div className="report-zero">
      <span className="report-zero__value">{emptiness === 'missing' ? '—' : '0'}</span>
      <span className="report-zero__hint">{text}</span>
    </div>
  );
}

function ShapeBody({ shape }: { shape: SectionShape }): ReactElement {
  if (shape.kind === 'empty') return <EmptyBody emptiness="missing" />;

  if (shape.kind === 'scalar') {
    return (
      <div className="report-metric">
        <span className="report-metric__value">{shape.value}</span>
        <span className="report-metric__label">{shape.label}</span>
      </div>
    );
  }

  if (shape.kind === 'entries') {
    return (
      <dl className="report-entries">
        {shape.entries.map((entry) => (
          <div className="report-entry" key={entry.key}>
            <dt>{entry.label}</dt>
            <dd>{entry.value}</dd>
          </div>
        ))}
      </dl>
    );
  }

  return (
    <ul className="report-list">
      {shape.items.map((item) => (
        <li className="report-item" key={item.key}>
          <div className="row">
            <span className="report-item__title">{item.title}</span>
            {item.tags.map((tag) => (
              <span className={`badge badge--sm badge--${tag.tone}`} key={tag.key}>
                {tag.label}
              </span>
            ))}
          </div>
          {item.detail ? <p className="report-item__meta">{item.detail}</p> : null}
        </li>
      ))}
    </ul>
  );
}

/**
 * 薄弱点 / 进步：后端带 `attempts` 时逐条给出「点开那次作答」的入口。
 *
 * Z8 追溯约定：`attempts[*]` 由后端 `/platform/growth/*` 回挂（本期窗口优先，
 * 无窗口证据时退回最近一条）。没有证据时显示「暂无可追溯」，**不是**画 0 分。
 */
interface TraceAttempt {
  attemptId: string;
  questionId: string;
  evidenceType: string;
  createdAt: string;
}

interface TracePoint {
  key: string;
  kpId: string;
  prob: number | null;
  independent: number | null;
  attempts: TraceAttempt[];
}

function shortId(value: string): string {
  return value.length > 8 ? `${value.slice(0, 8)}…` : value;
}

function readTraceAttempts(raw: unknown): TraceAttempt[] {
  if (!Array.isArray(raw)) return [];
  const out: TraceAttempt[] = [];
  for (const entry of raw) {
    if (!isRecord(entry)) continue;
    const attemptId = typeof entry.attempt_id === 'string' ? entry.attempt_id : '';
    const questionId = typeof entry.question_id === 'string' ? entry.question_id : '';
    if (!attemptId || !questionId) continue;
    out.push({
      attemptId,
      questionId,
      evidenceType: typeof entry.evidence_type === 'string' ? entry.evidence_type : '—',
      createdAt: typeof entry.created_at === 'string' ? entry.created_at : '',
    });
  }
  return out;
}

function readTracePoints(section: unknown): TracePoint[] | null {
  if (!Array.isArray(section)) return null;
  const out: TracePoint[] = [];
  section.forEach((entry, index) => {
    if (!isRecord(entry)) return;
    const kpId = typeof entry.knowledge_point_id === 'string' ? entry.knowledge_point_id : '';
    if (!kpId) return;
    out.push({
      key: `${kpId}-${index}`,
      kpId,
      prob: typeof entry.mastery_prob === 'number' ? entry.mastery_prob : null,
      independent:
        typeof entry.independent_sample_count === 'number'
          ? entry.independent_sample_count
          : null,
      attempts: readTraceAttempts(entry.attempts),
    });
  });
  return out;
}

function TraceBody({ section, hint = null }: { section: unknown; hint?: string | null }): ReactElement {
  const points = readTracePoints(section);
  if (points === null) return <EmptyBody emptiness={sectionEmptiness(section)} hint={hint} />;
  if (points.length === 0) return <EmptyBody emptiness="zero" />;
  return (
    <ul className="report-list">
      {points.map((point) => {
        const latest = point.attempts[0];
        return (
          <li className="report-item" key={point.key}>
            <div className="row">
              <span className="report-item__title">知识点 {shortId(point.kpId)}</span>
              {point.prob !== null ? (
                <span className="badge badge--sm badge--amber">
                  掌握 {Math.round(point.prob * 100)}%
                </span>
              ) : null}
              {point.independent !== null ? (
                <span className="badge badge--sm badge--sky">独立 {point.independent}</span>
              ) : null}
            </div>
            {latest ? (
              <p className="report-item__meta">
                最近一次作答 {latest.evidenceType} · {formatMoment(latest.createdAt)} ·{' '}
                <a href={`/practice?questionId=${encodeURIComponent(latest.questionId)}`}>
                  打开那次作答
                </a>
                {point.attempts.length > 1
                  ? `（共 ${point.attempts.length} 条可追溯）`
                  : ''}
              </p>
            ) : (
              <p className="report-item__meta">
                该知识点暂无可追溯作答（不是 0 分；可能是证据尚未关联到知识点）。
              </p>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** 证据分区：全部 / 独立 / 按类型分桶。 */
function EvidenceBody({ section, hint = null }: { section: unknown; hint?: string | null }): ReactElement {
  const evidence = readEvidence(section);
  if (evidence.total === null && evidence.independent === null) {
    // 读不出任何数字时只能说「缺失」；画 0 会把形状漂移伪装成「这周 0 条证据」。
    return <EmptyBody emptiness="missing" hint={hint} />;
  }
  const buckets = Object.entries(evidence.byType);
  return (
    <>
      <dl className="report-entries">
        <div className="report-entry">
          <dt>全部证据</dt>
          <dd>{formatCount(evidence.total)}</dd>
        </div>
        <div className="report-entry">
          <dt>独立证据（E1/E4/E5）</dt>
          <dd>{formatCount(evidence.independent)}</dd>
        </div>
      </dl>
      {buckets.length > 0 ? (
        <p className="report-item__meta">
          按类型：{buckets.map(([code, count]) => `${code} ${count}`).join(' · ')}
        </p>
      ) : null}
    </>
  );
}

/** 掌握度分区：个数 / 平均概率 / 五级分布，全部直读。 */
function MasteryBody({ section, hint = null }: { section: unknown; hint?: string | null }): ReactElement {
  const mastery = readMastery(section);
  if (mastery.pointCount === null && mastery.avgProb === null) {
    return <EmptyBody emptiness="missing" hint={hint} />;
  }
  const levels = Object.entries(mastery.levelCounts);
  return (
    <>
      <dl className="report-entries">
        <div className="report-entry">
          <dt>知识点个数</dt>
          <dd>{formatCount(mastery.pointCount)}</dd>
        </div>
        <div className="report-entry">
          <dt>平均掌握概率</dt>
          <dd>{formatPercent(mastery.avgProb)}</dd>
        </div>
      </dl>
      {levels.length > 0 ? (
        <p className="report-item__meta">
          五级分布：{levels.map(([level, count]) => `${level} ${count}`).join(' · ')}
        </p>
      ) : null}
      {mastery.pointCount === 0 ? (
        <p className="report-item__meta">
          还没有任何知识点状态：后端把 <code>avg_mastery_prob</code> 兜底成 0.0，因此这里显示「—」而不是 0%。
        </p>
      ) : null}
    </>
  );
}

/** 任务分区：计划 / 完成 / 已用时长；``0`` 在这里是真实值。 */
function TasksBody({ section, hint = null }: { section: unknown; hint?: string | null }): ReactElement {
  const tasks = readTasks(section);
  if (tasks.planned === null && tasks.done === null) {
    return <EmptyBody emptiness="missing" hint={hint} />;
  }
  return (
    <dl className="report-entries">
      <div className="report-entry">
        <dt>计划任务</dt>
        <dd>{formatCount(tasks.planned)}</dd>
      </div>
      <div className="report-entry">
        <dt>已完成</dt>
        <dd>{formatCount(tasks.done)}</dd>
      </div>
      <div className="report-entry">
        <dt>累计已用时长</dt>
        <dd>{tasks.usedMinutes === null ? '—' : `${tasks.usedMinutes} 分钟`}</dd>
      </div>
    </dl>
  );
}

/** 快照行：标题只认 ``period_start``，不猜 ``created_at`` / ``snapshot_date``。 */
function SnapshotRow({ item, index }: { item: unknown; index: number }): ReactElement {
  const { periodStart, periodType } = readSnapshotPeriod(item);
  const payload = isRecord(item) && isRecord(item.payload) ? item.payload : null;
  const evidence = readEvidence(payload?.evidence);
  const mastery = readMastery(payload?.mastery);
  return (
    <li className="report-item">
      <div className="row">
        <span className="report-item__title">
          {periodStart === null ? `第 ${index + 1} 条` : formatMoment(periodStart)}
        </span>
        {periodType === null ? null : (
          <span className="badge badge--sm badge--outline">{periodType}</span>
        )}
      </div>
      <p className="report-item__meta">
        证据 {formatCount(evidence.total)} · 独立 {formatCount(evidence.independent)} · 掌握度{' '}
        {formatPercent(mastery.avgProb)}
      </p>
    </li>
  );
}