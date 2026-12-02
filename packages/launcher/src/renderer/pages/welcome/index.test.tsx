import { beforeEach, expect, it, vi } from "vitest"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import WelcomePage from "./index"
import { useAccountStore } from "../../store/account"
import { useUiStore } from "../../store/ui"
import i18n from "../../i18n"

vi.mock("../../lib/analytics", () => ({ capture: vi.fn() }))

beforeEach(async () => {
  await i18n.changeLanguage("en")
  useAccountStore.setState({ account: null, mode: "workspace", authMode: "welcome", error: null, signingIn: false })
  window.api = { signIn: vi.fn(), cancelSignIn: vi.fn() } as unknown as typeof window.api
})

it("offers the company sign-in and the pairing code, and no email account", () => {
  render(<WelcomePage />)
  const buttons = screen.getAllByRole("button").map((b) => b.textContent)
  expect(buttons).toEqual(["Sign in with Google", "Join a workspace directly"])
})

it("signs in through the browser and shows why it failed", async () => {
  vi.mocked(window.api.signIn).mockRejectedValueOnce(new Error("SIGN_IN_TIMEOUT"))
  render(<WelcomePage />)
  fireEvent.click(screen.getByRole("button", { name: "Sign in with Google" }))
  await waitFor(() => expect(window.api.signIn).toHaveBeenCalledOnce())
  expect(await screen.findByRole("alert")).toBeVisible()
  expect(useAccountStore.getState().error).toBeNull()
})

it("lets a browser sign-in that was left in the browser be cancelled", async () => {
  // The browser tab was closed: the sign-in never comes back on its own.
  vi.mocked(window.api.signIn).mockReturnValueOnce(new Promise(() => {}))
  render(<WelcomePage />)
  fireEvent.click(screen.getByRole("button", { name: "Sign in with Google" }))
  fireEvent.click(await screen.findByRole("button", { name: "Cancel sign-in" }))
  expect(window.api.cancelSignIn).toHaveBeenCalledOnce()
  expect(screen.getByRole("button", { name: "Sign in with Google" })).toBeEnabled()
})

it("keeps joining with a pairing code available", () => {
  const requestCreate = vi.spyOn(useUiStore.getState(), "requestCreate")
  render(<WelcomePage />)
  fireEvent.click(screen.getByRole("button", { name: "Join a workspace directly" }))
  expect(useAccountStore.getState().mode).toBe("launcher")
  expect(requestCreate).toHaveBeenCalledWith("workspace")
})
