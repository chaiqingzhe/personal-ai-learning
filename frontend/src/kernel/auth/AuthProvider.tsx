/**
 * 认证状态机。
 *
 * - 启动时读 localStorage：有 token 就 ``GET /identity/auth/me`` 恢复身份；
 *   只有开发头就走「开发者会话」（后端 ``dev_auth_enabled`` 时可用）。
 * - 登录后若令牌里没有 space_id 但账号有 space，自动 ``switch-space`` 一次，
 *   否则所有业务接口都会 401 ``space_required``（后端每个请求只认 token 内的 space）。
 * - **登录 / 开发者登录**的 401 是业务错误（``invalid_credentials`` 等），``client.ts``
 *   不会广播，由登录表单就地提示；只有已登录后的业务请求 refresh 失败才广播
 *   ``unauthorized``，这里清状态并跳登录页，同时把当前路径塞进 ``?next=``，登录后原路返回。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactElement, ReactNode } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';

import { ApiError, api } from '../api/client';
import * as identityApi from '../api/identity';
import {
  clearSession,
  getSession,
  setDevIdentity,
  setTokens,
  subscribeUnauthorized,
} from '../api/session';
import type { DevIdentity } from '../api/session';
import type { RegisterPayload, SpaceAccess, User } from '../api/types';
import { useToast } from '../ui/Toast';
import { AuthContext } from './authContext';
import type { AuthStatus, AuthContextValue } from './authContext';

interface AuthState {
  status: AuthStatus;
  user: User | null;
  spaces: SpaceAccess[];
  currentSpaceId: string | null;
  role: string | null;
  devMode: boolean;
}

const ANONYMOUS: AuthState = {
  status: 'anonymous',
  user: null,
  spaces: [],
  currentSpaceId: null,
  role: null,
  devMode: false,
};

/** 开发者登录面板开关：dev 构建默认开；生产用 VITE_ENABLE_DEV_LOGIN=true 显式打开。 */
const DEV_LOGIN_ENABLED =
  import.meta.env.DEV || import.meta.env.VITE_ENABLE_DEV_LOGIN === 'true';

function syntheticDevUser(identity: DevIdentity): User {
  return {
    user_id: identity.userId,
    email: 'dev@local',
    display_name: '开发者会话',
    is_active: true,
    platform_role: 'dev',
  };
}

/**
 * 服务端吊销 refresh token：``POST /identity/auth/logout``（body ``{refresh_token}``，成功 204）。
 *
 * 幂等接口：refresh 已过期 / 已吊销也返回 204，不泄漏 token 有效性；``/api/v1/identity``
 * 在 space 豁免前缀里，因此「还没选 space」「access 已过期」时同样能调。
 * 超时压到 5 秒：登出不能被一次慢网络卡住（本地清理必须尽快完成）。
 */
const LOGOUT_TIMEOUT_MS = 5_000;

async function revokeRefreshToken(refreshToken: string): Promise<void> {
  await api.post<void>(
    '/identity/auth/logout',
    { refresh_token: refreshToken },
    { skipAuthRefresh: true, timeoutMs: LOGOUT_TIMEOUT_MS },
  );
}

export function AuthProvider({ children }: { children: ReactNode }): ReactElement {
  const [state, setState] = useState<AuthState>(() => ({
    ...ANONYMOUS,
    status: 'loading',
  }));
  const navigate = useNavigate();
  const location = useLocation();
  const locationRef = useRef(location);
  locationRef.current = location;
  const toast = useToast();

  /**
   * 拉 /auth/me，必要时自动切到第一个 space。
   *
   * ``skipAuthRefresh`` 用于开发者会话：dev 头被后端拒绝（401 ``invalid_dev_header``）
   * 属于「这次开发者登录无效」，不该广播「登录已过期」并清掉已有会话。
   */
  const syncFromServer = useCallback(
    async (allowSpaceSwitch: boolean, skipAuthRefresh = false): Promise<void> => {
      let me = await identityApi.me({ skipAuthRefresh });
      let currentSpaceId = me.current_space_id;
      let spaces = me.spaces;

      const firstSpace = spaces[0];
      if (allowSpaceSwitch && !currentSpaceId && firstSpace) {
        const tokens = await identityApi.switchSpace(firstSpace.space.space_id);
        setTokens(tokens);
        me = await identityApi.me({ skipAuthRefresh });
        currentSpaceId = me.current_space_id;
        spaces = me.spaces;
      }

      const currentRole =
        spaces.find((item) => item.space.space_id === currentSpaceId)?.role ?? 'member';

      setState({
        status: 'authenticated',
        user: me.user,
        spaces,
        currentSpaceId,
        role: currentRole,
        devMode: Boolean(getSession()?.dev),
      });
    },
    [],
  );

  const restore = useCallback(async (): Promise<void> => {
    const session = getSession();
    if (session === null) {
      setState(ANONYMOUS);
      return;
    }

    if (session.dev) {
      try {
        await syncFromServer(false, true);
      } catch {
        // 后端不可达 / 开发头无效：保留一个可用的前端会话，页面自己展示错误。
        setState({
          status: 'authenticated',
          user: syntheticDevUser(session.dev),
          spaces: [],
          currentSpaceId: session.dev.spaceId,
          role: session.dev.role,
          devMode: true,
        });
      }
      return;
    }

    try {
      await syncFromServer(true);
    } catch (error) {
      clearSession();
      setState(ANONYMOUS);
      // 401 已经由 client 广播处理（会 toast + 跳登录），这里不重复提示。
      const isUnauthorized = error instanceof ApiError && error.status === 401;
      if (!isUnauthorized) {
        const message =
          error instanceof ApiError && error.status === 0
            ? '无法连接后端，已退出登录状态。'
            : '登录状态已失效，请重新登录。';
        toast.push(message, 'error');
      }
    }
  }, [syncFromServer, toast]);

  // 启动恢复（只跑一次）。
  useEffect(() => {
    void restore();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 401 广播 → 清状态 + 跳登录（带 next）。
  useEffect(
    () =>
      subscribeUnauthorized(() => {
        setState(ANONYMOUS);
        const { pathname, search } = locationRef.current;
        const isLoginPage = pathname === '/login' || pathname.startsWith('/login/');
        const next = isLoginPage ? '' : `?next=${encodeURIComponent(`${pathname}${search}`)}`;
        toast.push('登录已过期，请重新登录。', 'error');
        navigate(`/login${next}`, { replace: true });
      }),
    [navigate, toast],
  );

  const login = useCallback(
    async (email: string, password: string): Promise<void> => {
      const tokens = await identityApi.login(email, password);
      setTokens(tokens);
      try {
        await syncFromServer(true);
      } catch (error) {
        // 自动切到第一个 space 失败（如成员资格刚被撤销 → 403）不应让整次登录
        // 报「登录失败」：令牌已写入，状态却是 anonymous，刷新反而登录成功。
        // 重试一次「不同步切空间」，拿到 user/spaces 后提示手动选择（UX-P2-10）。
        try {
          await syncFromServer(false);
          toast.push('已登录，但自动切换空间失败，请手动选择空间。', 'error');
        } catch {
          clearSession();
          setState(ANONYMOUS);
          throw error;
        }
      }
    },
    [syncFromServer, toast],
  );

  const register = useCallback(
    (payload: RegisterPayload): Promise<User> => identityApi.register(payload),
    [],
  );

  /**
   * 登出：**先**让服务端吊销 refresh token，**再**清本地并跳登录页。
   *
   * 顺序很重要：本地 token 是吊销请求的唯一凭据，先清就再也吊销不掉了。
   * 吊销失败（网络 / 限流 / 后端未部署该路由）**不阻断**本地清理——否则用户点登出
   * 却退不出去，比「令牌在服务端多活一会儿」更糟；失败原因用 toast 说明，不吞异常。
   */
  const logout = useCallback(async (): Promise<void> => {
    const refreshToken = getSession()?.refreshToken ?? null;
    if (refreshToken) {
      try {
        await revokeRefreshToken(refreshToken);
      } catch (error) {
        const reason = error instanceof ApiError ? error.displayMessage : '服务端不可达';
        toast.push(`已在本机退出，但服务端吊销令牌失败：${reason}`, 'error');
      }
    }
    clearSession();
    setState(ANONYMOUS);
    navigate('/login', { replace: true });
  }, [navigate, toast]);

  const switchSpace = useCallback(
    async (spaceId: string): Promise<void> => {
      const tokens = await identityApi.switchSpace(spaceId);
      setTokens(tokens);
      await syncFromServer(false);
    },
    [syncFromServer],
  );

  const devLogin = useCallback(
    async (identity: DevIdentity): Promise<void> => {
      setDevIdentity(identity);
      try {
        // 开发者登录本身是「会话建立」：401 不走全局「登录已过期」广播。
        await syncFromServer(false, true);
      } catch {
        setState({
          status: 'authenticated',
          user: syntheticDevUser(identity),
          spaces: [],
          currentSpaceId: identity.spaceId,
          role: identity.role,
          devMode: true,
        });
      }
    },
    [syncFromServer],
  );

  const reload = useCallback(async (): Promise<void> => {
    await syncFromServer(false);
  }, [syncFromServer]);

  const value = useMemo<AuthContextValue>(
    () => ({
      status: state.status,
      user: state.user,
      spaces: state.spaces,
      currentSpaceId: state.currentSpaceId,
      role: state.role,
      devMode: state.devMode,
      devLoginEnabled: DEV_LOGIN_ENABLED,
      login,
      register,
      logout,
      switchSpace,
      devLogin,
      reload,
    }),
    [state, login, register, logout, switchSpace, devLogin, reload],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}