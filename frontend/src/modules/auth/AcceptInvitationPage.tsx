import { useState } from 'react';
import type { FormEvent, ReactElement } from 'react';
import { Link, useSearchParams } from 'react-router-dom';

import { ApiError } from '../../kernel/api/client';
import { acceptInvitation } from '../../kernel/api/identity';
import { useAuth } from '../../kernel/auth/useAuth';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { useToast } from '../../kernel/ui/Toast';
import './auth.css';

/**
 * ``/accept-invitation?token=...``：接受空间邀请的公共入口（UX-P1-2）。
 *
 * 后端 ``POST /identity/invitations/accept`` 要求登录态 + 账号已激活 + 邮箱与
 * 邀请邮箱一致，所以未登录时先引导登录并带 ``next`` 回到本页（token 保留在 URL）。
 * 接受成功后 ``reload()`` 重新拉取 /auth/me，让新加入的 space 立即出现在空间列表。
 */
export default function AcceptInvitationPage(): ReactElement {
  const { status, reload } = useAuth();
  const toast = useToast();
  const [searchParams] = useSearchParams();

  const tokenFromUrl = searchParams.get('token')?.trim() ?? '';
  const [token, setToken] = useState(tokenFromUrl);
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [accepted, setAccepted] = useState(false);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    if (submitting) return;
    setFormError(null);
    const value = token.trim();
    if (!value) {
      setFormError('请填写邀请 token。');
      return;
    }
    setSubmitting(true);
    try {
      const membership = await acceptInvitation(value);
      await reload();
      setAccepted(true);
      toast.success(`已加入空间（角色：${membership.role}）`);
    } catch (error) {
      setFormError(error instanceof ApiError ? error.displayMessage : '接受邀请失败');
    } finally {
      setSubmitting(false);
    }
  };

  if (status === 'loading') {
    return (
      <div className="auth auth--single">
        <div className="auth-card">
          <LoadingBlock label="正在校验登录状态…" />
        </div>
      </div>
    );
  }

  if (status === 'anonymous') {
    const next = `/accept-invitation${tokenFromUrl ? `?token=${encodeURIComponent(tokenFromUrl)}` : ''}`;
    return (
      <div className="auth auth--single">
        <div className="auth-card">
          <span className="auth-card__glyph" aria-hidden="true">
            ✉️
          </span>
          <h1 className="auth-card__title">接受空间邀请</h1>
          <p className="muted">
            接受邀请需要先登录。请使用<strong>与邀请邮箱一致</strong>的账号登录，之后会自动回到本页。
          </p>
          <Link className="btn btn--primary btn--block" to={`/login?next=${encodeURIComponent(next)}`}>
            去登录
          </Link>
          <p className="auth-card__foot">
            接受邀请使用已有账号即可；若尚未注册，请先<Link to="/register">创建账号</Link>并由管理员激活。
          </p>
        </div>
      </div>
    );
  }

  if (accepted) {
    return (
      <div className="auth auth--single">
        <div className="auth-card">
          <span className="auth-card__glyph" aria-hidden="true">
            ✅
          </span>
          <h1 className="auth-card__title">已加入空间</h1>
          <p className="muted">邀请已接受，空间列表已更新，现在可以开始学习了。</p>
          <Link className="btn btn--primary btn--block" to="/dashboard">
            进入今日任务
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="auth auth--single">
      <form className="auth-card" onSubmit={(event) => void handleSubmit(event)} noValidate>
        <header className="auth-card__header">
          <h2 className="auth-card__title">接受空间邀请</h2>
          <p className="muted">粘贴对方发来的邀请 token，加入对应的学习空间。</p>
        </header>

        {formError ? (
          <p className="auth-card__error" role="alert">
            {formError}
          </p>
        ) : null}

        <div className="field">
          <label htmlFor="invite-token">邀请 token</label>
          <input
            id="invite-token"
            className="input"
            placeholder="粘贴邀请 token"
            value={token}
            disabled={submitting}
            onChange={(event) => setToken(event.target.value)}
          />
          <span className="field__hint">
            需使用与邀请邮箱一致的已激活账号；一个 token 只能使用一次。
          </span>
        </div>

        <button type="submit" className="btn btn--primary btn--block" disabled={submitting}>
          {submitting ? '接受中…' : '接受邀请'}
        </button>

        <p className="auth-card__foot">
          <Link to="/dashboard">返回今日任务</Link>
        </p>
      </form>
    </div>
  );
}
