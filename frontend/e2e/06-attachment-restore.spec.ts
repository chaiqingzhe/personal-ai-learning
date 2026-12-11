import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

import { expect, test } from '@playwright/test';

import { API, auth, spaceToken } from './support/fixtures';

/**
 * ⑥ 带附件的备份与恢复。
 *
 * 二进制附件不进数据库，只落在对象存储（``local://<space>/<xx>/<sha>.pdf``）。
 * 因此「备份/恢复」必须同时覆盖 **PG dump** 和 **data/objects 归档**，
 * 少一样就会出现「数据库说附件在、磁盘上却没有」的假恢复。
 *
 * 用例做的事：
 *   1. 通过真实接口上传一个二进制附件，确认对象已落盘且 sha256 与响应一致；
 *   2. 调用 ``deploy/scripts/drill_restore.ps1`` 做一次完整演练
 *      （备份 → 在副本上模拟损坏 → 恢复到独立库 → 校验迁移版本/行数/附件校验和）；
 *   3. 断言演练结论（ok / 迁移版本 / 附件校验和 / RTO 上限）与演练后接口仍可读。
 */
const run = promisify(execFile);
const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
const IS_WINDOWS = process.platform === 'win32';
// 两个平台实现同一套流程：Windows 开发机用 .ps1，Linux/CI 用 .sh。
const DRILL = join(
  REPO_ROOT,
  'deploy',
  'scripts',
  IS_WINDOWS ? 'drill_restore.ps1' : 'drill_restore.sh',
);

// 演练脚本连的库必须和 webServer 起的那套一致；CI 用 E2E_DATABASE_URL 覆盖端口。
const DRILL_DATABASE_URL = (
  process.env.E2E_DATABASE_URL ?? 'postgresql+asyncpg://app:app@127.0.0.1:55432/learning'
).replace(/^postgresql\+(asyncpg|psycopg):\/\//, 'postgresql://');

/**
 * 当前迁移 head —— 从 ``backend/alembic/versions/*.py`` 现算，**不写死**。
 *
 * head 的定义与 alembic 一致：出现在某个 ``revision``、但没被任何 ``down_revision``
 * 引用的那一个。加迁移时这里自动跟上；出现 0 个或多个 head 直接判失败，
 * 因为多 head 意味着 ``upgrade head`` 不可复现，恢复演练的前提就不成立了。
 */
function currentAlembicHead(): string {
  const versionsDir = join(REPO_ROOT, 'backend', 'alembic', 'versions');
  const revisions = new Set<string>();
  const downRevisions = new Set<string>();
  for (const file of readdirSync(versionsDir)) {
    if (!file.endsWith('.py')) continue;
    const source = readFileSync(join(versionsDir, file), 'utf8');
    const revision = source.match(/^\s*revision(?::[^=\n]+)?\s*=\s*["']([^"']+)["']/m);
    if (revision) revisions.add(revision[1]);
    // down_revision 可能是 None / 单值 / 元组（merge revision），统一取引号里的串。
    const down = source.match(/^\s*down_revision(?::[^=\n]+)?\s*=\s*([\s\S]{0,200})/m);
    if (down) for (const hit of down[1].matchAll(/["']([^"']+)["']/g)) downRevisions.add(hit[1]);
  }
  const heads = [...revisions].filter((revision) => !downRevisions.has(revision)).sort();
  expect(heads, `alembic 应只有一个 head，实际：${heads.join(', ') || '(无)'}`).toHaveLength(1);
  return heads[0];
}

interface DrillReport {
  ok: boolean;
  revision: string;
  expected_revision?: string;
  rpo_seconds: number;
  rto_seconds: number;
  checks: {
    revision: string;
    questions: number;
    source_documents: number | null;
    spaces: number;
    objects_restored: number;
    objects_checksum_match: number;
    frontend_artifact_sha256: string | null;
    git_sha: string | null;
  };
  dump_file: string;
  objects_archive: string;
}

/** 跑一次恢复演练；参数名与两个平台脚本的入参对齐，输出都解析成同一个 DrillReport。 */
function runDrill(options: { objectsDir: string; frontendDist?: string }) {
  const { objectsDir, frontendDist } = options;
  if (IS_WINDOWS) {
    const args = ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', DRILL, '-ObjectsDir', objectsDir];
    if (frontendDist) args.push('-FrontendDist', frontendDist);
    return run('powershell.exe', args, { cwd: REPO_ROOT, maxBuffer: 4 * 1024 * 1024 });
  }
  return run('bash', [DRILL], {
    cwd: REPO_ROOT,
    maxBuffer: 4 * 1024 * 1024,
    env: {
      ...process.env,
      DATABASE_URL: DRILL_DATABASE_URL,
      OBJECTS_DIR: objectsDir,
      FRONTEND_DIST: frontendDist ?? join(REPO_ROOT, 'frontend', 'dist'),
    },
  });
}

test.describe('带附件的备份与恢复', () => {
  test('附件落盘 + 恢复演练产出可核对的 RPO/RTO', async ({ request }) => {
    test.setTimeout(300_000);

    const token = await spaceToken(request, 'teacher');
    // 每轮用不同内容，避免被 sha 去重命中上一轮的文档。
    const nonce = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const pdf = Buffer.from(
      `%PDF-1.4\n% B4 restore drill ${nonce}\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n`,
      'utf8',
    );

    // ---- 1. 上传二进制附件
    const created = await request.post(`${API}/ingestion/documents`, {
      headers: auth(token),
      data: {
        name: `b4-restore-${nonce}.pdf`,
        mime: 'application/pdf',
        content_base64: pdf.toString('base64'),
      },
    });
    expect(created.status()).toBe(201);
    const document = await created.json();
    expect(document.storage_uri).toMatch(/^local:\/\//);
    expect(document.size_bytes).toBe(pdf.length);

    const expectedSha = createHash('sha256').update(pdf).digest('hex');
    expect(document.sha256).toBe(expectedSha);

    // ---- 2. 对象存储里确有这份原文
    const objectsDir = join(REPO_ROOT, 'backend', 'data', 'objects');
    const objectKey = String(document.storage_uri).replace(/^local:\/\//, '');
    const objectPath = join(objectsDir, objectKey);
    expect(existsSync(objectPath), `对象未落盘：${objectPath}`).toBe(true);
    expect(createHash('sha256').update(readFileSync(objectPath)).digest('hex')).toBe(expectedSha);

    // ---- 3. 恢复演练
    const { stdout } = await runDrill({
      objectsDir,
      frontendDist: join(REPO_ROOT, 'frontend', 'dist'),
    });
    const report = JSON.parse(stdout.trim()) as DrillReport;

    // ---- 4. 结论断言
    const expectedHead = currentAlembicHead();
    expect(report.ok, `演练未通过：\n${stdout}`).toBe(true);
    expect(report.revision).toBe(expectedHead);
    expect(report.checks.revision).toBe(expectedHead);
    expect(report.checks.questions).toBeGreaterThan(0);
    expect(report.checks.objects_restored).toBeGreaterThan(0);
    expect(report.checks.objects_checksum_match, '附件恢复后校验和不一致').toBe(1);
    expect(report.rpo_seconds).toBeGreaterThanOrEqual(0);
    expect(report.rto_seconds, 'RTO 超过 5 分钟不满足发布要求').toBeLessThan(300);

    // ---- 5. 演练之后线上对象仍在、接口仍可读（演练不该有副作用）
    expect(existsSync(objectPath)).toBe(true);
    const fetched = await request.get(`${API}/ingestion/documents/${document.id}`, {
      headers: auth(token),
    });
    expect(fetched.status()).toBe(200);
    expect((await fetched.json()).sha256).toBe(expectedSha);

    console.log(
      `[B4] 恢复演练：RPO=${report.rpo_seconds}s RTO=${report.rto_seconds}s ` +
        `revision=${report.revision} objects=${report.checks.objects_restored}`,
    );
  });

  test('备份产物包含附件归档（否则等于没备份附件）', async ({ request }) => {
    test.setTimeout(120_000);
    const token = await spaceToken(request, 'teacher');
    const nonce = `probe-${Date.now()}`;
    const created = await request.post(`${API}/ingestion/documents`, {
      headers: auth(token),
      data: {
        name: `b4-probe-${nonce}.pdf`,
        mime: 'application/pdf',
        content_base64: Buffer.from(`%PDF-1.4\n% ${nonce}\n%%EOF\n`, 'utf8').toString('base64'),
      },
    });
    expect(created.status()).toBe(201);

    const { stdout } = await runDrill({
      objectsDir: join(REPO_ROOT, 'backend', 'data', 'objects'),
    });
    const report = JSON.parse(stdout.trim()) as DrillReport;
    expect(report.objects_archive).toBeTruthy();
    // 演练脚本从 REPO_ROOT 运行并输出**相对**路径（Linux 下 BACKUP_DIR 默认
    // `backups/drill`），而 Playwright worker 的 cwd 是 frontend/：直接 existsSync
    // 会在 Linux 上错判成「文件不存在」。Windows 的 .ps1 输出绝对路径掩盖了这个差异，
    // 所以这里统一按 REPO_ROOT 解析（绝对路径原样返回）。
    expect(existsSync(resolve(REPO_ROOT, report.objects_archive)), '附件归档未生成').toBe(true);
    expect(existsSync(resolve(REPO_ROOT, report.dump_file)), 'PG dump 未生成').toBe(true);
  });
});