import crypto from "crypto"
import { afterEach, describe, expect, it, vi } from "vitest"

const authFetch = vi.hoisted(() => vi.fn())
vi.mock("./http", () => ({ authFetch }))

import { receiveDoorCallback, startDoorSignIn } from "./door-sign-in"

const ORIGIN = "https://team.example"
afterEach(() => authFetch.mockReset())

function challengeOf(url: string): string {
  const after = new URL(url).searchParams.get("rd")!
  return new URL(after, ORIGIN).searchParams.get("challenge")!
}

describe("door sign-in", () => {
  it("trades the code with the verifier its challenge came from", async () => {
    authFetch.mockResolvedValue(new Response(JSON.stringify({ data: { session_token: "t", email: "a@example.test" } })))
    const signIn = startDoorSignIn(ORIGIN)
    expect(signIn.url.startsWith(`${ORIGIN}/oauth2/start?rd=`)).toBe(true)
    expect(receiveDoorCallback("pixelteam://auth?code=abc")).toBe(true)
    expect((await signIn.result).session_token).toBe("t")

    const [url, init] = authFetch.mock.calls[0]
    expect(url).toBe(`${ORIGIN}/v1/auth/app-session`)
    const { code, verifier } = JSON.parse(init.body)
    expect(code).toBe("abc")
    expect(crypto.createHash("sha256").update(verifier).digest("base64url")).toBe(challengeOf(signIn.url))
  })

  it("ignores links when no sign-in is open, and links that are not the return address", () => {
    expect(receiveDoorCallback("pixelteam://auth?code=abc")).toBe(false)
    const signIn = startDoorSignIn(ORIGIN)
    expect(receiveDoorCallback("pixelteam://authority?code=abc")).toBe(false)
    expect(receiveDoorCallback("pixelteam://room/1")).toBe(false)
    signIn.close()
    expect(receiveDoorCallback("pixelteam://auth?code=abc")).toBe(false)
  })

  it("fails when the door sent no code, and when the server refuses it", async () => {
    let signIn = startDoorSignIn(ORIGIN)
    receiveDoorCallback("pixelteam://auth?error=no_door")
    await expect(signIn.result).rejects.toThrow("SIGN_IN_EMPTY_HANDOFF")
    authFetch.mockResolvedValue(new Response(JSON.stringify({ message: "Sign-in code rejected" }), { status: 401 }))
    signIn = startDoorSignIn(ORIGIN)
    receiveDoorCallback("pixelteam://auth?code=old")
    await expect(signIn.result).rejects.toThrow("Sign-in code rejected")
  })
})
