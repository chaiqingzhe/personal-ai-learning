import type { RouteObject } from 'react-router-dom';

import AcceptInvitationPage from './AcceptInvitationPage';
import InvitePage from './InvitePage';
import LoginPage from './LoginPage';
import LogoutPage from './LogoutPage';
import RegisterPage from './RegisterPage';

export const routes: RouteObject[] = [
  { path: 'login', element: <LoginPage /> },
  { path: 'register', element: <RegisterPage /> },
  { path: 'logout', element: <LogoutPage /> },
  { path: 'accept-invitation', element: <AcceptInvitationPage /> },
  // 邀请落地页：邮件里的链接形如 /invite?token=…，进页面自动接受。
  { path: 'invite', element: <InvitePage /> },
];