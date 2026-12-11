/**
 * admin 模块 API 层。
 *
 * 全部走后端既有接口，不新增/不绕过任何契约：
 *
 * | 功能            | 接口 |
 * | --------------- | ---- |
 * | 贡献待审核列表  | `GET  /questions/contributions?status=pending` |
 * | 审核（通过/拒绝）| `POST /questions/contributions/{id}/review` |
 * | 空间列表        | `GET  /identity/spaces` |
 * | 新建空间        | `POST /identity/spaces` |
 * | 成员列表        | `GET  /identity/spaces/{id}/members` |
 * | 邀请成员        | `POST /identity/spaces/{id}/invite` |
 * | 移除成员        | `DELETE /identity/spaces/{id}/members/{user_id}` |
 * | 待确认列表      | `GET  /platform/confirmations?status=pending` |
 * | 接受 / 拒绝     | `POST /platform/confirmations/{id}/accept|reject` |
 * | 平台管理员列表  | `GET  /identity/admin/users`（渲染贡献人姓名 + 用户激活页）|
 * | 激活账号        | `POST /identity/admin/users/{user_id}/activate` |
 *
 * 角色来自 `GET /identity/auth/me` 的 `user.platform_role`，由 kernel 的
 * ``AuthProvider`` 在启动/登录时拉取并缓存在 ``useAuth().user`` 中（本模块不重复请求）。
 *
 * 所有请求都经 ``kernel/api/client``：统一 Bearer 鉴权、401 刷新、错误信封转
 * ``ApiError``（``displayMessage`` 自带后端 ``code``，可直接给 toast）。
 */
import { api, request } from '../../kernel/api/client';
import type { Question, SpaceAccess, User } from '../../kernel/api/types';

const QUESTIONS = '/questions';
const IDENTITY = '/identity';
const PLATFORM = '/platform';

// ------------------------------------------------------------- contributions

/** `ContributionOut`：后端只回传来源题 id，不回传题干（见 report「未联调项」）。 */
export interface ContributionPreprocess {
  source?: string;
  pii_scrubbed?: boolean;
  pii_findings?: string[];
  checks?: Record<string, boolean>;
  quality_evidence?: Record<string, unknown>;
  generated_at?: string;
  /** 后端若未来补上题干预览，这里会直接生效（当前恒为空）。 */
  stem_preview?: string;
  [key: string]: unknown;
}

export interface Contribution {
  contribution_id: string;
  source_question_id: string;
  contributor_user_id: string;
  target_stage_tag: string | null;
  status: string;
  submit_note: string | null;
  ai_preprocess: ContributionPreprocess;
  published_question_id: string | null;
  created_at: string;
}

export interface ContributionList {
  items: Contribution[];
  total: number;
}

/** `GET /questions/contributions`；`status=null` 表示全部状态。 */
export function listContributions(
  status: string | null = 'pending',
  limit = 100,
): Promise<ContributionList> {
  return api.get<ContributionList>(`${QUESTIONS}/contributions`, {
    query: { status: status ?? undefined, limit },
  });
}

/** 审核结果里 ``question`` 只会在 approve 时非空。 */
export interface ReviewResult {
  contribution: Contribution;
  question: Question | null;
  idempotent: boolean;
}

export interface ReviewPayload {
  /** 后端 `ReviewAction` 还接受 ``edit``，本页只暴露通过/拒绝两种。 */
  action: 'approve' | 'reject';
  /** 仅 approve 生效；键必须是后端 `_PUBLISHABLE` 白名单里的字段。 */
  edits?: Record<string, unknown>;
  reason?: string | null;
  independent_evidence?: boolean;
}

/** `POST /questions/contributions/{id}/review` —— 仅平台管理员。 */
export function reviewContribution(
  contributionId: string,
  payload: ReviewPayload,
): Promise<ReviewResult> {
  return api.post<ReviewResult>(
    `${QUESTIONS}/contributions/${encodeURIComponent(contributionId)}/review`,
    payload,
  );
}

// --------------------------------------------------------------------- spaces

/**
 * `GET /identity/spaces` —— 我参与的空间（含我在该空间的角色）。
 * 与 ``useAuth().spaces`` 同源，但这里单独拉取，保证新建空间后能立即看到。
 */
export function listSpaces(): Promise<SpaceAccess[]> {
  return api.get<SpaceAccess[]>(`${IDENTITY}/spaces`);
}

export interface CreateSpacePayload {
  name: string;
  /** 蛇形小写标签，例如 middle / high / college。 */
  stage_tag: string;
  /** individual | class | mixed。 */
  kind: string;
}

/** `POST /identity/spaces` —— 创建者成为 owner 成员。 */
export function createSpace(payload: CreateSpacePayload): Promise<SpaceAccess['space']> {
  return api.post<SpaceAccess['space']>(`${IDENTITY}/spaces`, payload);
}

/** `MemberOut`：成员列表项。 */
export interface SpaceMember {
  space_id: string;
  user_id: string;
  role: string;
  status: string;
  email: string;
  display_name: string | null;
  joined_at: string | null;
}

/** `GET /identity/spaces/{id}/members` —— 要求是空间 active 成员。 */
export function listMembers(spaceId: string, status = 'active'): Promise<SpaceMember[]> {
  return api.get<SpaceMember[]>(
    `${IDENTITY}/spaces/${encodeURIComponent(spaceId)}/members`,
    { query: { status } },
  );
}

/** `InvitationOut`：token 只回传这一次，需要人工转给被邀请人。
 *
 * `email_sent` 表示后端是否已经把邀请链接发到了对方邮箱（配置了 SMTP 才会为
 * true）。无论真假，`token` 都照常返回，所以「复制链接」永远是兜底路径。
 */
export interface Invitation {
  token: string;
  space_id: string;
  email: string;
  role: string;
  expires_at: string;
  email_sent?: boolean;
}

/** `POST /identity/spaces/{id}/invite` —— owner/teacher（邀请 owner 需 owner）。 */
export function inviteMember(
  spaceId: string,
  payload: { email: string; role: string },
): Promise<Invitation> {
  return api.post<Invitation>(
    `${IDENTITY}/spaces/${encodeURIComponent(spaceId)}/invite`,
    payload,
  );
}

/** `DELETE /identity/spaces/{id}/members/{user_id}` —— 204，无响应体。 */
export function removeMember(spaceId: string, userId: string): Promise<void> {
  return request<void>(
    `${IDENTITY}/spaces/${encodeURIComponent(spaceId)}/members/${encodeURIComponent(userId)}`,
    { method: 'DELETE' },
  );
}

// -------------------------------------------------------------- confirmations

/** 后端 ``PendingConfirmationService.list`` 的行（dict，无 Pydantic 模型）。 */
export interface Confirmation {
  id: string;
  kind: string;
  space_id: string;
  user_id: string | null;
  payload: Record<string, unknown>;
  dedupe_key: string;
  status: string;
  resolved_by: string | null;
  resolved_at: string | null;
  resolution_note: string | null;
  created_at: string | null;
}

/** `GET /platform/confirmations` —— 当前 space 的待确认项（非管理员也可读）。 */
export function listConfirmations(
  status: string | null = 'pending',
  limit = 50,
): Promise<Confirmation[]> {
  return api.get<Confirmation[]>(`${PLATFORM}/confirmations`, {
    query: { status: status ?? undefined, limit },
  });
}

export interface ConfirmationResolved {
  id: string;
  status: string;
}

/** `POST /platform/confirmations/{id}/accept`（body 可空）。 */
export function acceptConfirmation(
  confirmationId: string,
  note?: string | null,
): Promise<ConfirmationResolved> {
  return api.post<ConfirmationResolved>(
    `${PLATFORM}/confirmations/${encodeURIComponent(confirmationId)}/accept`,
    note ? { note } : undefined,
  );
}

/** `POST /platform/confirmations/{id}/reject`（body 可空）。 */
export function rejectConfirmation(
  confirmationId: string,
  note?: string | null,
): Promise<ConfirmationResolved> {
  return api.post<ConfirmationResolved>(
    `${PLATFORM}/confirmations/${encodeURIComponent(confirmationId)}/reject`,
    note ? { note } : undefined,
  );
}

// ------------------------------------------------------------------ admin users

/**
 * `GET /identity/admin/users` —— 仅平台管理员。
 *
 * 贡献记录只有 ``contributor_user_id``，没有邮箱/昵称；审核页用这份列表把 id
 * 映射成人名。失败不阻塞审核（页面降级显示短 id）。
 */
export function listAdminUsers(limit = 200): Promise<User[]> {
  return api.get<User[]>(`${IDENTITY}/admin/users`, { query: { limit, offset: 0 } });
}

/**
 * `POST /identity/admin/users/{user_id}/activate` —— 仅平台管理员。
 *
 * 注册出来的账号默认 ``is_active=false``（登录返回 403 ``account_inactive``），
 * 由平台管理员在这里激活；返回更新后的 ``UserOut``。
 * 反向接口 ``/deactivate`` 也存在，但停用会吊销 refresh token，风险更高，
 * 本页刻意不暴露「一键停用」，只在列表里标识状态。
 */
export function activateUser(userId: string): Promise<User> {
  return api.post<User>(
    `${IDENTITY}/admin/users/${encodeURIComponent(userId)}/activate`,
  );
}