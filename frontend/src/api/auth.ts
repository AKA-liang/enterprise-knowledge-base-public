import { UserManager, WebStorageStateStore } from "oidc-client-ts";

import { installOidcCryptoFallback } from "./oidcCryptoFallback";

declare const __RAG_DEFAULT_OIDC_AUTHORITY__: string | undefined;

installOidcCryptoFallback();

const authMode = import.meta.env.VITE_AUTH_MODE ?? "oidc";
const configuredDevSubject = import.meta.env.VITE_DEV_SUBJECT ?? "local-admin";

export function isSilentRenewCallbackPath(pathname: string) {
  return pathname.endsWith("/silent-renew.html");
}

export function isLogoutCallbackPath(pathname: string) {
  return pathname.endsWith("/logout-callback.html");
}

export function shouldEnableAutomaticSilentRenew(pathname: string) {
  return !isSilentRenewCallbackPath(pathname) && !isLogoutCallbackPath(pathname);
}

const isOidcCallbackPage = !shouldEnableAutomaticSilentRenew(window.location.pathname);

export function getDevSubject() {
  return configuredDevSubject;
}

export const oidcSettings = {
  authority:
    import.meta.env.VITE_OIDC_AUTHORITY ??
    (typeof __RAG_DEFAULT_OIDC_AUTHORITY__ === "string" && __RAG_DEFAULT_OIDC_AUTHORITY__
      ? __RAG_DEFAULT_OIDC_AUTHORITY__
      : `${window.location.origin}/realms/rag`),
  client_id: import.meta.env.VITE_OIDC_CLIENT_ID ?? "rag-web",
  redirect_uri: window.location.origin,
  silent_redirect_uri: `${window.location.origin}/silent-renew.html`,
  post_logout_redirect_uri: `${window.location.origin}/logout-callback.html`,
  response_type: "code",
  scope: "openid profile email",
  // The callback iframe must never start its own renewal timer. Doing so creates
  // a second refresher that can write an old account back after an account switch.
  automaticSilentRenew: !isOidcCallbackPage,
  validateSubOnSilentRenew: true,
  accessTokenExpiringNotificationTimeInSeconds: Number(
    import.meta.env.VITE_OIDC_RENEWAL_LEAD_SECONDS ?? 60,
  ),
  userStore: new WebStorageStateStore({ store: window.sessionStorage }),
};

const userManager = new UserManager(oidcSettings);
let recoveryPromise: Promise<void> | undefined;
const RETURN_PATH_STORAGE_KEY = "rag.oidc.return-path";
const safeViewPattern = /^[a-z][a-z0-9-]{0,31}$/;

function callbackParametersPresent(url = new URL(window.location.href)) {
  return url.searchParams.has("code") && url.searchParams.has("state");
}

function cleanOidcCallbackLocation(url = new URL(window.location.href)) {
  for (const parameter of ["code", "state", "session_state", "iss"]) {
    url.searchParams.delete(parameter);
  }
  const target = `${url.pathname}${url.search}${url.hash}`;
  window.history.replaceState({}, document.title, target || "/");
}

export function safeReturnPath(input: string) {
  try {
    const url = new URL(input, window.location.origin);
    if (url.origin !== window.location.origin || url.pathname !== "/" || url.hash) return "/";
    const keys = [...url.searchParams.keys()];
    if (keys.some((key) => key !== "view")) return "/";
    const view = url.searchParams.get("view");
    return view && safeViewPattern.test(view) ? `/?view=${encodeURIComponent(view)}` : "/";
  } catch {
    return "/";
  }
}

function stashReturnPath() {
  if (callbackParametersPresent()) return;
  window.sessionStorage.setItem(RETURN_PATH_STORAGE_KEY, safeReturnPath(window.location.href));
}

function restoreReturnPath() {
  const stored = window.sessionStorage.getItem(RETURN_PATH_STORAGE_KEY);
  window.sessionStorage.removeItem(RETURN_PATH_STORAGE_KEY);
  const target = safeReturnPath(stored ?? "/");
  window.history.replaceState({}, document.title, target);
}

async function clearLocalOidcState() {
  try {
    await userManager.removeUser();
  } finally {
    await userManager.clearStaleState();
  }
}

async function redirectToSignIn(prompt?: "login"): Promise<void> {
  if (!recoveryPromise) {
    stashReturnPath();
    recoveryPromise = Promise.resolve(userManager.signinRedirect({
      ...(prompt ? { prompt } : {}),
      redirectMethod: "replace",
    })).finally(() => {
      recoveryPromise = undefined;
    });
  }
  await recoveryPromise;
}

if (!isOidcCallbackPage) {
  userManager.events.addSilentRenewError(() => {
    void redirectToSignIn().catch(() => undefined);
  });
}

export async function ensureSession(): Promise<void> {
  if (authMode === "dev") return;
  if (callbackParametersPresent()) {
    const callbackUrl = window.location.href;
    cleanOidcCallbackLocation();
    try {
      await userManager.signinRedirectCallback(callbackUrl);
      restoreReturnPath();
    } catch {
      const existingUser = await userManager.getUser().catch(() => null);
      if (existingUser && !existingUser.expired) {
        restoreReturnPath();
        return;
      }
      await clearLocalOidcState().catch(() => undefined);
      await redirectToSignIn("login");
      return;
    }
  }
  const user = await userManager.getUser();
  if (!user) {
    await redirectToSignIn();
    return;
  }
  if (user.expired) {
    try {
      const renewedUser = await userManager.signinSilent();
      if (!renewedUser || renewedUser.expired) await redirectToSignIn();
    } catch {
      await redirectToSignIn();
    }
  }
}

export async function authorizedFetch(input: RequestInfo, init: RequestInit = {}) {
  const headers = new Headers(init.headers);
  if (authMode === "dev" && import.meta.env.DEV) {
    headers.set("X-Dev-Subject", getDevSubject());
  } else {
    const user = await userManager.getUser();
    if (!user || user.expired) throw new Error("UNAUTHENTICATED");
    headers.set("Authorization", `Bearer ${user.access_token}`);
  }
  if (init.body) headers.set("Content-Type", "application/json");
  return fetch(input, { ...init, headers });
}

export async function signOut() {
  if (authMode === "dev") return;
  userManager.stopSilentRenew();
  try {
    await userManager.signoutRedirect({
      post_logout_redirect_uri: oidcSettings.post_logout_redirect_uri,
      redirectMethod: "replace",
    });
  } catch (error) {
    userManager.startSilentRenew();
    throw error;
  }
}

export async function reauthenticate() {
  if (authMode === "dev") return;
  userManager.stopSilentRenew();
  stashReturnPath();
  await clearLocalOidcState().catch(() => undefined);
  await redirectToSignIn("login");
}

export async function completeLogout() {
  if (authMode === "dev") return;
  try {
    await userManager.signoutRedirectCallback();
  } catch {
    console.warn("OIDC logout callback state was unavailable; continuing local cleanup.");
  }
  try {
    await userManager.removeUser();
  } catch {
    console.warn("OIDC local user cleanup did not complete before reauthentication.");
  }
  try {
    await userManager.clearStaleState();
  } catch {
    console.warn("OIDC stale state cleanup did not complete before reauthentication.");
  }
  await userManager.signinRedirect({ prompt: "login", redirectMethod: "replace" });
}

export async function completeSilentRenewal() {
  if (authMode === "dev") return;
  await userManager.signinSilentCallback();
}
