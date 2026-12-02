/**
 * What makes this build Pixel Team rather than OpenAgents.
 *
 * Upstream's launcher talks to openagents.org for accounts, updates, analytics
 * and its agent core. This one talks to the Erawan Workspace only. Everything
 * that differs reads from here, so an upstream merge has few places to check:
 * see "The Mac app" in workspace/README-erawan.md.
 */

/** The app's name, in its menus, window, Dock and profile folder. */
export const APP_NAME = "Pixel Team"

/** The Workspace server used when Settings names none. */
export const WORKSPACE_ORIGIN = "https://team.erawan.cloud"

/**
 * Where the door sends the sign-in code: the same address as the phone app's,
 * one of the server's APP_RETURNS (backend app/routers/door_auth.py).
 */
export const SIGN_IN_SCHEME = "pixelteam"
export const SIGN_IN_RETURN = `${SIGN_IN_SCHEME}://auth`

/** Upstream's strings name its app and its Workspace; this build's go there. */
export function rebrand(text: string): string {
  return text
    .replace(/OpenAgents/g, APP_NAME)
    .replace(/workspace\.openagents\.org/g, new URL(WORKSPACE_ORIGIN).host)
}
