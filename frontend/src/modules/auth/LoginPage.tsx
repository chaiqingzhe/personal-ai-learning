import { useEffect, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';

import { ApiError } from '../../kernel/api/client';
import { useAuth } from '../../kernel/auth/useAuth';
import { useToast } from '../../kernel/ui/Toast';
import { createUuid, isUuid } from './api';
import './auth.css';

/** 只接受站内路径，避免 ``?next=https://evil`` 这类开放重定向。 */
function safeNext(raw: string | null): string {
  if (!raw) return '/';
  if (!raw.startsWith('/') || raw.startsWith('//')) return '/';
  return raw;
}

export default function LoginPage(): ReactElement {
  const { status, login, devLogin, devLoginEnabled } = useAuth();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const toast = useToast();
  const next = safeNext(searchParams.get('next'));

  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  // 429 限流倒计时（秒）：期间禁用提交，避免越点越锁。
  const [retryAfter, setRetryAfter] = useState(0);

  useEffect(() => {
    if (retryAfter <= 0) return undefined;
    const timer = window.setTimeout(() => setRetryAfter((value) => value - 1), 1000);
    return () => window.clearTimeout(timer);
  }, [retryAfter]);

  const [devOpen, setDevOpen] = useState(false);
  const [devUserId, setDevUserId] = useState('');
  const [devSpaceId, setDevSpaceId] = useState('');
  const [devRole, setDevRole] = useState('member');
  const [devError, setDevError] = useState<string | null>(null);

  if (status === 'authenticated') {
    return <Navigate to={next} replace />;
  }

  const handleSubmit = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    if (submitting) return;
    setFormError(null);

    if (!email.trim() || !password) {
      setFormError('请输入邮箱和密码。');
      return;
    }

    setSubmitting(true);
    try {
      await login(email.trim(), password);
      toast.success('登录成功');
      // 登录后 AuthProvider 会切到 authenticated，上面的 <Navigate> 负责跳转。
    } catch (error) {
      const message = error instanceof ApiError ? error.displayMessage : '登录失败';
      setFormError(message);
      if (error instanceof ApiError && error.status === 429) {
        // 后端 Retry-After 缺失时给一个保守的默认等待，避免用户立即重试。
        setRetryAfter(Math.max(1, error.retryAfter ?? 5));
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleDevLogin = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    if (submitting) return;
    setDevError(null);

    if (!isUuid(devUserId) || !isUuid(devSpaceId)) {
      setDevError('X-User-Id 与 X-Space-Id 都必须是合法 UUID。');
      return;
    }

    setSubmitting(true);
    try {
      await devLogin({ userId: devUserId.trim(), spaceId: devSpaceId.trim(), role: devRole });
      toast.success('已进入开发者会话');
    } catch (error) {
      setDevError(error instanceof ApiError ? error.displayMessage : '开发者登录失败');
    } finally {
      setSubmitting(false);
    }
  };

  const fillRandomUuids = (): void => {
    setDevUserId(createUuid());
    setDevSpaceId(createUuid());
    setDevError(null);
  };

  return (
    <div className="auth">
      <div className="auth__aside">
        <span className="auth__mark" aria-hidden="true">
          AI
        </span>
        <h1 className="auth__headline">
          把「今天学什么」
          <br />
          变成一件不用想的事
        </h1>
        <p className="auth__lede">
          知识点掌握状态、今日任务与作答证据都来自同一套后端契约。
          登录后即可看到你的学习模块。
        </p>
        <ul className="auth__points">
          <li>今日任务与负荷上限由后端调度器给出，前端不重算</li>
          <li>每次作答都留下证据权重，不同提示等级分开记</li>
          <li>掌握状态五级展示，区间与不确定性不直接吓人</li>
        </ul>
      </div>

      <div className="auth__panel">
        <form className="auth-card" onSubmit={(event) => void handleSubmit(event)} noValidate>
          <header className="auth-card__header">
            <h2 className="auth-card__title">登录</h2>
            <p className="muted">使用邮箱与密码进入你的学习空间。</p>
          </header>

          {formError ? (
            <p className="auth-card__error" role="alert">
              {formError}
            </p>
          ) : null}

          <div className="field">
            <label htmlFor="login-email">邮箱</label>
            <input
              id="login-email"
              className="input"
              type="email"
              autoComplete="email"
              placeholder="you@example.com"
              value={email}
              disabled={submitting}
              onChange={(event) => setEmail(event.target.value)}
            />
          </div>

          <div className="field">
            <label htmlFor="login-password">密码</label>
            <input
              id="login-password"
              className="input"
              type="password"
              autoComplete="current-password"
              placeholder="••••••••"
              value={password}
              disabled={submitting}
              onChange={(event) => setPassword(event.target.value)}
            />
          </div>

          <button
            type="submit"
            className="btn btn--primary btn--block"
            disabled={submitting || retryAfter > 0}
          >
            {submitting
              ? '登录中…'
              : retryAfter > 0
                ? `请 ${retryAfter} 秒后再试`
                : '登录'}
          </button>

          <p className="auth-card__foot">
            还没有账号？<Link to="/register">注册</Link>
            <span className="muted">（注册后需管理员激活）</span>
          </p>
        </form>

        {devLoginEnabled ? (
          <section className="dev-panel">
            <button
              type="button"
              className="dev-panel__toggle"
              aria-expanded={devOpen}
              onClick={() => setDevOpen((open) => !open)}
            >
              <span>开发者登录</span>
              <span aria-hidden="true">{devOpen ? '收起' : '展开'}</span>
            </button>

            {devOpen ? (
              <form className="dev-panel__body" onSubmit={(event) => void handleDevLogin(event)}>
                <p className="dev-panel__hint">
                  直接写 <code>X-User-Id</code> / <code>X-Space-Id</code> / <code>X-Role</code>{' '}
                  开发头，跳过 JWT 流程。需要后端开 <code>dev_auth_enabled</code>（默认开）。
                </p>

                {devError ? (
                  <p className="auth-card__error" role="alert">
                    {devError}
                  </p>
                ) : null}

                <div className="field">
                  <label htmlFor="dev-user">X-User-Id</label>
                  <input
                    id="dev-user"
                    className="input"
                    placeholder="00000000-0000-0000-0000-000000000000"
                    value={devUserId}
                    disabled={submitting}
                    onChange={(event) => setDevUserId(event.target.value)}
                  />
                </div>

                <div className="field">
                  <label htmlFor="dev-space">X-Space-Id</label>
                  <input
                    id="dev-space"
                    className="input"
                    placeholder="00000000-0000-0000-0000-000000000000"
                    value={devSpaceId}
                    disabled={submitting}
                    onChange={(event) => setDevSpaceId(event.target.value)}
                  />
                </div>

                <div className="field">
                  <label htmlFor="dev-role">X-Role</label>
                  <select
                    id="dev-role"
                    className="select"
                    value={devRole}
                    disabled={submitting}
                    onChange={(event) => setDevRole(event.target.value)}
                  >
                    <option value="member">member</option>
                    <option value="owner">owner</option>
                    <option value="teacher">teacher</option>
                    <option value="admin">admin</option>
                  </select>
                </div>

                <div className="row">
                  <button
                    type="submit"
                    className="btn btn--primary btn--sm"
                    disabled={submitting}
                  >
                    以开发者身份进入
                  </button>
                  <button
                    type="button"
                    className="btn btn--ghost btn--sm"
                    onClick={fillRandomUuids}
                    disabled={submitting}
                  >
                    生成一对 UUID
                  </button>
                </div>

                <p className="dev-panel__hint">
                  UUID 必须在后端数据库里真实存在（用户 + 空间成员关系），否则业务接口会
                  403/404。没有种子数据时，可先用后端测试 fixtures 里的 id。
                </p>
              </form>
            ) : null}
          </section>
        ) : null}

        <p className="auth__legal">
          本地自托管 · 你的作答证据只存在这台服务器上。{' '}
          <button type="button" className="link-btn" onClick={() => navigate('/')}>
            返回首页
          </button>
        </p>
      </div>
    </div>
  );
}