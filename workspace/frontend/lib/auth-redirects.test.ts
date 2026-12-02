import { afterEach, describe, expect, it, vi } from 'vitest';
import { goToCentralLogin, goToCentralLogout, redirectToLogin } from './auth-redirects';

afterEach(() => vi.unstubAllGlobals());
describe('desktop account boundaries', () => {
  it('uses desktop sign-in instead of navigating the embedded app to the account site', () => {
    const signIn = vi.fn();
    const location = { hostname:'workspace', href:'openagents://workspace/index.html#/team' };
    vi.stubGlobal('window', { location, __oaHost__:{ signIn } });
    goToCentralLogin();
    expect(signIn).toHaveBeenCalledOnce();
    expect(location.href).toBe('openagents://workspace/index.html#/team');
  });
  it('does not navigate to central logout after the host clears its session', async () => {
    const signOut = vi.fn().mockResolvedValue(undefined);
    const location = { hostname:'workspace', href:'openagents://workspace/index.html#/team' };
    vi.stubGlobal('window', { location, __oaHost__:{} });
    await goToCentralLogout(signOut);
    expect(signOut).toHaveBeenCalledOnce();
    expect(location.href).toBe('openagents://workspace/index.html#/team');
  });
  it('preserves the central login flow in the web app', () => {
    const location = { hostname:'workspace.openagents.org', href:'https://workspace.openagents.org/team' };
    vi.stubGlobal('window', { location });
    goToCentralLogin();
    expect(location.href).toBe('https://openagents.org/login?returnTo=https%3A%2F%2Fworkspace.openagents.org%2Fteam');
  });
});

it('redirects signed-out preview visitors to login with a return path', () => {
  const replace = vi.fn();
  vi.stubGlobal('window', { location: { hostname: 'workspace-preview.openagents.org', pathname: '/team/settings/members', search: '?x=1', hash: '', replace } });
  redirectToLogin();
  expect(replace).toHaveBeenCalledWith('/login?returnTo=%2Fteam%2Fsettings%2Fmembers%3Fx%3D1');
});


it('preserves the exact preview invitation when using central login', () => {
  const href = 'https://workspace-preview.openagents.org/invite/invite-token';
  const location = { hostname: 'workspace-preview.openagents.org', href };
  vi.stubGlobal('window', { location });
  const popup = vi.fn();
  goToCentralLogin(popup, { forceCentral: true });
  expect(popup).not.toHaveBeenCalled();
  const login = new URL(location.href);
  expect(login.origin + login.pathname).toBe('https://openagents.org/login');
  expect(login.searchParams.get('returnTo')).toBe(href);
});

it('can bypass inline login even on localhost', () => {
  const location = { hostname: 'localhost', href: 'http://localhost:3000/invite/test' };
  vi.stubGlobal('window', { location });
  const popup = vi.fn();
  goToCentralLogin(popup, { forceCentral: true });
  expect(popup).not.toHaveBeenCalled();
  expect(location.href).toContain('https://openagents.org/login?returnTo=');
});

it('ends the central session on the hosted web app', async () => {
  const location = { hostname: 'workspace.openagents.org', href: 'https://workspace.openagents.org/team' };
  vi.stubGlobal('window', { location });
  await goToCentralLogout(vi.fn().mockResolvedValue(undefined));
  expect(location.href).toBe('https://openagents.org/logout');
});

it('preserves the central login return URL when switching accounts', async () => {
  const href = 'https://workspace.openagents.org/jam/example?preview=1';
  const location = { hostname: 'workspace.openagents.org', href };
  vi.stubGlobal('window', { location });
  await goToCentralLogout(vi.fn().mockResolvedValue(undefined), { switchAccount: vi.fn() });
  const login = new URL(location.href);
  expect(login.origin + login.pathname).toBe('https://openagents.org/login');
  expect(login.searchParams.get('returnTo')).toBe(href);
});

describe('door sign-out', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  async function loadDoorLogout() {
    vi.stubEnv('NEXT_PUBLIC_DOOR_LOGIN', '1');
    vi.resetModules();
    return (await import('./auth-redirects')).goToCentralLogout;
  }

  it('clears the Workspace session and sends sign-out through the door to the home page', async () => {
    const logout = await loadDoorLogout();
    const location = { href: 'https://team.erawan.cloud/app', pathname: '/app', search: '', hash: '' };
    const signOut = vi.fn().mockResolvedValue(undefined);
    const removeItem = vi.fn();
    vi.stubGlobal('window', { location });
    vi.stubGlobal('localStorage', { removeItem });

    await logout(signOut);

    expect(signOut).toHaveBeenCalledOnce();
    expect(removeItem).toHaveBeenCalledWith('oa_workspace_session');
    expect(location.href).toBe('/oauth2/sign_out?rd=%2F');
  });

  it('preserves a protected Jam URL when switching accounts through the door', async () => {
    const logout = await loadDoorLogout();
    const href = 'https://team.erawan.cloud/jam/example?preview=1#thread';
    const location = { href, pathname: '/jam/example', search: '?preview=1', hash: '#thread' };
    const switchAccount = vi.fn();
    vi.stubGlobal('window', { location });

    await logout(vi.fn().mockResolvedValue(undefined), { switchAccount });

    const target = new URL(location.href, href);
    expect(target.pathname).toBe('/oauth2/sign_out');
    expect(target.searchParams.get('rd')).toBe('/jam/example?preview=1#thread');
    expect(switchAccount).not.toHaveBeenCalled();
  });
});
