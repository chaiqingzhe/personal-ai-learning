import { useEffect, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';

import { ApiError } from '../../kernel/api/client';
import { useAuth } from '../../kernel/auth/useAuth';
import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { EmptyState } from '../../kernel/ui/EmptyState';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { useToast } from '../../kernel/ui/Toast';
import {
  createSpace,
  inviteMember,
  listMembers,
  listSpaces,
  removeMember,
} from './api';
import type { Invitation, SpaceMember } from './api';
import { AdminGate } from './AdminGate';
import {
  formatDateTime,
  shortId,
  spaceKindLabel,
  spaceRoleLabel,
} from './format';
import './admin.css';

/** 与后端 `identity/utils.py::STAGE_TAG_RE` 保持一致，避免必 422 的请求。 */
const STAGE_TAG_RE = /^[a-z][a-z0-9_]{1,31}$/;

const KIND_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'individual', label: '个人（individual）' },
  { value: 'class', label: '班级（class）' },
  { value: 'mixed', label: '混合（mixed）' },
];

const ROLE_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'student', label: '学生（student）' },
  { value: 'teacher', label: '教师（teacher）' },
  { value: 'owner', label: '所有者（owner，需 owner 邀请）' },
];

interface CreateForm {
  name: string;
  stage_tag: string;
  kind: string;
}

interface InviteForm {
  email: string;
  role: string;
}

function roleTone(role: string): string {
  if (role === 'owner') return 'violet';
  if (role === 'teacher') return 'sky';
  return 'slate';
}

function AdminSpacesContent(): ReactElement {
  const { user, currentSpaceId, switchSpace, reload: reloadAuth } = useAuth();
  const toast = useToast();

  const spaces = useAsyncData(listSpaces, [currentSpaceId]);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const spaceItems = spaces.data ?? [];
  const activeSpace =
    spaceItems.find(
      (item) => item.space.space_id === (selectedId ?? currentSpaceId),
    ) ??
    spaceItems[0] ??
    null;
  const activeId = activeSpace?.space.space_id ?? null;

  const members = useAsyncData(
    () => (activeId ? listMembers(activeId) : Promise.resolve([])),
    [activeId],
    { enabled: activeId !== null },
  );

  // 记住上一次成员列表的归属空间，加载新空间时避免闪旧数据。
  const [membersSpaceId, setMembersSpaceId] = useState<string | null>(null);

  const [createForm, setCreateForm] = useState<CreateForm>({
    name: '',
    stage_tag: '',
    kind: 'individual',
  });
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  const [inviteForm, setInviteForm] = useState<InviteForm>({ email: '', role: 'student' });
  const [inviting, setInviting] = useState(false);
  const [inviteError, setInviteError] = useState<string | null>(null);
  const [invitation, setInvitation] = useState<Invitation | null>(null);

  const [switchingId, setSwitchingId] = useState<string | null>(null);
  const [refreshHint, setRefreshHint] = useState<string | null>(null);

  const [pendingRemoveId, setPendingRemoveId] = useState<string | null>(null);
  const [removingId, setRemovingId] = useState<string | null>(null);

  // 新建空间的学段默认跟随当前空间（用户通常在同一学段建空间）。
  useEffect(() => {
    const stage = activeSpace?.space.stage_tag ?? '';
    setCreateForm((previous) =>
      previous.stage_tag ? previous : { ...previous, stage_tag: stage },
    );
  }, [activeSpace?.space.space_id, activeSpace?.space.stage_tag]);

  useEffect(() => {
    if (activeId) setMembersSpaceId(activeId);
  }, [activeId]);

  const activeMembers = members.data ?? [];
  const membersForbidden = members.error?.status === 403;
  const selfUserId = user?.user_id ?? null;

  async function handleCreate(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    setCreateError(null);

    const name = createForm.name.trim();
    const stageTag = createForm.stage_tag.trim();
    if (!name) {
      setCreateError('空间名称不能为空。');
      return;
    }
    if (!STAGE_TAG_RE.test(stageTag)) {
      setCreateError('stage_tag 必须是蛇形小写标签（如 middle、college、high_school）。');
      return;
    }

    setCreating(true);
    try {
      const space = await createSpace({ name, stage_tag: stageTag, kind: createForm.kind });
      toast.success(`已创建空间「${space.name}」，你是该空间的 owner。`);
      setCreateForm({ name: '', stage_tag: stageTag, kind: 'individual' });
      setSelectedId(space.space_id);
      spaces.reload();
      // 侧边栏的空间下拉来自 /auth/me，刷新一次让新空间立刻可选。
      void reloadAuth().catch(() => undefined);
    } catch (error) {
      const message =
        error instanceof ApiError ? error.displayMessage : '创建空间失败，请稍后重试。';
      setCreateError(message);
      toast.error(message);
    } finally {
      setCreating(false);
    }
  }

  async function handleInvite(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    if (!activeId) return;

    setInviteError(null);
    setInvitation(null);

    const email = inviteForm.email.trim();
    if (!email || !email.includes('@')) {
      setInviteError('请填写合法的邮箱地址。');
      return;
    }

    setInviting(true);
    try {
      const result = await inviteMember(activeId, { email, role: inviteForm.role });
      setInvitation(result);
      toast.success(
        result.email_sent
          ? `邀请已创建，邮件已发往 ${result.email}（${spaceRoleLabel(result.role)}）。`
          : `邀请已创建：${result.email}（${spaceRoleLabel(result.role)}），请把链接发给对方。`,
      );
      setInviteForm((previous) => ({ ...previous, email: '' }));
      members.reload();
    } catch (error) {
      const message =
        error instanceof ApiError ? error.displayMessage : '创建邀请失败，请稍后重试。';
      setInviteError(message);
      toast.error(message);
    } finally {
      setInviting(false);
    }
  }

  async function handleCopyToken(token: string): Promise<void> {
    try {
      if (!navigator.clipboard) throw new Error('clipboard_unavailable');
      await navigator.clipboard.writeText(token);
      toast.success('邀请 token 已复制到剪贴板。');
    } catch {
      toast.error('浏览器不允许写剪贴板，请手动选中下方 token 复制。');
    }
  }

  async function handleRemove(member: SpaceMember): Promise<void> {
    if (!activeId) return;
    setRemovingId(member.user_id);
    try {
      await removeMember(activeId, member.user_id);
      toast.success(
        member.user_id === selfUserId
          ? '已退出该空间。'
          : `已移除成员 ${member.display_name ?? member.email}。`,
      );
      setPendingRemoveId(null);
      members.reload();
      void reloadAuth().catch(() => undefined);
    } catch (error) {
      toast.error(
        error instanceof ApiError ? error.displayMessage : '移除成员失败，请稍后重试。',
      );
    } finally {
      setRemovingId(null);
    }
  }

  async function handleSwitch(spaceId: string, name: string): Promise<void> {
    if (spaceId === currentSpaceId) {
      toast.info('已经是当前空间。');
      return;
    }
    setSwitchingId(spaceId);
    try {
      await switchSpace(spaceId);
      setRefreshHint(name);
      toast.info(`已切换到「${name}」。建议刷新页面，让各模块按新空间重新加载。`);
    } catch (error) {
      toast.error(
        error instanceof ApiError ? error.displayMessage : '切换空间失败，请稍后重试。',
      );
    } finally {
      setSwitchingId(null);
    }
  }

  return (
    <div className="page">
      <header className="page__header">
        <div>
          <h1 className="page__title">空间与成员</h1>
          <p className="page__subtitle">
            空间列表来自 <code>GET /identity/spaces</code>；成员与邀请按「当前选中的空间」查询。
            切换空间会调用 <code>POST /identity/auth/switch-space</code> 并重签令牌。
          </p>
        </div>
        <button
          type="button"
          className="btn btn--ghost"
          onClick={() => {
            spaces.reload();
            members.reload();
          }}
          disabled={spaces.loading}
        >
          刷新
        </button>
      </header>

      {refreshHint ? (
        <div className="notice notice--success admin-refresh" role="status">
          <p>
            <strong>已切换到「{refreshHint}」</strong>
          </p>
          <p className="muted">
            令牌已重签，但页面里已加载的数据仍属于旧空间。建议刷新页面，让各模块按新空间重新请求。
          </p>
          <div className="row">
            <button
              type="button"
              className="btn btn--primary btn--sm"
              onClick={() => window.location.reload()}
            >
              立即刷新
            </button>
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={() => setRefreshHint(null)}
            >
              稍后
            </button>
          </div>
        </div>
      ) : null}

      {/* 空间列表 --------------------------------------------------------- */}
      <section className="card admin-section">
        <div className="card__header">
          <h2 className="card__title">① 空间列表</h2>
          <span className="muted">我参与的空间 · 点选查看成员</span>
        </div>

        {spaces.loading ? <LoadingBlock label="加载空间列表…" /> : null}

        {!spaces.loading && spaces.error ? (
          <ErrorState
            error={spaces.error}
            title="空间列表加载失败"
            onRetry={spaces.reload}
            hint="GET /identity/spaces 只需要登录态，不需要 space 上下文。"
          />
        ) : null}

        {!spaces.loading && !spaces.error && spaceItems.length === 0 ? (
          <EmptyState
            glyph="🏫"
            title="还没有加入任何空间"
            description="在下方「新建空间」创建第一个空间，创建者会自动成为 owner。"
            compact
          />
        ) : null}

        {spaceItems.length > 0 ? (
          <ul className="admin-spaces">
            {spaceItems.map((item) => {
              const space = item.space;
              const isActive = space.space_id === activeId;
              const isCurrent = space.space_id === currentSpaceId;
              return (
                <li
                  key={space.space_id}
                  className={`admin-space${isActive ? ' admin-space--selected' : ''}`}
                >
                  <button
                    type="button"
                    className="admin-space__pick"
                    aria-pressed={isActive}
                    onClick={() => setSelectedId(space.space_id)}
                  >
                    <span className="admin-space__name">
                      {space.name}
                      {isCurrent ? (
                        <span className="badge badge--emerald badge--sm">当前空间</span>
                      ) : null}
                    </span>
                    <span className="admin-space__meta muted">
                      {space.stage_tag} · {spaceKindLabel(space.kind)} · 我的角色{' '}
                      {spaceRoleLabel(item.role)} · owner{' '}
                      {shortId(space.owner_user_id)}
                    </span>
                  </button>
                  <div className="admin-space__actions">
                    {isCurrent ? (
                      <span className="muted">已在使用</span>
                    ) : (
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        disabled={switchingId !== null}
                        onClick={() => void handleSwitch(space.space_id, space.name)}
                      >
                        {switchingId === space.space_id ? '切换中…' : '切换到此空间'}
                      </button>
                    )}
                    <span className="admin-space__id mono" title={space.space_id}>
                      {shortId(space.space_id)}
                    </span>
                  </div>
                </li>
              );
            })}
          </ul>
        ) : null}
      </section>

      {/* 新建空间 --------------------------------------------------------- */}
      <section className="card admin-section">
        <div className="card__header">
          <h2 className="card__title">② 新建空间</h2>
          <span className="muted">POST /identity/spaces</span>
        </div>

        <form className="admin-form" onSubmit={(event) => void handleCreate(event)}>
          <div className="admin-form__grid">
            <div className="field">
              <label htmlFor="admin-space-name">名称 name（必填，≤120 字符）</label>
              <input
                id="admin-space-name"
                className="input"
                value={createForm.name}
                maxLength={120}
                placeholder="例如：高二（3）班 · 数学小组"
                onChange={(event) =>
                  setCreateForm((previous) => ({ ...previous, name: event.target.value }))
                }
              />
            </div>
            <div className="field">
              <label htmlFor="admin-space-stage">学段 stage_tag（必填）</label>
              <input
                id="admin-space-stage"
                className="input"
                value={createForm.stage_tag}
                maxLength={32}
                placeholder="例如 middle / college"
                onChange={(event) =>
                  setCreateForm((previous) => ({ ...previous, stage_tag: event.target.value }))
                }
              />
              <p className="field__hint">
                蛇形小写（<code>^[a-z][a-z0-9_]&#123;1,31&#125;$</code>）：决定题目/知识点的学段隔离。
              </p>
            </div>
            <div className="field">
              <label htmlFor="admin-space-kind">类型 kind</label>
              <select
                id="admin-space-kind"
                className="select"
                value={createForm.kind}
                onChange={(event) =>
                  setCreateForm((previous) => ({ ...previous, kind: event.target.value }))
                }
              >
                {KIND_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {createError ? (
            <p className="field__error" role="alert">
              {createError}
            </p>
          ) : null}

          <div className="row">
            <button type="submit" className="btn btn--primary" disabled={creating}>
              {creating ? '创建中…' : '创建空间'}
            </button>
            <button
              type="button"
              className="btn btn--ghost"
              disabled={creating}
              onClick={() => setCreateForm({ name: '', stage_tag: '', kind: 'individual' })}
            >
              清空
            </button>
          </div>
        </form>
      </section>

      {/* 成员 ------------------------------------------------------------- */}
      <section className="card admin-section">
        <div className="card__header">
          <h2 className="card__title">③ 成员与邀请</h2>
          <span className="muted">
            {activeSpace ? (
              <>
                {activeSpace.space.name} · <code>{activeSpace.role}</code>
              </>
            ) : (
              '先选择一个空间'
            )}
          </span>
        </div>

        {!activeId ? (
          <EmptyState glyph="👥" title="还没有选中的空间" description="先在上方选择或创建一个空间。" compact />
        ) : null}

        {activeId && members.loading ? <LoadingBlock label="加载成员列表…" /> : null}

        {activeId && !members.loading && members.error ? (
          membersForbidden ? (
            <div className="notice notice--warn" role="status">
              <p>
                <strong>无法查看成员（403 · <code>{members.error.code}</code>）</strong>
              </p>
              <p className="muted">
                <code>GET /identity/spaces/&#123;id&#125;/members</code> 要求你是该空间的 active
                成员；平台管理员身份不会绕过这条成员校验。当前账号不在「{activeSpace?.space.name}
                」里。
              </p>
              <button type="button" className="btn btn--ghost btn--sm" onClick={members.reload}>
                重试
              </button>
            </div>
          ) : (
            <ErrorState
              error={members.error}
              title="成员列表加载失败"
              onRetry={members.reload}
              hint="需要 space 上下文与该空间的 active 成员身份。"
            />
          )
        ) : null}

        {activeId &&
        !members.loading &&
        !members.error &&
        membersSpaceId === activeId &&
        activeMembers.length === 0 ? (
          <EmptyState
            glyph="👤"
            title="还没有成员"
            description="用下面的邀请表单把成员拉进来。"
            compact
          />
        ) : null}

        {activeMembers.length > 0 ? (
          <ul className="admin-members">
            {activeMembers.map((member) => {
              const isSelf = member.user_id === selfUserId;
              const removable = member.role !== 'owner';
              return (
                <li key={member.user_id} className="admin-member">
                  <div className="admin-member__main">
                    <strong>{member.display_name?.trim() || member.email}</strong>
                    <span className="muted admin-member__sub">
                      {member.email} · 加入 {formatDateTime(member.joined_at)} · id{' '}
                      <span className="mono" title={member.user_id}>
                        {shortId(member.user_id)}
                      </span>
                    </span>
                  </div>
                  <div className="admin-member__actions">
                    <span className={`badge badge--${roleTone(member.role)} badge--sm`}>
                      {spaceRoleLabel(member.role)}
                    </span>
                    {isSelf ? (
                      <span className="badge badge--outline badge--sm">我</span>
                    ) : null}
                    {!removable ? (
                      <span className="muted admin-member__locked">owner 不可移除</span>
                    ) : pendingRemoveId === member.user_id ? (
                      <>
                        <button
                          type="button"
                          className="btn btn--danger btn--sm"
                          disabled={removingId !== null}
                          onClick={() => void handleRemove(member)}
                        >
                          {removingId === member.user_id ? '处理中…' : '确认移除'}
                        </button>
                        <button
                          type="button"
                          className="btn btn--ghost btn--sm"
                          disabled={removingId !== null}
                          onClick={() => setPendingRemoveId(null)}
                        >
                          取消
                        </button>
                      </>
                    ) : (
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        disabled={removingId !== null}
                        onClick={() => setPendingRemoveId(member.user_id)}
                      >
                        {isSelf ? '退出空间' : '移除'}
                      </button>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
        ) : null}

        {/* 邀请 --------------------------------------------------------- */}
        <div className="admin-invite">
          <h3 className="admin-subtitle">邀请成员</h3>
          <p className="muted">
            <code>POST /identity/spaces/&#123;id&#125;/invite</code> 要求你是该空间
            owner/teacher；邀请 owner 还必须是 owner 本人。
            {membersForbidden
              ? ' 当前账号不是该空间的 active 成员，邀请同样会被 403 拒绝。'
              : ''}
          </p>

          <form className="admin-form" onSubmit={(event) => void handleInvite(event)}>
            <div className="admin-form__grid">
              <div className="field">
                <label htmlFor="admin-invite-email">邮箱 email</label>
                <input
                  id="admin-invite-email"
                  className="input"
                  type="email"
                  value={inviteForm.email}
                  maxLength={320}
                  placeholder="member@example.com"
                  onChange={(event) =>
                    setInviteForm((previous) => ({ ...previous, email: event.target.value }))
                  }
                />
              </div>
              <div className="field">
                <label htmlFor="admin-invite-role">角色 role</label>
                <select
                  id="admin-invite-role"
                  className="select"
                  value={inviteForm.role}
                  onChange={(event) =>
                    setInviteForm((previous) => ({ ...previous, role: event.target.value }))
                  }
                >
                  {ROLE_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            {inviteError ? (
              <p className="field__error" role="alert">
                {inviteError}
              </p>
            ) : null}

            <div className="row">
              <button
                type="submit"
                className="btn btn--primary"
                disabled={inviting || !activeId || membersForbidden}
              >
                {inviting ? '创建中…' : '生成邀请'}
              </button>
            </div>
          </form>

          {invitation ? (
            <div className="notice notice--success admin-invitation" role="status">
              <p>
                <strong>
                  邀请已创建：{invitation.email}（{spaceRoleLabel(invitation.role)}）
                </strong>
              </p>
              <p className="muted">
                有效期至 {formatDateTime(invitation.expires_at)}。
                {invitation.email_sent
                  ? `邀请邮件已发送到 ${invitation.email}；如果对方没收到（可能在垃圾箱），也可以用上面的按钮复制链接手动发给对方。`
                  : '系统未配置邮件发送，请复制下面的接受链接，通过微信/QQ 等渠道发给对方。'}{' '}
                token 只在这里显示一次；对方登录后打开接受链接（需使用与邀请邮箱一致的账号）即可加入空间。
              </p>
              <p className="admin-invitation__token mono">{invitation.token}</p>
              <div className="row">
                <button
                  type="button"
                  className="btn btn--primary btn--sm"
                  onClick={() =>
                    void handleCopyToken(
                      `${window.location.origin}/accept-invitation?token=${encodeURIComponent(invitation.token)}`,
                    )
                  }
                >
                  复制接受链接
                </button>
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => void handleCopyToken(invitation.token)}
                >
                  仅复制 token
                </button>
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => setInvitation(null)}
                >
                  关闭
                </button>
              </div>
            </div>
          ) : null}
        </div>
      </section>
    </div>
  );
}

export default function AdminSpacesPage(): ReactElement {
  return (
    <AdminGate>
      <AdminSpacesContent />
    </AdminGate>
  );
}