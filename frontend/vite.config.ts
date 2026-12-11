/// <reference types="vitest" />
import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

/**
 * 开发代理：前端一律用相对路径（默认 ``/api/v1``），由 Vite 代理到本地 FastAPI。
 * 生产构建不做代理，由同域反向代理（或 ``VITE_API_BASE_URL``）承担。
 *
 * ``VITE_API_TARGET`` 允许把代理指向别处：B4 的浏览器验收跑在
 * PostgreSQL + Redis 这套真实后端上（端口 8001），而日常开发仍用 8000 的 SQLite 实例。
 *
 * 用 ``loadEnv`` 而不是 ``process.env``：tsconfig.node.json 刻意不带 node 类型
 * （前端工程不引入 @types/node），直接读 process 会让 ``pnpm typecheck`` 红。
 */
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '');
  const apiTarget = env.VITE_API_TARGET || 'http://127.0.0.1:8000';

  return {
    plugins: [react()],
    server: {
      port: 5173,
      strictPort: false,
      // 编辑器的原子写会在源码目录里创建 ``.<name>.<pid>.<uuid>.tmpdir/`` 临时目录，
      // Vite 的 chokidar 去 watch 这类文件会 EBUSY 直接崩掉进程（Windows 上必现）。
      watch: {
        ignored: ['**/*.tmpdir/**', '**/*.tmp', '**/.git/**'],
      },
      proxy: {
        '/api': {
          target: apiTarget,
          changeOrigin: true,
        },
      },
    },
    test: {
      // e2e/ 是 Playwright spec，vitest 不能收集（否则报
      // "Playwright Test did not expect test.describe() to be called here"）。
      exclude: ['**/node_modules/**', '**/dist/**', 'e2e/**'],
    },
    preview: {
      port: 4173,
    },
    build: {
      outDir: 'dist',
      sourcemap: false,
      target: 'es2022',
      chunkSizeWarningLimit: 900,
    },
  };
});