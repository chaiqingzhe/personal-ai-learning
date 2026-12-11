import type { FrontendModule } from '../../kernel/modules/types';
import { routes } from './routes';

/**
 * 平台管理员控制台。
 *
 * - 路由：``/admin``（概览）、``/admin/review``（贡献审核）、
 *   ``/admin/spaces``（空间与成员）、``/admin/users``（用户激活）；
 *   路由与导航由 registry 自动发现；
 * - 角色来自 `GET /identity/auth/me` 的 `user.platform_role`（kernel AuthProvider
 *   缓存），非 admin 在页面内看到「需要管理员」而不是白屏；
 * - **``requiresSpace: false`` 是刻意的**：admin 是唯一能建空间的模块，如果它也要
 *   space，空库 / 新部署就会死锁（管理员没有任何空间 → 进不了 admin → 建不了空间）。
 *   于是改由页面自己判 space：``/admin/spaces`` 无 space 也能用（建第一个空间），
 *   其它页面用 ``AdminSpaceGate`` 复用 kernel 的 ``SpaceRequired``（内含创建表单）。
 * - 后端所有管理接口都会再次校验管理员/成员资格，前端闸门只负责体验。
 */
const adminModule: FrontendModule = {
  id: 'admin',
  title: '管理',
  description:
    '平台管理员控制台：用户激活、贡献审核（通过可编辑字段 / 拒绝填原因）、空间与成员管理、待确认事项。',
  nav: { label: '管理', icon: 'chart', order: 90, requiresPlatformRole: 'admin' },
  routes,
  requiresAuth: true,
  requiresSpace: false,
};

export default adminModule;