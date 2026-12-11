import { defineConfig, devices } from '@playwright/test';

/**
 * B4 发布验收：浏览器端到端测试。
 *
 * 与被测对象的关系：
 * * **真实 PostgreSQL + Redis**（不是 SQLite、不是内存假实现）。后端跑在 8001，
 *   由 ``backend/scripts/seed_b4_e2e.py`` 写入确定数据集。
 * * 前端用 Vite dev server 跑在 5174，``VITE_API_TARGET`` 指向 8001，
 *   因此浏览器里走的是一条完整的「页面 → 代理 → 真实后端」链路。
 * * 浏览器优先复用系统已装的 **Microsoft Edge**（``channel: 'msedge'``）：
 *   本机 Playwright 的 CDN 不可达，Edge 为 Chromium 内核，语义一致。
 *
 * 常用命令::
 *
 *     cd frontend
 *     pnpm e2e              # 全量
 *     pnpm e2e --ui         # 交互式
 *     pnpm e2e e2e/stage-isolation.spec.ts
 */

const BACKEND_PORT = Number(process.env.E2E_BACKEND_PORT ?? 8001);
const FRONTEND_PORT = Number(process.env.E2E_FRONTEND_PORT ?? 5174);

export const BACKEND_URL = `http://127.0.0.1:${BACKEND_PORT}`;
export const FRONTEND_URL = `http://127.0.0.1:${FRONTEND_PORT}`;

// 本机复用系统已装的 Edge（Playwright 的浏览器 CDN 在部分网络不可达）；
// Linux/CI 用 `pnpm exec playwright install chromium` 装的那份。
const IS_WINDOWS = process.platform === 'win32';
const PYTHON_EXE = IS_WINDOWS ? '.venv\\Scripts\\python.exe' : '.venv/bin/python';

export default defineConfig({
  testDir: './e2e',
  outputDir: './e2e/.artifacts',
  // 数据隔离用例会改题库状态，串行跑保证结果确定。
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI
    ? [['list'], ['html', { open: 'never', outputFolder: 'e2e/.report' }]]
    : [['list']],
  use: {
    baseURL: FRONTEND_URL,
    ...(IS_WINDOWS ? { channel: 'msedge' } : {}),
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    extraHTTPHeaders: { 'Accept-Language': 'zh-CN,zh;q=0.9' },
  },
  projects: [{ name: 'edge', use: { ...devices['Desktop Edge'] } }],
  webServer: [
    {
      command: `${PYTHON_EXE} -m scripts.serve_e2e`,
      cwd: '../backend',
      url: `${BACKEND_URL}/api/v1/health`,
      reuseExistingServer: true,
      timeout: 120_000,
      stdout: 'pipe',
      stderr: 'pipe',
      env: {
        APP_ENV: 'dev',
        APP_DATABASE_URL:
          process.env.E2E_DATABASE_URL ?? 'postgresql+asyncpg://app:app@127.0.0.1:55432/learning',
        APP_REDIS_URL: process.env.E2E_REDIS_URL ?? 'redis://127.0.0.1:6380/0',
        APP_DEV_AUTH_ENABLED: 'true',
        E2E_BACKEND_HOST: '127.0.0.1',
        E2E_BACKEND_PORT: String(BACKEND_PORT),
      },
    },
    {
      // 显式绑 127.0.0.1：Vite 默认绑 ``localhost``，Linux runner 上可能只监听 ::1，
      // 而 Playwright 用 127.0.0.1 探活 → 连接被拒 → "Timed out waiting from config.webServer"。
      command: `node ./node_modules/vite/bin/vite.js --host 127.0.0.1 --port ${FRONTEND_PORT} --strictPort`,
      cwd: '.',
      url: FRONTEND_URL,
      reuseExistingServer: true,
      timeout: 120_000,
      env: { VITE_API_TARGET: BACKEND_URL },
    },
  ],
});