import React from "react"
import { Globe } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Button } from "@renderer/components/ui/button"
import { FieldError } from "@renderer/components/ui/field"
import { Spinner } from "@renderer/components/ui/spinner"
import { useAccountStore } from "@renderer/store/account"
import { useUiStore } from "@renderer/store/ui"
import { BrandMark } from "@renderer/components/ui-kit"
import { useBrowserSignIn } from "../workspace/use-browser-sign-in"

/**
 * The signed-out Workspace (Pixel Team). One way in: the company's Google at
 * the Workspace's door, in the system browser (main/auth/door-sign-in). This
 * server has no email accounts, so upstream's email sign-in and sign-up have
 * no button here. Joining with a pairing code needs no account.
 */
export default function WelcomePage(): React.JSX.Element {
  const { t } = useTranslation()
  const signingIn = useAccountStore((s) => s.signingIn)
  const signInError = useAccountStore((s) => s.error)
  const startBrowserSignIn = useBrowserSignIn()
  const [error, setError] = React.useState<string | null>(null)
  // Connected Workspaces, with its pairing-code dialog open.
  const joinWithCode = (): void => {
    useAccountStore.getState().exitWorkspace()
    useUiStore.getState().requestCreate("workspace")
  }
  const browserSignIn = async (): Promise<void> => {
    setError(null)
    setError(await startBrowserSignIn())
  }

  return (
    <main className="h-full overflow-y-auto bg-background" data-testid="app-welcome">
      <section className="mx-auto flex min-h-full w-full max-w-sm flex-col justify-center px-6 py-12 text-center">
        <BrandMark className="mx-auto size-20" />
        <h1 className="m-0 mt-6 text-2xl font-semibold tracking-tight text-foreground">Pixel Team</h1>
        <p className="mt-2 text-sm leading-6 text-muted-foreground">{t("account.welcome.companyAccount")}</p>
        <Button className="mt-8 h-11 w-full" onClick={() => void browserSignIn()} disabled={signingIn} data-testid="welcome-browser-sign-in">
          {signingIn ? <Spinner className="size-3.5" /> : <Globe className="size-4" />}
          {t(signingIn ? "account.signingIn" : "account.welcome.continueWithCompany")}
        </Button>
        <p className="mt-2 text-xs text-muted-foreground">
          {t(signingIn ? "account.signingInHint" : "account.welcome.companyHint")}
          {/* A closed browser tab never calls back, so the wait can be ended here. */}
          {signingIn && (
            <Button variant="link" className="ml-1 h-auto p-0 text-xs" onClick={() => useAccountStore.getState().cancelSignIn()}>
              {t("account.cancel")}
            </Button>
          )}
        </p>
        {(error || signInError) && <FieldError className="mt-2">{error || signInError}</FieldError>}
        <p className="mt-10 text-sm text-muted-foreground">
          {t("account.welcome.hasCode")}
          <Button variant="link" className="ml-1 h-auto p-0" onClick={joinWithCode} data-testid="welcome-join-code">
            {t("account.welcome.joinWithCode")}
          </Button>
        </p>
      </section>
    </main>
  )
}
