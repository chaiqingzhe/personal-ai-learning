/**
 * ``/invite?token=...``：邀请链接的**落地页**。
 *
 * 与 ``/accept-invitation`` 的区别：那一页是「粘贴 token 的表单」；本页只服务
 * 从邮件/IM 点进来的链接——URL 里自带 token，进页面**自动**调用后端
 * ``POST /identity/invitations/accept`` 并直接给出结果，不需要用户再输入。
 *
 * 三态与边界：
 * - 成功：已加入空间，展示角色并给「进入今日任务」出口；
 * - 失效：``invitation_not_found``（不存在 / 已用 / 已撤销）；
 * - 过期：``invitation_expired``（后端邀请 7 天有效）；
 * - 其他：邮箱不一致（需换账号）、网络/未知错误（可重试）、缺 token、未登录（先登录，
 *   ``next`` 带回本页并在登录后自动接受）。
 *
 * 后端接口已存在（identity 模块 ``/identity/invitations/accept``），因此没有「缺接口」缺口。
 */
import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { Link, useSearchParams } from 'react-router-dom';

import { ApiError } from '../../kernel/api/client';
import { acceptInvitation } from '../../kernel/api/identity';
import { useAuth } from '../../kernel/auth/useAuth';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { useToast } from '../../kernel/ui/Toast';
import './auth.css';

export type InviteState =
  | { kind: 'loading' }
  | { kind: 'anonymous' }
  | { kind: 'missing_token' }
  | { kind: 'success'; spaceId: string; role: string }
  | { kind: 'invalid' }
  | { kind: 'expired' }
  | { kind: 'email_mismatch' }
  | { kind: 'error'; message: string | null };

const ROLE_LABELS: Record<string, string> = {
  owner: '管理员',
  teacher: '老师',
  student: '学生',
};

/** 角色英文值 → 中文展示（未知角色原样展示，不吞信息）。 */
export function roleLabel(role: string): string {
  return ROLE_LABELS[role] ?? role;
}

/** 把后端错误码映射成落地页的状态；「过期」和「失效」必须分开说。 */
export function classifyInviteFailure(error: unknown): InviteState {
  if (error instanceof ApiError) {
    if (error.code === 'invitation_expired') return { kind: 'expired' };
    if (error.code === 'invitation_not_found') return { kind: 'invalid' };
    if (error.code === 'invite_email_mismatch') return { kind: 'email_mismatch' };
    return { kind: 'error', message: error.displayMessage };
  }
  return {
    kind: 'error',
    message: error instanceof Error ? error.message : null,
  };
}

/** 邀请页的纯展示层（SSR 可测）：所有状态都在这里给出可证伪的文案与出口。 */
export function InviteLandingView({
  state,
  token,
  onRetry,
}: {
  state: InviteState;
  token: string;
  onRetry: () => void;
}): ReactElement {
  const loginLink = `/login?next=${encodeURIComponent(
    token ? `/invite?token=${encodeURIComponent(token)}` : '/invite',
  )}`;

  const card = (glyph: string, title: string, children: ReactElement | ReactElement[]): ReactElement => (
    <div className="auth auth--single">
      <div className="auth-card">
        <span className="auth-card__glyph" aria-hidden="true">
          {glyph}
        </span>
        <h1 className="auth-card__title">{title}</h1>
        {children}
      </div>
    </div>
  );

  switch (state.kind) {
    case 'loading':
      return card('✉️', '正在接受邀请', [
        <LoadingBlock key="loading" label="正在校验邀请并加入空间…" />,
      ]);

    case 'anonymous':
      return card('🔐', '先登录，再接受邀请', [
        <p key="hint" className="muted">
          接受邀请需要登录，且必须使用<strong>与邀请邮箱一致</strong>的账号。
          登录后会自动回到本页并完成接受。
        </p>,
        <Link key="login" className="btn btn--primary btn--block" to={loginLink}>
          去登录
        </Link>,
        <p key="foot" className="auth-card__foot">
          还没有账号？<Link to="/register">注册</Link>并由管理员激活后再打开邀请链接。
        </p>,
      ]);

    case 'missing_token':
      return card('⚠️', '邀请链接不完整', [
        <p key="hint" className="muted">
          链接里缺少 <code>?token=</code> 参数。请向邀请人索取完整链接，或到
          「接受邀请」页手动粘贴 token。
        </p>,
        <Link key="manual" className="btn btn--primary btn--block" to="/accept-invitation">
          手动输入邀请 token
        </Link>,
      ]);

    case 'success':
      return card('✅', '已加入学习空间', [
        <p key="role" className="muted">
          加入成功，角色：<strong>{roleLabel(state.role)}</strong>。
          {state.spaceId ? ' 该空间已出现在空间列表中，可在右上角切换。' : ''}
        </p>,
        <Link key="dashboard" className="btn btn--primary btn--block" to="/dashboard">
          进入今日任务
        </Link>,
      ]);

    case 'invalid':
      return card('⚠️', '邀请已失效', [
        <p key="hint" className="muted">
          该邀请不存在、已被使用或已被撤销。一个邀请 token 只能接受一次；如果这是别人
          转发的旧链接，请联系空间管理员重新邀请。
        </p>,
        <Link key="login" className="btn btn--ghost btn--block" to={loginLink}>
          用其他账号登录后重试
        </Link>,
      ]);

    case 'expired':
      return card('⏳', '邀请已过期', [
        <p key="hint" className="muted">
          邀请自发出起 7 天内有效，当前链接已过期。请联系空间管理员重新发送邀请。
        </p>,
        <Link key="manual" className="btn btn--ghost btn--block" to="/accept-invitation">
          换一个邀请 token
        </Link>,
      ]);

    case 'email_mismatch':
      return card('📧', '账号与邀请邮箱不一致', [
        <p key="hint" className="muted">
          邀请只能由被邀请邮箱对应的账号接受。请退出当前账号，用收到邀请的邮箱登录后
          重新打开本链接。
        </p>,
        <Link key="login" className="btn btn--ghost btn--block" to={loginLink}>
          换账号登录
        </Link>,
      ]);

    case 'error':
      return card('⚠️', '接受邀请失败', [
        <p key="error" className="auth-card__error" role="alert">
          {state.message ?? '请稍后重试；若持续失败，请联系管理员。'}
        </p>,
        <button key="retry" type="button" className="btn btn--primary btn--block" onClick={onRetry}>
          重试
        </button>,
        <p key="foot" className="auth-card__foot">
          <Link to="/login">返回登录</Link>
        </p>,
      ]);

    default:
      return card('⚠️', '接受邀请失败', [
        <p key="error" className="auth-card__error" role="alert">
          请稍后重试；若持续失败，请联系管理员。
        </p>,
        <button key="retry" type="button" className="btn btn--primary btn--block" onClick={onRetry}>
          重试
        </button>,
      ]);
  }
}

/**
 * 容器：读 ``?token=`` → 登录态就绪后**自动**调用一次接受接口。
 * 失败停留在结果页可重试；不会自动轮询 / 重复提交。
 */
export default function InvitePage(): ReactElement {
  const { status, reload } = useAuth();
  const toast = useToast();
  const [searchParams] = useSearchParams();
  const token = (searchParams.get('token') ?? '').trim();

  const [state, setState] = useState<InviteState>({ kind: 'loading' });
  const [attempt, setAttempt] = useState(0);
  /** 已发起过的 (token, attempt)：防止同一 token 因无关重渲染被重复提交。 */
  const submittedRef = useRef<string | null>(null);

  useEffect(() => {
    if (status === 'loading') {
      setState({ kind: 'loading' });
      return;
    }
    // 没带 token 时先别说「去登录」——登录完也接受不了，直接指出链接不完整。
    if (!token) {
      setState({ kind: 'missing_token' });
      return;
    }
    if (status === 'anonymous') {
      setState({ kind: 'anonymous' });
      return;
    }

    const submissionKey = `${token}#${attempt}`;
    if (submittedRef.current === submissionKey) return;
    submittedRef.current = submissionKey;
    setState({ kind: 'loading' });

    void (async () => {
      try {
        const membership = await acceptInvitation(token);
        setState({ kind: 'success', spaceId: membership.space_id, role: membership.role });
        toast.success('已加入学习空间');
        // 成员关系已建立；刷新空间列表失败只影响下拉列表，不回滚成功态。
        try {
          await reload();
        } catch {
          // 忽略：下次进入页面 / 手动切换空间时会重新拉取。
        }
      } catch (error) {
        setState(classifyInviteFailure(error));
      }
    })();
  }, [status, token, attempt, reload, toast]);

  return (
    <InviteLandingView
      state={state}
      token={token}
      onRetry={() => setAttempt((current) => current + 1)}
    />
  );
}
