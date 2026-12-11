/**
 * 应用外壳：桌面侧边导航 + 移动端抽屉/底部导航。
 *
 * 导航条目**完全来自 registry**（模块 manifest 的 ``nav``），这个文件里
 * 没有任何模块名硬编码 —— 新增模块不需要碰这里。
 */
import { useEffect, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, Outlet, useLocation } from 'react-router-dom';

import { ApiError } from '../api/client';
import { useAuth } from '../auth/useAuth';
import { registry } from '../modules/registry';
import { Nav } from './Nav';
import { useToast } from './Toast';

export function AppLayout(): ReactElement {
  const {
    status,
    user,
    spaces,
    currentSpaceId,
    role,
    devMode,
    logout,
    switchSpace,
  } = useAuth();
  const location = useLocation();
  const toast = useToast();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [switching, setSwitching] = useState(false);

  useEffect(() => {
    setDrawerOpen(false);
  }, [location.pathname]);

  // 按平台角色过滤入口（UX-P2-1）：管理入口只对平台管理员可见；
  // 路由本身的 AdminGate 仍是二道防线，这里只避免给用户展示死按钮。
  const navItems = registry.navItems.filter(
    (item) =>
      !item.requiresPlatformRole || user?.platform_role === item.requiresPlatformRole,
  );
  // 移动端底栏只放高频项（UX-P2-3）：完整导航在顶栏菜单打开的抽屉里，
  // 避免 13 个入口挤成横向滚动条。
  const bottomNavIds = ['dashboard', 'practice', 'questions', 'report'];
  const bottomNavItems = navItems.filter((item) => bottomNavIds.includes(item.id));
  const authenticated = status === 'authenticated';
  const activeModule = registry.modules.find(
    (module) =>
      location.pathname === `/${module.id}` || location.pathname.startsWith(`/${module.id}/`),
  );
  const spaceName =
    spaces.find((item) => item.space.space_id === currentSpaceId)?.space.name ?? null;

  const handleSwitchSpace = async (spaceId: string): Promise<void> => {
    if (!spaceId || spaceId === currentSpaceId) return;
    setSwitching(true);
    try {
      await switchSpace(spaceId);
      toast.success('已切换学习空间');
    } catch (error) {
      toast.error(error instanceof ApiError ? error.displayMessage : '切换空间失败');
    } finally {
      setSwitching(false);
    }
  };

  return (
    <div className={`app-shell${drawerOpen ? ' app-shell--drawer' : ''}`}>
      <aside className="app-sidebar" aria-label="侧边导航">
        <Link to="/" className="brand" onClick={() => setDrawerOpen(false)}>
          <span className="brand__mark" aria-hidden="true">
            AI
          </span>
          <span className="brand__text">
            <strong>学习与成长</strong>
            <small>个人系统 · V1</small>
          </span>
        </Link>

        {authenticated ? (
          <Nav items={navItems} onNavigate={() => setDrawerOpen(false)} />
        ) : (
          <p className="sidebar-hint">登录后可看到你的学习模块。</p>
        )}

        <div className="sidebar-footer">
          {authenticated && user ? (
            <>
              <div className="who">
                <span className="who__name">{user.display_name ?? user.email}</span>
                <span className="who__meta">
                  {role ?? 'member'}
                  {devMode ? ' · 开发会话' : ''}
                </span>
              </div>
              {spaces.length > 0 ? (
                <label className="space-switch">
                  <span>学习空间</span>
                  <select
                    value={currentSpaceId ?? ''}
                    disabled={switching}
                    onChange={(event) => void handleSwitchSpace(event.target.value)}
                  >
                    {currentSpaceId === null ? <option value="">未选择</option> : null}
                    {spaces.map((item) => (
                      <option key={item.space.space_id} value={item.space.space_id}>
                        {item.space.name}
                      </option>
                    ))}
                  </select>
                </label>
              ) : (
                <p className="sidebar-hint">未加入空间</p>
              )}
              <button type="button" className="btn btn--ghost btn--block" onClick={logout}>
                退出登录
              </button>
            </>
          ) : (
            <Link to="/login" className="btn btn--primary btn--block">
              去登录
            </Link>
          )}
        </div>
      </aside>

      {drawerOpen ? (
        <button
          type="button"
          className="app-scrim"
          aria-label="关闭菜单"
          onClick={() => setDrawerOpen(false)}
        />
      ) : null}

      <div className="app-body">
        <header className="app-topbar">
          <button
            type="button"
            className="icon-btn"
            aria-label={drawerOpen ? '关闭菜单' : '打开菜单'}
            aria-expanded={drawerOpen}
            onClick={() => setDrawerOpen((open) => !open)}
          >
            ☰
          </button>
          <span className="app-topbar__title">
            {activeModule?.nav?.label ?? activeModule?.title ?? '个人 AI 学习'}
          </span>
          {spaceName ? <span className="app-topbar__space">{spaceName}</span> : null}
        </header>

        <main className="app-main" id="main">
          <Outlet />
        </main>
      </div>

      {authenticated && bottomNavItems.length > 0 ? (
        <Nav
          items={bottomNavItems}
          variant="bottom"
          onNavigate={() => setDrawerOpen(false)}
        />
      ) : null}
    </div>
  );
}