/**
 * 模块注册表：**唯一的自动发现入口**。
 *
 * 发现方式：``import.meta.glob('../../modules/<id>/index.ts', { eager: true })``
 * （相对 ``src/kernel/modules/`` 解析；数组形式额外排除 ``_`` 前缀目录，
 * 模板 ``_template`` 不该被打进 bundle）。
 *
 * 校验（开发模式失败 → 抛 ``ModuleRegistryError``，由 App 的 ErrorBoundary 展示）：
 * 1. ``id`` 必须等于目录名，且匹配 ``^[a-z][a-z0-9_]*$``；
 * 2. ``title`` 非空；``routes`` 为非空数组，且每条路由的 ``path`` 必须是相对路径；
 * 3. 挂载后的**绝对路径不允许重复**（跨模块也算）；
 * 4. ``nav.order`` 必须是有限数字。
 *
 * 生产构建不因为单个模块写错就白屏：坏模块被跳过并在控制台报错。
 */
import type { RouteObject } from 'react-router-dom';
import type { FrontendModule, ModuleIssue, NavItem } from './types';

const MODULE_ID_RE = /^[a-z][a-z0-9_]*$/;

interface ModuleNamespace {
  default?: unknown;
  module?: unknown;
}

export class ModuleRegistryError extends Error {
  readonly issues: ModuleIssue[];

  constructor(issues: ModuleIssue[]) {
    const detail = issues
      .map((issue) => `  · [${issue.path}] ${issue.message}`)
      .join('\n');
    super(`前端模块清单校验失败（${issues.length} 项）：\n${detail}`);
    this.name = 'ModuleRegistryError';
    this.issues = issues;
    Object.setPrototypeOf(this, ModuleRegistryError.prototype);
  }
}

export interface ModuleRegistry {
  /** 通过校验的模块，已按 ``nav.order`` 排序。 */
  readonly modules: FrontendModule[];
  readonly byId: ReadonlyMap<string, FrontendModule>;
  readonly navItems: NavItem[];
  /** 全部校验问题（生产模式下为空数组，问题只进 console）。 */
  readonly issues: ModuleIssue[];
  /** 开发模式下需要中断渲染的问题。 */
  readonly fatalIssues: ModuleIssue[];
  /** 默认落地页：第一个带导航的模块，其次第一个公共路由，最后 ``/login``。 */
  readonly homePath: string;
  /** 查找模块；找不到返回 ``undefined``。 */
  get(id: string): FrontendModule | undefined;
}

// ---------------------------------------------------------------- 类型守卫

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function nonEmptyString(value: unknown): string | null {
  return typeof value === 'string' && value.trim().length > 0 ? value.trim() : null;
}

function directoryOf(globKey: string): string {
  // '../modules/auth/index.ts' → 'auth'
  const parts = globKey.split('/');
  return parts.length >= 2 ? (parts[parts.length - 2] ?? '') : '';
}

// ----------------------------------------------------------------- 路由校验

/**
 * 把模块路由（相对）展开成绝对路径，供重复检测。
 * 同时校验 ``path`` 是否为合法相对路径。
 */
function expandRoutePaths(
  routes: unknown[],
  basePath: string,
  prefix: string,
  onInvalid: (message: string) => void,
): string[] {
  const collected: string[] = [];

  routes.forEach((route, index) => {
    const where = `${prefix}[${index}]`;
    if (!isRecord(route)) {
      onInvalid(`${where} 不是对象`);
      return;
    }

    const isIndexRoute = route['index'] === true;
    const rawPath = route['path'];

    if (!isIndexRoute && rawPath === undefined) {
      // 只有 children 的「无路径分组路由」是合法的。
      if (!Array.isArray(route['children'])) {
        onInvalid(`${where} 必须提供 index: true 或字符串 path`);
        return;
      }
    }

    let currentPath = basePath;
    if (isIndexRoute) {
      currentPath = `${basePath}/`;
    } else if (typeof rawPath === 'string') {
      if (rawPath.startsWith('/')) {
        onInvalid(`${where} 的 path 不能以 "/" 开头（模块路由是相对路径）：${rawPath}`);
      }
      if (rawPath.includes('?') || rawPath.includes('#')) {
        onInvalid(`${where} 的 path 不能包含 "?" 或 "#"：${rawPath}`);
      }
      currentPath = `${basePath}/${rawPath}`;
    } else if (rawPath !== undefined) {
      onInvalid(`${where} 的 path 必须是字符串`);
      return;
    }

    collected.push(normalizePath(currentPath));

    const children = route['children'];
    if (children !== undefined) {
      if (!Array.isArray(children)) {
        onInvalid(`${where} 的 children 必须是数组`);
      } else {
        collected.push(...expandRoutePaths(children, normalizePath(currentPath), `${where}.children`, onInvalid));
      }
    }
  });

  return collected;
}

function normalizePath(path: string): string {
  const collapsed = path.replace(/\/{2,}/g, '/');
  if (collapsed.length > 1 && collapsed.endsWith('/')) return collapsed.slice(0, -1);
  return collapsed === '' ? '/' : collapsed;
}

// ------------------------------------------------------------- 模块对象校验

function toModule(dir: string, globKey: string, candidate: unknown): FrontendModule {
  if (!isRecord(candidate)) {
    throw new Error('默认导出必须是 FrontendModule 对象（export default { ... }）');
  }

  const id = candidate['id'];
  if (typeof id !== 'string' || !id) {
    throw new Error('缺少 string 类型的 id');
  }
  if (id !== dir) {
    throw new Error(`id=${JSON.stringify(id)} 与目录名 ${JSON.stringify(dir)} 不一致`);
  }
  if (!MODULE_ID_RE.test(id)) {
    throw new Error(`id=${id} 不合法，必须匹配 ${MODULE_ID_RE.source}`);
  }

  const title = nonEmptyString(candidate['title']);
  if (!title) throw new Error('缺少非空 title');

  const description = candidate['description'];
  if (description !== undefined && typeof description !== 'string') {
    throw new Error('description 必须是字符串');
  }

  const routes = candidate['routes'];
  if (!Array.isArray(routes) || routes.length === 0) {
    throw new Error('routes 必须是非空数组（根页面用 { index: true, element: ... }）');
  }

  const moduleIssues: string[] = [];
  expandRoutePaths(routes, '', `${globKey} routes`, (message) => moduleIssues.push(message));
  if (moduleIssues.length > 0) {
    throw new Error(moduleIssues.join('; '));
  }

  for (const key of ['requiresAuth', 'requiresSpace'] as const) {
    const value = candidate[key];
    if (value !== undefined && typeof value !== 'boolean') {
      throw new Error(`${key} 必须是布尔值`);
    }
  }

  const rawNav = candidate['nav'];
  let nav: FrontendModule['nav'];
  if (rawNav !== undefined) {
    if (!isRecord(rawNav)) throw new Error('nav 必须是对象');
    const label = nonEmptyString(rawNav['label']);
    if (!label) throw new Error('nav.label 不能为空');
    const order = rawNav['order'];
    if (typeof order !== 'number' || !Number.isFinite(order)) {
      throw new Error('nav.order 必须是有限数字');
    }
    const icon = rawNav['icon'];
    if (icon !== undefined && typeof icon !== 'string') {
      throw new Error('nav.icon 必须是字符串');
    }
    const hidden = rawNav['hidden'];
    if (hidden !== undefined && typeof hidden !== 'boolean') {
      throw new Error('nav.hidden 必须是布尔值');
    }
    const requiresPlatformRole = rawNav['requiresPlatformRole'];
    if (requiresPlatformRole !== undefined && typeof requiresPlatformRole !== 'string') {
      throw new Error('nav.requiresPlatformRole 必须是字符串');
    }
    nav = {
      label,
      order,
      ...(icon ? { icon } : {}),
      ...(hidden ? { hidden: true } : {}),
      ...(requiresPlatformRole ? { requiresPlatformRole } : {}),
    };
  }

  const module: FrontendModule = {
    id,
    title,
    routes: routes as RouteObject[],
    ...(typeof description === 'string' ? { description } : {}),
    ...(nav ? { nav } : {}),
    ...(typeof candidate['requiresAuth'] === 'boolean'
      ? { requiresAuth: candidate['requiresAuth'] }
      : {}),
    ...(typeof candidate['requiresSpace'] === 'boolean'
      ? { requiresSpace: candidate['requiresSpace'] }
      : {}),
  };
  return module;
}

/** 公共模块（requiresAuth=false）挂根路径；其余挂 /<id>。 */
function mountBasePath(module: FrontendModule): string {
  return module.requiresAuth === false ? '' : `/${module.id}`;
}

function navTargetOf(module: FrontendModule): string {
  if (module.requiresAuth !== false) return `/${module.id}`;
  // 公共模块没有 /<id> 挂载点：取它声明的第一条具名路由。
  for (const route of module.routes) {
    const path = (route as { path?: unknown }).path;
    if (typeof path === 'string' && path) return `/${path.replace(/^\//, '')}`;
  }
  return '/';
}

// ------------------------------------------------------------------ 主入口

function discover(): ModuleRegistry {
  // 注意 1：`import.meta.glob` 的参数**必须是字面量**（Vite 在编译期静态分析），
  //         所以这里不能抽成常量。
  // 注意 2：模式是相对**本文件所在目录**（src/kernel/modules/）解析的，
  //         因此必须是 `../../modules/*/index.ts`；写成 `../modules/*` 会解析到
  //         src/kernel/modules/ 自身，结果一个模块都发现不了（静默空导航）。
  // 注意 3：第二个 pattern 是负向匹配，排除 `_` 前缀目录
  //         （`_template` 只做脚手架，不进 bundle）。
  const found = import.meta.glob<ModuleNamespace>(
    ['../../modules/*/index.ts', '!../../modules/_*/index.ts'],
    { eager: true },
  );

  const issues: ModuleIssue[] = [];
  const modules: FrontendModule[] = [];

  for (const globKey of Object.keys(found).sort()) {
    const dir = directoryOf(globKey);
    const namespace = found[globKey];
    const candidate = namespace && (namespace.default ?? namespace.module);

    if (candidate === undefined) {
      issues.push({
        id: dir || '?',
        path: globKey,
        message: '缺少默认导出（export default { id, title, routes, ... }）',
      });
      continue;
    }

    try {
      modules.push(toModule(dir, globKey, candidate));
    } catch (error) {
      issues.push({
        id: dir || '?',
        path: globKey,
        message: error instanceof Error ? error.message : String(error),
      });
    }
  }

  // 挂载后的绝对路径去重（跨模块）：先发现者保留，后者判为非法。
  const seenPaths = new Map<string, string>();
  const unique: FrontendModule[] = [];
  for (const module of modules) {
    const base = mountBasePath(module);
    const paths = expandRoutePaths(module.routes, base, `${module.id} routes`, () => undefined);
    const conflict = paths.find((path) => seenPaths.has(path));
    if (conflict !== undefined) {
      issues.push({
        id: module.id,
        path: `src/modules/${module.id}/index.ts`,
        message: `路由重复：${conflict} 已被模块 ${seenPaths.get(conflict) ?? '?'} 占用`,
      });
      continue;
    }
    for (const path of paths) seenPaths.set(path, module.id);
    unique.push(module);
  }

  unique.sort((left, right) => {
    const leftOrder = left.nav?.order ?? Number.MAX_SAFE_INTEGER;
    const rightOrder = right.nav?.order ?? Number.MAX_SAFE_INTEGER;
    if (leftOrder !== rightOrder) return leftOrder - rightOrder;
    return left.id.localeCompare(right.id);
  });

  const navItems: NavItem[] = unique
    .filter((module) => module.nav !== undefined && module.nav.hidden !== true && module.requiresAuth !== false)
    .map((module) => {
      const nav = module.nav as NonNullable<FrontendModule['nav']>;
      return {
        id: module.id,
        title: module.title,
        label: nav.label,
        order: nav.order,
        to: navTargetOf(module),
        ...(nav.icon ? { icon: nav.icon } : {}),
        ...(nav.requiresPlatformRole
          ? { requiresPlatformRole: nav.requiresPlatformRole }
          : {}),
      };
    })
    .sort((left, right) => left.order - right.order || left.id.localeCompare(right.id));

  const byId = new Map(unique.map((module) => [module.id, module]));

  // 首页：优先第一个有导航的私有模块；否则第一个公共模块的路由；最后 /login。
  const firstNav = navItems[0];
  const firstPublic = unique.find((module) => module.requiresAuth === false);
  const homePath = firstNav?.to ?? (firstPublic ? navTargetOf(firstPublic) : '/login');

  const fatalIssues = import.meta.env.DEV ? issues : [];
  if (!import.meta.env.DEV && issues.length > 0) {
    for (const issue of issues) {
      console.error(`[modules] ${issue.path}: ${issue.message}`);
    }
  }

  return {
    modules: unique,
    byId,
    navItems,
    issues,
    fatalIssues,
    homePath,
    get: (id: string) => byId.get(id),
  };
}

/** 单例：模块清单在构建期静态确定，运行期不会变化。 */
export const registry: ModuleRegistry = discover();