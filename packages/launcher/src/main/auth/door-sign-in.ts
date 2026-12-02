import crypto from "crypto"

import { SIGN_IN_RETURN } from "../../shared/erawan"
import { authFetch } from "./http"

/**
 * Signing in through the Workspace's door (oauth2-proxy with the company's
 * Google), the way the phone app does it.
 *
 * The system browser opens the door's own sign-in, which then goes to
 * /door/app-start; that redirects to pixelteam://auth with a two-minute code.
 * The code is bound to a verifier only this process holds (PKCE S256), so one
 * caught by another app, or planted by a link, is worth nothing. The app
 * trades both for a 30-day session at POST /v1/auth/app-session.
 */

const TIMEOUT_MS = 5 * 60 * 1000

export interface DoorSession {
  session_token?: string
  expires_at?: string
  email?: string
  display_name?: string | null
}

export interface DoorSignIn {
  /** What to open in the system browser. */
  url: string
  /** The session, once the browser comes back; rejects on timeout or close. */
  result: Promise<DoorSession>
  /** Idempotent. */
  close: () => void
}

let pending: ((back: URLSearchParams) => void) | null = null

export function startDoorSignIn(origin: string): DoorSignIn {
  const verifier = crypto.randomBytes(48).toString("base64url")
  const challenge = crypto.createHash("sha256").update(verifier).digest("base64url")
  const after = `/door/app-start?challenge=${encodeURIComponent(challenge)}`

  let close = (): void => {}
  const back = new Promise<URLSearchParams>((resolve, reject) => {
    const timer = setTimeout(() => close(), TIMEOUT_MS)
    timer.unref?.()
    const take = (params: URLSearchParams): void => {
      clearTimeout(timer)
      if (pending === take) pending = null
      resolve(params)
    }
    close = () => {
      clearTimeout(timer)
      if (pending === take) pending = null
      reject(new Error("SIGN_IN_TIMED_OUT"))
    }
    pending = take
  })
  const result = back.then(async (params) => {
    const code = params.get("code")
    if (!code) throw new Error("SIGN_IN_EMPTY_HANDOFF")
    const res = await authFetch(`${origin}/v1/auth/app-session`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, verifier }),
    })
    const json = (await res.json().catch(() => null)) as { data?: DoorSession; message?: string } | null
    if (!res.ok || !json?.data?.session_token || !json.data.email)
      throw new Error(json?.message || `HTTP ${res.status}`)
    return json.data
  })
  // A rejection nobody is listening for yet would be an unhandled rejection.
  result.catch(() => {})

  return { url: `${origin}/oauth2/start?rd=${encodeURIComponent(after)}`, result, close }
}

/** A pixelteam:// link the system handed the app. True when it ended a sign-in. */
export function receiveDoorCallback(link: string): boolean {
  if (link !== SIGN_IN_RETURN && !link.startsWith(`${SIGN_IN_RETURN}?`)) return false
  if (!pending) return false
  pending(new URL(link).searchParams)
  return true
}
