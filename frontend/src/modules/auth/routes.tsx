import type { RouteObject } from 'react-router-dom';

import AcceptInvitationPage from './AcceptInvitationPage';
import LoginPage from './LoginPage';
import LogoutPage from './LogoutPage';
import RegisterPage from './RegisterPage';

export const routes: RouteObject[] = [
  { path: 'login', element: <LoginPage /> },
  { path: 'register', element: <RegisterPage /> },
  { path: 'logout', element: <LogoutPage /> },
  { path: 'accept-invitation', element: <AcceptInvitationPage /> },
];