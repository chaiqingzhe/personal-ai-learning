/**
 * B2 回归：成长报告的字段直读与「三态」（无数据 / 真实零 / 请求失败）。
 *
 * 这些断言直接对应验收条：
 * - 「72% 和 8 个计划正确出现在报告中」；
 * - 「无数据、真实零和请求失败显示不同」。
 */
import { describe, expect, it } from 'vitest';

import { GROWTH_SNAPSHOT, GROWTH_WEEK_EMPTY, GROWTH_WEEK_WITH_DATA } from './fixtures';
import { INDEPENDENT_TYPES } from '../practice/evidence';
import {
  formatCount,
  formatPercent,
  hasCompleteMetrics,
  INDEPENDENT_EVIDENCE_TYPES,
  readEvidence,
  readMastery,
  readSnapshotItems,
  readSnapshotPeriod,
  readTasks,
  readWeakPointCount,
  statStateOf,
  statText,
} from './selectors';

describe('fixture 形状：照抄后端而不是照抄想象', () => {
  it('五级档位码 = estimator.py 的 unmastered/preliminary/basic/proficient/transfer', () => {
    expect(Object.keys(GROWTH_WEEK_WITH_DATA.mastery.level_counts)).toEqual([
      'unmastered',
      'preliminary',
      'basic',
      'proficient',
      'transfer',
    ]);
  });

  it('weak_points 元素字段 = GrowthWeakPoint（无 title 之类自造字段）', () => {
    expect(Object.keys(GROWTH_WEEK_WITH_DATA.weak_points[0]).sort()).toEqual([
      'attempts',
      'independent_sample_count',
      'knowledge_point_id',
      'mastery_level',
      'mastery_prob',
    ]);
  });
});

describe('readMastery：直读 avg_mastery_prob，不把兜底 0.0 当掌握度 0%', () => {
  it('有 4 个知识点、平均 0.72 → 展示 72%', () => {
    const mastery = readMastery(GROWTH_WEEK_WITH_DATA.mastery);
    expect(mastery.pointCount).toBe(4);
    expect(mastery.avgProb).toBe(0.72);
    expect(formatPercent(mastery.avgProb)).toBe('72%');
  });

  it('count === 0 时后端写死 0.0：avgProb 必须是 null（显示「—」），不是 0', () => {
    const mastery = readMastery(GROWTH_WEEK_EMPTY.mastery);
    expect(mastery.pointCount).toBe(0);
    expect(mastery.avgProb).toBeNull();
    expect(formatPercent(mastery.avgProb)).toBe('—');
  });

  it('分区整体缺失 → 全 null，不编造 0', () => {
    const mastery = readMastery(undefined);
    expect(mastery.avgProb).toBeNull();
    expect(mastery.pointCount).toBeNull();
  });

  it('越界/非数字的 avg_mastery_prob 视为脏数据（null），不夹取成 0 或 100', () => {
    expect(readMastery({ count: 2, avg_mastery_prob: 1.4 }).avgProb).toBeNull();
    expect(readMastery({ count: 2, avg_mastery_prob: 'abc' }).avgProb).toBeNull();
    // 0 是合法比率：有知识点时 0.0 就是真的 0。
    expect(readMastery({ count: 2, avg_mastery_prob: 0 }).avgProb).toBe(0);
    expect(formatPercent(0)).toBe('0%');
  });
});

describe('readEvidence：全部 vs 独立证据分开统计', () => {
  it('total=12、E1+E4+E5=9 → independent=9', () => {
    const evidence = readEvidence(GROWTH_WEEK_WITH_DATA.evidence);
    expect(evidence.total).toBe(12);
    expect(evidence.independent).toBe(9);
    expect(evidence.byType.E3).toBe(1);
  });

  it('空周：total=0 且 independent=0（真实零，不是缺失）', () => {
    const evidence = readEvidence(GROWTH_WEEK_EMPTY.evidence);
    expect(evidence.total).toBe(0);
    expect(evidence.independent).toBe(0);
    expect(formatCount(evidence.total)).toBe('0');
  });

  it('by_type 缺失 → independent 为 null（不能假装 0 条独立证据）', () => {
    const evidence = readEvidence({ total: 5 });
    expect(evidence.total).toBe(5);
    expect(evidence.independent).toBeNull();
  });

  it('by_type 是空对象 → independent 仍为 null（空对象≠真的 0 条）', () => {
    const evidence = readEvidence({ by_type: {} });
    expect(evidence.independent).toBeNull();
    expect(evidence.total).toBeNull();
  });

  it('by_type 全 0 档位 → independent=0，这是真实的 0', () => {
    const evidence = readEvidence({ total: 0, by_type: { E1: 0, E4: 0, E5: 0 } });
    expect(evidence.independent).toBe(0);
  });

  it('by_type 只有部分独立档位 → 只加出现的档位（缺键 = 没这类证据）', () => {
    const evidence = readEvidence({ total: 6, by_type: { E1: 6 } });
    expect(evidence.independent).toBe(6);
  });

  it('by_type 只有非独立档位（E2/E3/E6）→ independent=0，不把辅助证据算成独立', () => {
    const evidence = readEvidence({ total: 4, by_type: { E3: 4 } });
    expect(evidence.independent).toBe(0);
  });

  it('by_type 只有未知档位码（契约漂移）→ independent=null，不伪装成 0', () => {
    const evidence = readEvidence({ total: 3, by_type: { X9: 3 } });
    expect(evidence.independent).toBeNull();
  });

  it('by_type 里的非数字值按缺键处理（不会被 sum 成 NaN）', () => {
    const evidence = readEvidence({ total: 2, by_type: { E1: 'abc' } });
    expect(evidence.independent).toBeNull();
    // 数字字符串是合法的（历史快照 payload 会这么存）。
    expect(readEvidence({ total: 2, by_type: { E1: '2' } }).independent).toBe(2);
  });

  it('独立证据类型与 practice/evidence.ts 的 INDEPENDENT_TYPES 不漂移', () => {
    expect([...INDEPENDENT_EVIDENCE_TYPES]).toEqual([...INDEPENDENT_TYPES]);
  });
});

describe('readTasks：planned 的 0 是真实值', () => {
  it('计划 8 个任务 → 展示 8', () => {
    const tasks = readTasks(GROWTH_WEEK_WITH_DATA.tasks);
    expect(tasks.planned).toBe(8);
    expect(formatCount(tasks.planned)).toBe('8');
    expect(tasks.done).toBe(5);
    expect(tasks.usedMinutes).toBe(90);
  });

  it('空周 planned=0 显示 0（不是「—」）', () => {
    const tasks = readTasks(GROWTH_WEEK_EMPTY.tasks);
    expect(tasks.planned).toBe(0);
    expect(formatCount(tasks.planned)).toBe('0');
  });

  it('字段缺失 → null，显示「—」', () => {
    expect(readTasks({}).planned).toBeNull();
    expect(formatCount(null)).toBe('—');
  });

  it('小数 / 负数计数是脏数据 → null（不做 Math.trunc，也不夹成 0）', () => {
    expect(readTasks({ planned: 2.9 }).planned).toBeNull();
    expect(readTasks({ planned: -3 }).planned).toBeNull();
    expect(readTasks({ planned: '8' }).planned).toBe(8);
  });
});

describe('三态：无数据 / 真实零 / 请求失败 必须显示不同', () => {
  it('请求失败 → 「加载失败」，绝不显示 0', () => {
    const state = statStateOf(false, true, null);
    expect(state).toBe('error');
    expect(statText(state, null, formatCount)).toBe('加载失败');
  });

  it('请求失败优先于「无数据」：避免用「—」掩盖失败', () => {
    expect(statStateOf(false, true, null)).toBe('error');
    expect(statStateOf(false, true, 0)).toBe('error');
  });

  it('无数据 → 「—」', () => {
    const state = statStateOf(false, false, null);
    expect(state).toBe('empty');
    expect(statText(state, null, formatPercent)).toBe('—');
  });

  it('真实零 → 「0」/「0%」', () => {
    expect(statText(statStateOf(false, false, 0), 0, formatCount)).toBe('0');
    expect(statText(statStateOf(false, false, 0), 0, formatPercent)).toBe('0%');
  });

  it('加载中 → 「…」，此时不渲染任何数字', () => {
    expect(statText(statStateOf(true, false, null), null, formatCount)).toBe('…');
    expect(statText(statStateOf(true, false, 8), 8, formatCount)).toBe('…');
  });

  it('三种状态互不相同', () => {
    const noData = statText(statStateOf(false, false, null), null, formatCount);
    const realZero = statText(statStateOf(false, false, 0), 0, formatCount);
    const failure = statText(statStateOf(false, true, null), null, formatCount);
    expect(new Set([noData, realZero, failure]).size).toBe(3);
  });
});

describe('readSnapshotPeriod：只认 period_start', () => {
  it('period_start 原样读出，period_type 一并带出', () => {
    const snapshot = readSnapshotPeriod(GROWTH_SNAPSHOT);
    expect(snapshot.periodStart).toBe('2026-12-07T16:00:00Z');
    expect(snapshot.periodType).toBe('week');
  });

  it('只有 created_at 时不猜：periodStart 为 null', () => {
    const snapshot = readSnapshotPeriod({ created_at: '2026-12-08T15:00:00Z' });
    expect(snapshot.periodStart).toBeNull();
  });
});

describe('readSnapshotItems：读不懂的信封不能被当成「0 条」', () => {
  it('{items: [...]} → 原数组', () => {
    expect(readSnapshotItems({ items: [GROWTH_SNAPSHOT] })).toHaveLength(1);
  });

  it('顶层数组 → 原数组', () => {
    expect(readSnapshotItems([GROWTH_SNAPSHOT])).toHaveLength(1);
  });

  it('{items: []} → 空数组（真实的 0 条）', () => {
    expect(readSnapshotItems({ items: [] })).toEqual([]);
  });

  it('{snapshots: [...]} → 原数组（GrowthSnapshotList 的真实信封）', () => {
    expect(readSnapshotItems({ snapshots: [GROWTH_SNAPSHOT] })).toHaveLength(1);
  });

  it('{items: null} / {total: 0} / 真读不懂 → null（未知，不是 0 条）', () => {
    expect(readSnapshotItems({ items: null })).toBeNull();
    expect(readSnapshotItems({ total: 0 })).toBeNull();
    expect(readSnapshotItems({ rows: [GROWTH_SNAPSHOT] })).toBeNull();
    expect(readSnapshotItems(null)).toBeNull();
  });
});

describe('列表计数：缺失与空数组要能区分', () => {
  it('weak_points：缺失 → null，空数组 → 0', () => {
    expect(readWeakPointCount(undefined)).toBeNull();
    expect(readWeakPointCount([])).toBe(0);
    expect(readWeakPointCount(GROWTH_WEEK_WITH_DATA.weak_points)).toBe(1);
  });

  it('top_gains 是数组时给长度（页面不显示角标，但分区空态要靠它区分 missing/zero）', () => {
    expect(GROWTH_WEEK_EMPTY.top_gains).toHaveLength(0);
  });
});

/**
 * 黄金用例：报告页四张卡片的**最终文案**（= 卡片 label 的渲染结果）。
 * 这张表就是验收条「72% 和 8 个计划正确出现在报告中」的机器可读版本。
 */
function statTextsOf(
  overview: unknown,
  { loading = false, failed = false }: { loading?: boolean; failed?: boolean } = {},
): string[] {
  const evidence = readEvidence((overview as { evidence?: unknown } | null)?.evidence);
  const mastery = readMastery((overview as { mastery?: unknown } | null)?.mastery);
  const tasks = readTasks((overview as { tasks?: unknown } | null)?.tasks);
  return [
    statText(statStateOf(loading, failed, evidence.total), evidence.total, formatCount),
    statText(statStateOf(loading, failed, evidence.independent), evidence.independent, formatCount),
    statText(statStateOf(loading, failed, mastery.avgProb), mastery.avgProb, formatPercent),
    statText(statStateOf(loading, failed, tasks.planned), tasks.planned, formatCount),
  ];
}

describe('黄金用例：四张卡片的最终文案', () => {
  it('有数据的一周 → 全部 12 / 独立 9 / 掌握度 72% / 计划 8', () => {
    expect(statTextsOf(GROWTH_WEEK_WITH_DATA)).toEqual(['12', '9', '72%', '8']);
  });

  it('新账号空周 → 0 / 0 / — / 0（掌握度是兜底 0.0，必须显示「—」）', () => {
    expect(statTextsOf(GROWTH_WEEK_EMPTY)).toEqual(['0', '0', '—', '0']);
  });

  it('两个接口都失败 → 四张卡片全部「加载失败」，一个 0 都不许出现', () => {
    expect(statTextsOf(null, { failed: true })).toEqual([
      '加载失败',
      '加载失败',
      '加载失败',
      '加载失败',
    ]);
  });

  it('加载中 → 四张卡片全部「…」', () => {
    expect(statTextsOf(null, { loading: true })).toEqual(['…', '…', '…', '…']);
  });
});

describe('hasCompleteMetrics：三个分区都在才把 overview 当主来源', () => {
  it('完整概览 / 真实空周 → true', () => {
    expect(hasCompleteMetrics(GROWTH_WEEK_WITH_DATA)).toBe(true);
    expect(hasCompleteMetrics(GROWTH_WEEK_EMPTY)).toBe(true);
  });

  it('只回填一个分区（局部对象）→ false（否则 0 会与 report 的 12 打架）', () => {
    expect(hasCompleteMetrics({ evidence: { total: 0, by_type: {} } })).toBe(false);
    expect(hasCompleteMetrics({ tasks: { planned: 3 } })).toBe(false);
  });

  it('空对象 / null → false', () => {
    expect(hasCompleteMetrics({})).toBe(false);
    expect(hasCompleteMetrics(null)).toBe(false);
  });
});
