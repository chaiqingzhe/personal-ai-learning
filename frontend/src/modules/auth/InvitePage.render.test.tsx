/**
 * 邀请落地页 ``/invite`` 的三态与错误分类回归（SSR；项目不引 jsdom）。
 *
 * 验收要求「成功 / 失效 / 过期」三态可区分且各自给出出口；另外覆盖：
 * 未登录（跳登录并带回 token）、缺 token、邮箱不一致、网络错误可重试。
 * 错误分类是纯函数，直接按后端错误码断言，避免把「过期」误写成「失效」。
 */
import { renderToStaticMarkup } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import { ApiError } from '../../kernel/api/client';
import { classifyInviteFailure, InviteLandingView, roleLabel } from './InvitePage';
import type { InviteState } from './InvitePage';

function render(state: InviteState, token = 'tok-123'): string {
  return renderToStaticMarkup(
    <MemoryRouter>
      <InviteLandingView state={state} token={token} onRetry={() => undefined} />
    </MemoryRouter>,
  );
}

describe('InviteLandingView：成功 / 失效 / 过期三态', () => {
  it('成功：显示已加入空间、中文角色与进入今日任务出口', () => {
    const html = render({ kind: 'success', spaceId: 'space-1', role: 'student' });
    expect(html).toContain('已加入学习空间');
    expect(html).toContain('学生');
    expect(html).toContain('/dashboard');
    expect(html).not.toContain('邀请已失效');
  });

  it('失效：明确说「不存在 / 已被使用 / 已被撤销」，不是笼统失败', () => {
    const html = render({ kind: 'invalid' });
    expect(html).toContain('邀请已失效');
    expect(html).toContain('只能接受一次');
    expect(html).not.toContain('邀请已过期');
  });

  it('过期：说明 7 天有效期，并给「换 token」出口', () => {
    const html = render({ kind: 'expired' });
    expect(html).toContain('邀请已过期');
    expect(html).toContain('7 天');
    expect(html).toContain('/accept-invitation');
  });
});

describe('InviteLandingView：其它边界态', () => {
  it('未登录：引导登录，并把 /invite?token=… 编进 next（登录后自动回来接受）', () => {
    const html = render({ kind: 'anonymous' });
    expect(html).toContain('先登录，再接受邀请');
    expect(html).toContain('/login?next=');
    expect(html).toContain(encodeURIComponent('/invite?token=tok-123'));
  });

  it('缺 token：提示链接不完整并给手动输入入口', () => {
    const html = render({ kind: 'missing_token' }, '');
    expect(html).toContain('邀请链接不完整');
    expect(html).toContain('/accept-invitation');
  });

  it('邮箱不一致：提示换账号登录', () => {
    const html = render({ kind: 'email_mismatch' });
    expect(html).toContain('账号与邀请邮箱不一致');
    expect(html).toContain('/login?next=');
  });

  it('网络/未知错误：显示错误文案 + 重试按钮，不白屏', () => {
    const html = render({ kind: 'error', message: '网络请求失败，请确认后端已启动。' });
    expect(html).toContain('接受邀请失败');
    expect(html).toContain('网络请求失败');
    expect(html).toContain('重试');
  });

  it('loading：显示校验中，不显示任何结果态', () => {
    const html = render({ kind: 'loading' });
    expect(html).toContain('正在接受邀请');
    expect(html).not.toContain('已加入学习空间');
  });
});

describe('classifyInviteFailure：按后端 code 分流，且过期≠失效', () => {
  const apiError = (status: number, code: string, message = 'x'): ApiError =>
    new ApiError({ status, code, message });

  it('invitation_expired → expired', () => {
    expect(classifyInviteFailure(apiError(404, 'invitation_expired'))).toEqual({ kind: 'expired' });
  });

  it('invitation_not_found → invalid', () => {
    expect(classifyInviteFailure(apiError(404, 'invitation_not_found'))).toEqual({
      kind: 'invalid',
    });
  });

  it('invite_email_mismatch → email_mismatch', () => {
    expect(classifyInviteFailure(apiError(403, 'invite_email_mismatch'))).toEqual({
      kind: 'email_mismatch',
    });
  });

  it('网络错误 → error 且保留可读文案（可重试）', () => {
    const state = classifyInviteFailure(apiError(0, 'network_error', '网络请求失败'));
    expect(state.kind).toBe('error');
    if (state.kind === 'error') expect(state.message).toContain('网络请求失败');
  });

  it('非 ApiError 的未知异常 → error，不抛异常', () => {
    const state = classifyInviteFailure(new Error('boom'));
    expect(state.kind).toBe('error');
    if (state.kind === 'error') expect(state.message).toBe('boom');
  });
});

describe('roleLabel', () => {
  it('已知角色给中文，未知角色原样展示', () => {
    expect(roleLabel('owner')).toBe('管理员');
    expect(roleLabel('teacher')).toBe('老师');
    expect(roleLabel('student')).toBe('学生');
    expect(roleLabel('auditor')).toBe('auditor');
  });
});
