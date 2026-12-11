/**
 * B2 页面级回归：把 `ReportPage` **真的渲染一遍**（react-dom/server），
 * 断言统计卡最终文案，而不是只测 selectors 的中间值。
 *
 * 为什么必须有这一层：如果只测 `readEvidence` / `readMastery`，页面接线整段退回
 * 旧的 `countOf/percentOf` 也照样绿——「72% 和 8 正确出现在报告中」就无从证伪。
 *
 * 做法：mock 掉 `useAsyncData`（SSR 不跑 effect）与 `useAuth`，按 overview /
 * report / snapshots 的调用顺序喂结果。
 */
import { renderToStaticMarkup } from 'react-dom/server';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({ queue: [] as Array<Record<string, unknown>> }));

vi.mock('../../kernel/auth/useAuth', () => ({
  useAuth: () => ({ currentSpaceId: 'space-1' }),
}));

vi.mock('../../kernel/hooks/useAsyncData', () => ({
  useAsyncData: () =>
    state.queue.shift() ?? { data: null, error: null, loading: false, reload: () => undefined },
}));

vi.mock('./api', () => ({
  getGrowthOverview: vi.fn(),
  getGrowthReport: vi.fn(),
  listGrowthSnapshots: vi.fn(),
}));

import { ApiError } from '../../kernel/api/client';
import ReportPage from './ReportPage';
import { GROWTH_SNAPSHOT, GROWTH_WEEK_EMPTY, GROWTH_WEEK_WITH_DATA } from './fixtures';
import { formatMoment } from './labels';

interface CardState {
  data: unknown;
  error: ApiError | null;
  loading: boolean;
  reload: () => void;
}

function card(data: unknown, error: ApiError | null = null, loading = false): CardState {
  return { data, error, loading, reload: () => undefined };
}

function render(overview: CardState, report: CardState, snapshots: CardState): string {
  state.queue.length = 0;
  state.queue.push(overview as never, report as never, snapshots as never);
  const html = renderToStaticMarkup(<ReportPage />);
  state.queue.length = 0;
  return html;
}

/**
 * 统计卡：按**卡片标签**取 `data-state` 文案。
 *
 * 不用「按出现顺序取四个数字」——那样把四张卡对调顺序、或者把 72% 挪到「计划任务」
 * 上也照样绿。键是标签，值才是断言对象。
 */
function statValues(html: string): Record<string, string> {
  const found: Record<string, string> = {};
  for (const match of html.matchAll(
    /class="stat__label">([^<]*)<\/span><span class="stat__value" data-state="[a-z]+">([^<]*)</g,
  )) {
    found[match[1] ?? ''] = match[2] ?? '';
  }
  return found;
}

const FULL = { '证据条数（全部）': '12', 独立证据: '9', 掌握度: '72%', 计划任务: '8' };
const EMPTY = { '证据条数（全部）': '0', 独立证据: '0', 掌握度: '—', 计划任务: '0' };
const ALL_FAILED = {
  '证据条数（全部）': '加载失败',
  独立证据: '加载失败',
  掌握度: '加载失败',
  计划任务: '加载失败',
};

beforeEach(() => {
  state.queue.length = 0;
});

describe('ReportPage：72% 与 8 个计划真的渲染出来', () => {
  it('有数据的一周 → 全部 12 / 独立 9 / 72% / 8，分区正文同一组数字', () => {
    const html = render(
      card(GROWTH_WEEK_WITH_DATA),
      card(GROWTH_WEEK_WITH_DATA),
      card([GROWTH_SNAPSHOT]),
    );
    expect(statValues(html)).toEqual(FULL);
    // 分区正文也必须出现同一组数字：只断言 <dt> 标题的话，正文退化成 0 也能绿。
    expect(html).toContain('<dt>全部证据</dt><dd>12</dd>');
    expect(html).toContain('<dt>独立证据（E1/E4/E5）</dt><dd>9</dd>');
    expect(html).toContain('<dt>知识点个数</dt><dd>4</dd>');
    expect(html).toContain('<dt>平均掌握概率</dt><dd>72%</dd>');
    expect(html).toContain('<dt>计划任务</dt><dd>8</dd>');
    // 建议分区（GrowthReportResponse 独有）也要渲染，不能是「—」。
    expect(html).toContain('先把导数定义过一遍');
    expect(html).not.toContain('接口未返回该分区，不代表 0');
  });
});

describe('ReportPage：无数据 / 真实零 / 请求失败 三种显示互不相同', () => {
  it('空周（后端兜底 avg 0.0）→ 0 / 0 / — / 0', () => {
    const html = render(card(GROWTH_WEEK_EMPTY), card(GROWTH_WEEK_EMPTY), card([]));
    expect(statValues(html)).toEqual(EMPTY);
    expect(html).toContain('该周期暂无数据');
  });

  it('两个接口都 500 → 四张卡全部「加载失败」，整页不画假 0', () => {
    const boom = new ApiError({ status: 500, code: 'server_error', message: 'boom' });
    const html = render(card(null, boom), card(null, boom), card(null, boom));
    expect(statValues(html)).toEqual(ALL_FAILED);
    // 整页检查组：分区正文也不能把「失败」画成 0。
    expect(html).not.toContain('report-zero__value">0');
    expect(html).not.toContain('该周期暂无数据');
  });

  it('概览 500 但报告成功 → 统计卡取报告数据，并提示已回退', () => {
    const boom = new ApiError({ status: 500, code: 'server_error', message: 'boom' });
    const html = render(card(null, boom), card(GROWTH_WEEK_WITH_DATA), card([GROWTH_SNAPSHOT]));
    expect(statValues(html)).toEqual(FULL);
    expect(html).toContain('数字已回退到报告接口');
  });

  it('概览返回空对象但报告有数据 → 整体退到报告接口，数字仍在', () => {
    const html = render(card({}), card(GROWTH_WEEK_WITH_DATA), card([GROWTH_SNAPSHOT]));
    expect(statValues(html)).toEqual(FULL);
  });

  it('概览只回填了 evidence=0（局部对象）→ 不混用，整页统一取报告接口的 12', () => {
    const partial = { evidence: { total: 0, by_type: {} } };
    const html = render(card(partial), card(GROWTH_WEEK_WITH_DATA), card([GROWTH_SNAPSHOT]));
    // 关键：不能出现「卡片 0 / 分区 12」这种自相矛盾。
    expect(statValues(html)).toEqual(FULL);
    expect(html).toContain('<dt>全部证据</dt><dd>12</dd>');
    expect(html).not.toContain('<dd>0</dd>');
  });

  it('概览完整但缺 suggestions → 数字仍取概览，建议单独从报告补（建议没有数字孪生，不会自相矛盾）', () => {
    const { suggestions: _suggestions, ...overviewOnly } = GROWTH_WEEK_WITH_DATA;
    const html = render(card(overviewOnly), card(GROWTH_WEEK_WITH_DATA), card([]));
    expect(statValues(html)).toEqual(FULL);
    expect(html).toContain('先把导数定义过一遍，再做 5 道换元题。');
    expect(html).not.toContain('接口未返回该分区，不代表 0');
  });

  it('概览成功但报告 500 → 分区仍用概览数据；报告独有分区（建议）提示「加载失败」而不是「未返回」', () => {
    const boom = new ApiError({ status: 500, code: 'server_error', message: 'boom' });
    // overview 的真实响应没有 suggestions（那是 GrowthReportResponse 独有），
    // 所以这里必须先剔掉 fixture 里为「成功报告」用例准备的那条建议。
    const { suggestions: _suggestions, ...overviewOnly } = GROWTH_WEEK_WITH_DATA;
    const html = render(card(overviewOnly), card(null, boom), card([]));
    expect(statValues(html)).toEqual(FULL);
    // 分区正文取自概览（同一来源）；「建议」在概览里本就没有且报告请求失败 → 必须说清是失败。
    expect(html).toContain('报告接口加载失败，暂时无法显示该分区（不代表 0）');
    expect(html).not.toContain('接口未返回该分区，不代表 0');
  });

  it('快照信封读不懂（{total:0}）→ 「—」，且不打印「最近 0 条」', () => {
    const html = render(
      card(GROWTH_WEEK_WITH_DATA),
      card(GROWTH_WEEK_WITH_DATA),
      card({ total: 0 }),
    );
    expect(html).toContain('接口未返回该分区，不代表 0');
    expect(html).not.toContain('最近 0 条');
  });

  it('加载中 → 四张卡全部「…」', () => {
    const html = render(card(null, null, true), card(null, null, true), card(null, null, true));
    expect(Object.values(statValues(html))).toEqual(['…', '…', '…', '…']);
  });

  it('分区存在但一个字段都读不出（{evidence:{}}）→ 「—」，不是 0', () => {
    const drift = { evidence: {}, mastery: {}, tasks: {}, weak_points: [] };
    const html = render(card(drift), card(drift), card([]));
    expect(Object.values(statValues(html))).toEqual(['—', '—', '—', '—']);
    expect(html).toContain('接口未返回该分区，不代表 0');
    // 证据分区不能单独退化成 0（`{by_type:{}}` 也不能被当成「独立证据 0 条」）。
    expect(html).not.toContain('<dt>全部证据</dt><dd>0</dd>');
    expect(html).not.toContain('<dt>独立证据（E1/E4/E5）</dt><dd>0</dd>');
  });

  it('单条快照标题取自 period_start（不回退 created_at），并渲染 payload 里的数字', () => {
    const html = render(
      card(GROWTH_WEEK_WITH_DATA),
      card(GROWTH_WEEK_WITH_DATA),
      card([GROWTH_SNAPSHOT]),
    );
    // 不能写死「12/08」这类字面量：formatMoment 走 toLocaleString，CI 的 UTC runner
    // 会渲染成另一天。这里用同一个格式化函数算出期望值，断言的是「取了哪个字段」
    // （period_start 而不是 created_at），与时区无关。
    const snapshot = GROWTH_SNAPSHOT as { period_start: string; created_at: string };
    expect(html).toContain(formatMoment(snapshot.period_start));
    expect(html).not.toContain(formatMoment(snapshot.created_at));
    // 行内的三个数字也要读 payload：只断言标题的话，行里全是「—」也能绿。
    expect(html).toContain('证据 12 · 独立 9 · 掌握度 72%');
    expect(html).toContain('最近 1 条 · 上限 12');
  });

  it('快照用 {snapshots:[...]} 信封（GrowthSnapshotList）→ 照常渲染', () => {
    const html = render(
      card(GROWTH_WEEK_WITH_DATA),
      card(GROWTH_WEEK_WITH_DATA),
      card({ snapshots: [GROWTH_SNAPSHOT] }),
    );
    expect(html).toContain('证据 12 · 独立 9 · 掌握度 72%');
    expect(html).toContain('最近 1 条 · 上限 12');
  });

  it('两个接口都失败 → 分区正文也说「请求失败」，不写「接口未返回该分区」', () => {
    const boom = new ApiError({ status: 500, code: 'server_error', message: 'boom' });
    const html = render(card(null, boom), card(null, boom), card([]));
    expect(statValues(html)).toEqual(ALL_FAILED);
    expect(html).toContain('指标接口请求失败，无法显示该分区（不代表 0）');
    expect(html).not.toContain('接口未返回该分区，不代表 0');
  });

  it('快照确实是空数组 [] → 「0」+「还没有历史快照」，不套用「该周期暂无数据」', () => {
    const html = render(
      card(GROWTH_WEEK_WITH_DATA),
      card(GROWTH_WEEK_WITH_DATA),
      card([]),
    );
    expect(html).toContain('还没有历史快照');
    expect(html).toContain('最近 0 条 · 上限 12');
  });

  it('通用分区收到 {items:null}（形状漂移）→ 「—」+「接口未返回该分区」，不写「该周期暂无数据」', () => {
    // 回归点：`sectionEmptiness` 里那条 `items` 非数组 → missing 的守卫，删掉它不会让任何
    // 现有用例变红（变异测试里是唯一存活的变异体）。一旦失守，页面就把「读不出来」画成
    // 「确实是 0 条 · 该周期暂无数据」——正是 B2 要消灭的假零。这里拿通用分区（weak_points）
    // 走一遍完整渲染，等于给守卫上锁。
    // 「进步」分区在 fixture 里本来就是空数组（会合法渲染成 0 条），先填一条，
    // 免得它把「该周期暂无数据」带进页面、让下面的全局断言变成假阴性。
    const drifted = {
      ...GROWTH_WEEK_WITH_DATA,
      weak_points: { items: null },
      top_gains: [{ knowledge_point_id: 'kp-derivative', gain: 0.12 }],
    } as unknown as typeof GROWTH_WEEK_WITH_DATA;
    const html = render(card(drifted), card(drifted), card([GROWTH_SNAPSHOT]));
    expect(html).toContain('接口未返回该分区，不代表 0');
    expect(html).not.toContain('该周期暂无数据');
  });

  it('薄弱点带 attempts → 渲染「打开那次作答」并链到 /practice?questionId=…（Z8 追溯）', () => {
    const html = render(
      card(GROWTH_WEEK_WITH_DATA),
      card(GROWTH_WEEK_WITH_DATA),
      card([]),
    );
    expect(html).toContain('知识点 kp-deriv…');
    expect(html).toContain('掌握 21%');
    expect(html).toContain('独立 2');
    expect(html).toContain('最近一次作答 E2');
    expect(html).toContain('打开那次作答');
    expect(html).toContain(
      'href="/practice?questionId=q1w2e3r4-0000-4000-8000-000000000002"',
    );
  });

  it('薄弱点 attempts 为空 → 写「暂无可追溯作答」，不是 0 分（Z8 假零防线）', () => {
    const noTrace = {
      ...GROWTH_WEEK_WITH_DATA,
      weak_points: [
        {
          knowledge_point_id: 'kp-no-trace',
          mastery_prob: 0.2,
          independent_sample_count: 2,
          mastery_level: 'unmastered',
          attempts: [],
        },
      ],
    } as unknown as typeof GROWTH_WEEK_WITH_DATA;
    const html = render(card(noTrace), card(noTrace), card([]));
    expect(html).toContain('暂无可追溯作答');
    expect(html).not.toContain('打开那次作答');
  });

  it('快照 {items:null} → 「—」，不打印「最近 0 条」', () => {
    const html = render(
      card(GROWTH_WEEK_WITH_DATA),
      card(GROWTH_WEEK_WITH_DATA),
      card({ items: null }),
    );
    expect(html).toContain('接口未返回该分区，不代表 0');
    expect(html).not.toContain('最近 0 条');
  });
});