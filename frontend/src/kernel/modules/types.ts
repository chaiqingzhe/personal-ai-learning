/**
 * 前端模块契约。
 *
 * 新增功能 = 新建 ``src/modules/<id>/index.ts`` 并默认导出本接口的对象。
 * 路由与导航都由 ``registry.ts`` 自动发现生成，**不需要改 App.tsx / 导航代码**。
 */
import type { RouteObject } from 'react-router-dom';

export interface ModuleNav {
  /** 导航显示文案。 */
  label: string;
  /** 图标名（内置图标集里的 key，如 ``dashboard`` / ``book``）。留空则用首字母。 */
  icon?: string;
  /** 升序排序；相同 order 按 id 字典序稳定排列。 */
  order: number;
  /** 隐藏但保留路由（如个人设置页）。 */
  hidden?: boolean;
  /**
   * 仅当登录用户的 ``platform_role`` 等于该值时展示入口（UX-P2-1）。
   * 路由层的 ``AdminGate`` 仍是二道防线，这里只避免给普通用户展示死按钮。
   */
  requiresPlatformRole?: string;
}

export interface FrontendModule {
  /** 必须等于目录名（registry 会校验，不一致直接报错）。 */
  id: string;
  title: string;
  description?: string;
  nav?: ModuleNav;
  /**
   * react-router 的**相对**路由数组，自动挂在 ``/<id>/*`` 下。
   * ``path`` 不允许以 ``/`` 开头；根页面用 ``{ index: true }``。
   * 当模块 ``requiresAuth === false`` 时，路由改装到**根路径**（如 ``/login``），
   * 便于公共页不被 ``/<id>`` 前缀污染。
   */
  routes: RouteObject[];
  /** 默认 true。false = 公共模块（登录页等），路由挂根路径且不套 Layout。 */
  requiresAuth?: boolean;
  /** 默认 true。true 时未选择 space 会显示「请选择空间」而不是白屏。 */
  requiresSpace?: boolean;
}

/** registry 计算出的导航条目（已排序、已解析成绝对路径）。 */
export interface NavItem {
  id: string;
  title: string;
  label: string;
  icon?: string;
  order: number;
  /** 绝对路径，可直接给 ``NavLink``。 */
  to: string;
  /** 见 :interface:`ModuleNav.requiresPlatformRole`。 */
  requiresPlatformRole?: string;
}

/** 校验问题。开发模式下会聚合成一个错误抛给 ErrorBoundary。 */
export interface ModuleIssue {
  /** 目录名（拿不到时用 ``?``）。 */
  id: string;
  /** 出错的文件路径（glob key）。 */
  path: string;
  message: string;
}