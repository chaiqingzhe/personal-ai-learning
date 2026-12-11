/**
 * 身份 API（kernel 层，不依赖任何 feature 模块）。
 *
 * AuthProvider 只需要这 4 个调用；auth 模块的页面通过 ``useAuth()`` 间接使用，
 * 因此「登录页」换实现也不会牵动内核。
 */
import { api } from './client';
import type { MeResponse, RegisterPayload, TokenPair, User } from './types';

const BASE = '/identity/auth';

/**
 * 登录 / 注册是「会话建立端点」：401 就是业务错误（邮箱密码不对、账号未激活），
 * 用 ``skipAuthRefresh`` 让 client 直接抛出 ``invalid_credentials`` 之类的业务错误，
 * 不尝试 refresh、不清会话、不跳到登录页。
 */
export function login(email: string, password: string): Promise<TokenPair> {
  return api.post<TokenPair>(`${BASE}/login`, { email, password }, { skipAuthRefresh: true });
}

export function register(payload: RegisterPayload): Promise<User> {
  return api.post<User>(`${BASE}/register`, payload, { skipAuthRefresh: true });
}

export function me(options: { skipAuthRefresh?: boolean } = {}): Promise<MeResponse> {
  return api.get<MeResponse>(`${BASE}/me`, options);
}

export function switchSpace(spaceId: string): Promise<TokenPair> {
  return api.post<TokenPair>(`${BASE}/switch-space`, { space_id: spaceId });
}

/** 邀请接受端点在 /identity 下（不是 /identity/auth），需要登录态 + 邮箱匹配。 */
export function acceptInvitation(
  token: string,
): Promise<{ space_id: string; role: string; status: string }> {
  return api.post('/identity/invitations/accept', { token });
}