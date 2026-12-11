/**
 * 成长报告 fixture：**照抄后端真实响应形状**，用来锁住 B2 的验收数字。
 *
 * 形状来源：``backend/app/modules/platform/schemas.py`` 的 ``Growth*`` 模型 +
 * ``backend/app/modules/platform/growth.py::build_overview`` 的组装处：
 *
 * ```
 * { period, start, end,
 *   evidence: {total, by_type{E1..E6}},
 *   mastery: {count, avg_mastery_prob, level_counts},
 *   tasks: {planned, done, avg_minutes, used_minutes},
 *   streak_days, weak_points[], top_gains[], snapshot_at }
 * ```
 *
 * 这些常量**只给测试用**，页面不 import 它们。
 */

/** 有数据的一周：平均掌握概率 0.72、计划 8 个任务、12 条证据（其中 9 条独立）。 */
export const GROWTH_WEEK_WITH_DATA = {
  period: 'week',
  start: '2026-12-07T00:00:00+08:00',
  end: '2026-12-14T00:00:00+08:00',
  evidence: {
    total: 12,
    by_type: { E1: 5, E2: 2, E3: 1, E4: 3, E5: 1, E6: 0 },
  },
  mastery: {
    count: 4,
    avg_mastery_prob: 0.72,
    // 五级档位码来自 backend/app/kernel/contracts/estimator.py:15-19
    // （unmastered / preliminary / basic / proficient / transfer），不是 L1..L5。
    level_counts: { unmastered: 0, preliminary: 1, basic: 2, proficient: 1, transfer: 0 },
  },
  tasks: { planned: 8, done: 5, avg_minutes: 12.5, used_minutes: 90 },
  streak_days: 3,
  weak_points: [
    {
      knowledge_point_id: 'kp-derivative',
      mastery_prob: 0.21,
      independent_sample_count: 2,
      mastery_level: 'preliminary',
      // Z8：后端回挂的作答锚点（`GrowthWeakPoint.attempts`）；点开即 `/practice?questionId=…`。
      attempts: [
        {
          attempt_id: 'a1b2c3d4-0000-4000-8000-000000000001',
          question_id: 'q1w2e3r4-0000-4000-8000-000000000002',
          evidence_type: 'E2',
          created_at: '2026-12-08T06:20:00Z',
        },
      ],
    },
  ],
  top_gains: [],
  // ``GrowthReportResponse`` 比 overview 多一个 ``suggestions``（schemas.py:239-242）。
  // 放在同一份 fixture 里，是为了让「成功报告」这条用例也能覆盖建议分区；
  // overview 只读自己认识的字段，多余键无害。
  suggestions: ['先把导数定义过一遍，再做 5 道换元题。'],
  snapshot_at: '2026-12-08T14:51:56Z',
} as const;

/**
 * 新账号空周：后端把 ``avg_mastery_prob`` 兜底成 ``0.0``（``growth.py:329-335``），
 * 这正是「假零」的来源——``count === 0`` 时必须显示「无数据」。
 * 注意 ``tasks.planned`` 与 ``evidence.total`` 也是 0，但那是**真实的 0**。
 */
export const GROWTH_WEEK_EMPTY = {
  period: 'week',
  start: '2026-12-07T00:00:00+08:00',
  end: '2026-12-14T00:00:00+08:00',
  evidence: {
    total: 0,
    by_type: { E1: 0, E2: 0, E3: 0, E4: 0, E5: 0, E6: 0 },
  },
  mastery: {
    count: 0,
    avg_mastery_prob: 0.0,
    level_counts: { unmastered: 0, preliminary: 0, basic: 0, proficient: 0, transfer: 0 },
  },
  tasks: { planned: 0, done: 0, avg_minutes: 0.0, used_minutes: 0 },
  streak_days: 0,
  weak_points: [],
  top_gains: [],
  snapshot_at: '2026-12-08T14:51:56Z',
} as const;

/**
 * ``GET /platform/growth/snapshots`` 的单条（``growth.py:662-673``）。
 *
 * ``payload`` 就是 ``build_overview(include_mastery_points=True)`` 的原样落库：
 * 与 ``GROWTH_WEEK_WITH_DATA`` 同形，外加逐点的 ``mastery_points``；
 * ``schema_version`` 自 v2 起是 2（``SNAPSHOT_SCHEMA_VERSION``）。
 * 只放 ``{mastery:{...}}`` 这种「够用就行」的子集，会让页面少读数也照样绿——
 * 那正是这条 fixture 之前的问题。
 */
export const GROWTH_SNAPSHOT = {
  id: '3f1c7f6e-0000-4000-8000-000000000001',
  user_id: '3f1c7f6e-0000-4000-8000-000000000002',
  period_type: 'week',
  period_start: '2026-12-07T16:00:00Z',
  payload: {
    period: 'week',
    start: '2026-12-07T16:00:00Z',
    end: '2026-12-14T16:00:00Z',
    evidence: { total: 12, by_type: { E1: 5, E2: 2, E3: 1, E4: 3, E5: 1, E6: 0 } },
    mastery: {
      count: 4,
      avg_mastery_prob: 0.72,
      level_counts: { unmastered: 0, preliminary: 1, basic: 2, proficient: 1, transfer: 0 },
    },
    tasks: { planned: 8, done: 5, avg_minutes: 12.5, used_minutes: 90 },
    streak_days: 3,
    weak_points: [],
    top_gains: [],
    mastery_points: [
      { knowledge_point_id: 'kp-derivative', mastery_prob: 0.21 },
      { knowledge_point_id: 'kp-integral', mastery_prob: 0.64 },
    ],
    snapshot_at: '2026-12-08T14:51:56Z',
  },
  schema_version: 2,
  created_at: '2026-12-08T15:00:00Z',
} as const;