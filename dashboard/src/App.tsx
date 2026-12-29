import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Suspense, lazy, useCallback, useEffect, useRef, useState } from "react";
import type { ComponentType, FormEvent } from "react";
import { Link, Navigate, Route, Routes, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { ApiError, api } from "./api";
import { GuestGate, useGuestIdle } from "./guestGate";
import OverviewPage from "./pages/OverviewPage";
import AppFooter from "./components/AppFooter";
import InstallDialog from "./components/InstallDialog";
import { hasInstallBox, installPhone, quietInstallOffer, shouldOfferInstall, useInstallPrompt } from "./install";
import {
  addPasskey,
  deviceName,
  hasPasskeyHere,
  passkeyMessage,
  passkeysSupported,
  quietPasskeyOffer,
  shouldOfferPasskey,
  signInWithPasskey,
} from "./passkeys";
import type { User } from "./types";

// After a deploy, a tab opened on the old version asks for page files that no longer exist. Reload once to pick
// up the new version instead of showing a broken page; the flag stops a reload loop if the file is truly gone.
function lazyPage<T extends { default: ComponentType }>(load: () => Promise<T>) {
  return lazy(() =>
    load().then(
      (module) => {
        sessionStorage.removeItem("hnw-reloaded-for-update");
        return module;
      },
      (error) => {
        if (!sessionStorage.getItem("hnw-reloaded-for-update")) {
          sessionStorage.setItem("hnw-reloaded-for-update", "1");
          window.location.reload();
          return new Promise<T>(() => {});
        }
        throw error;
      },
    ),
  );
}

// Every page but Home loads when it is first opened, so the first visit downloads only what Home needs.
const IssueDetailPage = lazyPage(() => import("./pages/IssueDetailPage"));
const IssuesPage = lazyPage(() => import("./pages/IssuesPage"));
const MonitorOnboardingPage = lazyPage(() => import("./pages/MonitorOnboardingPage"));
const RemoteAgentPage = lazyPage(() => import("./pages/RemoteAgentPage"));
const AboutPage = lazyPage(() => import("./pages/AboutPage"));
const MonitorLogPage = lazyPage(() => import("./pages/MonitorLogPage"));
const MonitorPage = lazyPage(() => import("./pages/MonitorPage"));
const SettingsLayout = lazyPage(() => import("./pages/SettingsLayout"));
const PathPage = lazyPage(() => import("./pages/PathPage"));
const AirwavesLayout = lazyPage(() => import("./pages/airwaves/shared"));
const AirwavesOverview = lazyPage(() => import("./pages/airwaves/OverviewPage"));
const AirwavesNetworks = lazyPage(() => import("./pages/airwaves/NetworksPage"));
const AirwavesChannels = lazyPage(() => import("./pages/airwaves/ChannelsPage"));
const AirwavesClients = lazyPage(() => import("./pages/airwaves/ClientsPage"));
const AirwavesSecurity = lazyPage(() => import("./pages/airwaves/SecurityPage"));
const GuestVisitsPage = lazyPage(() => import("./pages/GuestVisitsPage"));
const InternetServicePage = lazyPage(() => import("./pages/InternetServicePage"));
const SyntheticPage = lazyPage(() => import("./pages/SyntheticPage"));
const TelegramPage = lazyPage(() => import("./pages/TelegramPage"));
const GeminiPage = lazyPage(() => import("./pages/GeminiPage"));
const PasskeysPage = lazyPage(() => import("./pages/PasskeysPage"));
const WebServicesPage = lazyPage(() => import("./pages/WebServicesPage"));
const ConnectionDiagramPage = lazyPage(() => import("./pages/ConnectionDiagramPage"));
const TestPage = lazyPage(() => import("./pages/TestPage"));
const KpiPage = lazyPage(() => import("./pages/KpiPage"));
const ServerHealthPage = lazyPage(() => import("./pages/ServerHealthPage"));
const NetworkTestPage = lazyPage(() => import("./pages/NetworkTestPage"));
const SpeedTestPage = lazyPage(() => import("./pages/SpeedTestPage"));
const VersionHistoryPage = lazyPage(() => import("./pages/AboutPage").then((m) => ({ default: m.VersionHistoryPage })));
const ServerHealthPackagePage = lazyPage(() =>
  import("./pages/ServerHealthPage").then((m) => ({ default: m.ServerHealthPackagePage })),
);

function useDarkTheme() {
  useEffect(() => {
    document.documentElement.setAttribute("data-theme", "dark");
    document.documentElement.style.colorScheme = "dark";
    localStorage.removeItem("hns-theme");
  }, []);
}

/** The server's `detail` sentence from an error answer, or a fallback. */
function errorText(e: unknown, fallback: string): string {
  const raw = e instanceof Error ? e.message : "";
  try {
    const detail = (JSON.parse(raw) as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail)) return fallback;
  } catch {
    // not JSON: use the text as it is
  }
  return raw || fallback;
}

/** The reset token from an emailed link (`/#reset=…`). It is in the fragment so it never reaches a server log. */
function resetTokenFromLocation(): string | null {
  const match = /^#reset=(.+)$/.exec(window.location.hash);
  return match ? decodeURIComponent(match[1]) : null;
}

const NO_SESSION = "The sign-in was accepted, but the browser did not keep the session. Refresh and try again.";

type LoginStep = "password" | "code" | "passkey-offer" | "forgot" | "forgot-sent" | "reset" | "reset-done";

// A phone often reloads the page while you switch to the mail app for the code. The pending sign-in is kept
// here so the code box is still there when you come back. The challenge is useless without the emailed code,
// and the server refuses it after 10 minutes, so it is kept no longer than that.
const PENDING_KEY = "hnw-pending-sign-in";
const PENDING_MS = 10 * 60 * 1000;
type Pending = { challenge: string; sentTo: string; expires: number };

function loadPending(): Pending | null {
  try {
    const raw = window.localStorage.getItem(PENDING_KEY);
    const pending = raw ? (JSON.parse(raw) as Pending) : null;
    if (pending && typeof pending.challenge === "string" && pending.expires > Date.now()) return pending;
  } catch {
    // Storage blocked or the value is damaged: start from the password.
  }
  clearPending();
  return null;
}

function savePending(challenge: string, sentTo: string) {
  try {
    window.localStorage.setItem(PENDING_KEY, JSON.stringify({ challenge, sentTo, expires: Date.now() + PENDING_MS }));
  } catch {
    // Private mode can refuse storage. The code step still works while the page stays open.
  }
}

function clearPending() {
  try {
    window.localStorage.removeItem(PENDING_KEY);
  } catch {
    // Nothing to clear.
  }
}

function KeyIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <circle cx="8" cy="12" r="4" />
      <path d="M12 12h9M17 12v4M21 12v3" />
    </svg>
  );
}

function Login({ onSuccess }: { onSuccess: () => void }) {
  const [resetToken] = useState(resetTokenFromLocation);
  const [pending] = useState(() => (resetToken ? null : loadPending()));
  const [step, setStep] = useState<LoginStep>(resetToken ? "reset" : pending ? "code" : "password");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [challenge, setChallenge] = useState(pending?.challenge ?? "");
  const [sentTo, setSentTo] = useState(pending?.sentTo ?? "");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [passkeyFirst] = useState(hasPasskeyHere);
  const [csrf, setCsrf] = useState("");

  /** The password (and code) were right. Offer a passkey here, before the app opens, or go straight in. */
  async function enter(user: User) {
    clearPending();
    if (!(await shouldOfferPasskey(user.role))) return onSuccess();
    setCsrf(user.csrf_token ?? "");
    go("passkey-offer");
  }

  async function sessionOrThrow(): Promise<User> {
    try {
      return (await api.me()) as User;
    } catch {
      throw new Error(NO_SESSION);
    }
  }

  function go(next: LoginStep) {
    setError(null);
    if (next !== "code") clearPending();
    setStep(next);
  }

  const signIn = useMutation({
    mutationFn: async () => {
      const answer = await api.login(username, password);
      if (answer?.verification_required && answer.challenge) {
        return { challenge: answer.challenge, sentTo: answer.sent_to ?? "your email" };
      }
      return { user: await sessionOrThrow() };
    },
    onSuccess: (pending) => {
      if ("user" in pending) return enter(pending.user);
      setChallenge(pending.challenge);
      setSentTo(pending.sentTo);
      savePending(pending.challenge, pending.sentTo);
      setCode("");
      go("code");
    },
    onError: (e: Error) => setError(errorText(e, "Sign-in failed")),
  });

  const passkey = useMutation({
    mutationFn: async () => {
      await signInWithPasskey();
      return sessionOrThrow();
    },
    onSuccess,
    onError: (e: Error) => setError(e.message === NO_SESSION ? e.message : passkeyMessage(e)),
  });

  const verify = useMutation({
    mutationFn: async () => {
      await api.loginVerify(challenge, code);
      return sessionOrThrow();
    },
    onSuccess: enter,
    onError: (e: Error) => setError(errorText(e, "That code did not work")),
  });

  const turnOn = useMutation({
    mutationFn: () => addPasskey(deviceName(), null, csrf),
    onSuccess,
    // A device that already has a passkey needs nothing more.
    onError: (e: Error) => (hasPasskeyHere() ? onSuccess() : setError(passkeyMessage(e))),
  });

  const forgot = useMutation({
    mutationFn: () => api.forgotPassword(username),
    onSuccess: () => go("forgot-sent"),
    onError: (e: Error) => setError(errorText(e, "Could not ask for a reset link")),
  });

  const reset = useMutation({
    mutationFn: () => api.resetPassword(resetToken ?? "", newPassword),
    onSuccess: () => {
      // Drop the used token from the address bar and the history entry.
      window.history.replaceState(null, "", window.location.pathname + window.location.search);
      setPassword("");
      go("reset-done");
    },
    onError: (e: Error) => setError(errorText(e, "Could not set the new password")),
  });

  function submit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    if (step === "password") signIn.mutate();
    else if (step === "code") verify.mutate();
    else if (step === "passkey-offer") turnOn.mutate();
    else if (step === "forgot") forgot.mutate();
    else if (step === "reset") {
      if (newPassword.length < 12) return setError("Use at least 12 characters.");
      if (newPassword !== confirmPassword) return setError("The two passwords do not match.");
      reset.mutate();
    } else go("password");
  }

  const passkeyButton = (
    <button
      type="button"
      className={`btn login-passkey${passkeyFirst ? " btn-primary" : ""}`}
      disabled={passkey.isPending || signIn.isPending}
      onClick={() => {
        setError(null);
        passkey.mutate();
      }}
    >
      <KeyIcon />
      {passkey.isPending ? "Waiting for your device…" : "Sign in with a passkey"}
    </button>
  );

  return (
    <div className="login-wrap ui-compact">
      <form className="login-card" onSubmit={submit}>
        <h1>HomeNetWatch</h1>
        {step === "password" && <p>Sign in to view remote agent health and staged test results.</p>}
        {step === "code" && (
          <p>
            Enter the 6-digit code sent to {sentTo}. It works for 10 minutes.
          </p>
        )}
        {step === "forgot" && <p>Enter the admin username. If it has an email address on file, a reset link is sent to it.</p>}
        {step === "forgot-sent" && (
          <p role="status">If that account has an email address on file, a reset link is on its way. It works once, for 30 minutes.</p>
        )}
        {step === "reset" && <p>Choose a new password. Every signed-in session of the account will be signed out.</p>}
        {step === "reset-done" && <p role="status">Your password has been changed. Sign in with the new one.</p>}
        {step === "passkey-offer" && (
          <>
            <h2 className="login-offer-title">Turn on passkey sign-in?</h2>
            <p>
              Next time, sign in on this device with one tap and your face, fingerprint or PIN. No password and no emailed
              code.
            </p>
          </>
        )}
        {error && <div className="error" role="alert">{error}</div>}

        {step === "password" && passkeyFirst && (
          <>
            {passkeyButton}
            <div className="login-or">or use your password</div>
          </>
        )}
        {(step === "password" || step === "forgot") && (
          <div className="field">
            <label htmlFor="username">Username</label>
            <input id="username" value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="username" />
          </div>
        )}
        {step === "password" && (
          <div className="field">
            <label htmlFor="password">Password</label>
            <input
              id="password"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="current-password"
            />
          </div>
        )}
        {step === "code" && (
          <div className="field">
            <label htmlFor="login-code">Sign-in code</label>
            <input
              id="login-code"
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, "").slice(0, 6))}
              inputMode="numeric"
              pattern="[0-9]{6}"
              autoComplete="one-time-code"
              autoFocus
            />
          </div>
        )}
        {step === "reset" && (
          <>
            <div className="field">
              <label htmlFor="new-password">New password (12 characters or more)</label>
              <input
                id="new-password"
                type="password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                autoComplete="new-password"
                minLength={12}
                maxLength={72}
                autoFocus
              />
            </div>
            <div className="field">
              <label htmlFor="confirm-password">New password again</label>
              <input
                id="confirm-password"
                type="password"
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                autoComplete="new-password"
                maxLength={72}
              />
            </div>
          </>
        )}

        {step === "password" && (
          <button className="btn btn-primary" type="submit" disabled={signIn.isPending}>
            {signIn.isPending ? "Signing in…" : "Sign in"}
          </button>
        )}
        {step === "code" && (
          <button className="btn btn-primary" type="submit" disabled={verify.isPending || code.length !== 6}>
            {verify.isPending ? "Checking…" : "Verify and sign in"}
          </button>
        )}
        {step === "forgot" && (
          <button className="btn btn-primary" type="submit" disabled={forgot.isPending || !username.trim()}>
            {forgot.isPending ? "Sending…" : "Email me a reset link"}
          </button>
        )}
        {step === "reset" && (
          <button className="btn btn-primary" type="submit" disabled={reset.isPending}>
            {reset.isPending ? "Saving…" : "Set new password"}
          </button>
        )}
        {(step === "forgot-sent" || step === "reset-done") && (
          <button className="btn btn-primary" type="submit">
            Back to sign in
          </button>
        )}

        {step === "password" && passkeysSupported() && !passkeyFirst && (
          <>
            <div className="login-or">or</div>
            {passkeyButton}
          </>
        )}
        {step === "passkey-offer" && (
          <>
            <button className="btn btn-primary login-passkey" type="submit" disabled={turnOn.isPending}>
              <KeyIcon />
              {turnOn.isPending ? "Waiting for your device…" : "Turn on"}
            </button>
            <button
              type="button"
              className="login-link"
              disabled={turnOn.isPending}
              onClick={() => {
                quietPasskeyOffer();
                onSuccess();
              }}
            >
              Not now
            </button>
          </>
        )}

        {step === "password" && (
          <button type="button" className="login-link" onClick={() => go("forgot")}>
            Forgot password?
          </button>
        )}
        {(step === "code" || step === "forgot" || step === "reset") && (
          <button type="button" className="login-link" onClick={() => go("password")}>
            {step === "code" ? "Start again" : "Back to sign in"}
          </button>
        )}
      </form>
      <AppFooter />
    </div>
  );
}

function LegacyMonitorRedirect({ log = false }: { log?: boolean }) {
  const { id = "" } = useParams();
  const [params] = useSearchParams();
  const query = params.toString();
  const path = `/monitors/${id}${log ? "/log" : ""}`;
  return <Navigate to={query ? `${path}?${query}` : path} replace />;
}

function MenuIcon({ name }: { name: "airwaves" | "issues" | "server" | "settings" | "path" | "speed" | "network" | "kpi" | "install" | "about" | "logout" }) {
  return (
    <svg className="menu-icon" viewBox="0 0 24 24" aria-hidden="true">
      {name === "airwaves" ? (
        // the waves are short and wide, so they are drawn larger to match the weight of the other icons
        <g transform="translate(12 12) scale(1.25) translate(-12 -12.75)" strokeWidth={1.4}>
          <path d="M4.5 16a7.5 7.5 0 0 1 15 0" />
          <path d="M8 16a4 4 0 0 1 8 0" />
          <circle className="menu-icon-dot" cx="12" cy="16" r="1.15" />
        </g>
      ) : null}
      {name === "issues" ? (
        <>
          <circle cx="12" cy="12" r="7.5" />
          <path d="M12 8v5" />
          <circle className="menu-icon-dot" cx="12" cy="16" r="0.9" />
        </>
      ) : null}
      {name === "server" ? (
        <>
          <rect x="4.5" y="4" width="15" height="16" rx="2" />
          <path d="M8 12h1.8l1.4-2.6 2.2 5.2 1.4-2.6H16" />
        </>
      ) : null}
      {name === "settings" ? (
        <>
          <path d="M4 7h16M4 12h16M4 17h16" />
          <circle cx="9" cy="7" r="2" />
          <circle cx="15" cy="12" r="2" />
          <circle cx="8" cy="17" r="2" />
        </>
      ) : null}
      {name === "kpi" ? (
        <>
          <rect x="3.5" y="13" width="4.5" height="7.5" rx="1.2" fill="currentColor" stroke="none" />
          <rect x="9.75" y="4" width="4.5" height="16.5" rx="1.2" fill="currentColor" stroke="none" />
          <rect x="16" y="9" width="4.5" height="11.5" rx="1.2" fill="currentColor" stroke="none" />
        </>
      ) : null}
      {name === "path" ? (
        <>
          <circle cx="6" cy="16.5" r="2" />
          <circle cx="12" cy="7.5" r="2" />
          <circle cx="18" cy="14.5" r="2" />
          <path d="M7.6 15.2 10.4 9M13.6 8.6 16.5 13.2" />
        </>
      ) : null}
      {name === "speed" ? (
        <g transform="translate(12 12) scale(1.15) translate(-12 -11.5)" strokeWidth={1.5}>
          <path d="M6 16.5a6 6 0 1 1 12 0" />
          <path d="M12 16.5 16.2 11" />
          <circle className="menu-icon-dot" cx="12" cy="16.5" r="1" />
        </g>
      ) : null}
      {name === "network" ? (
        <>
          <circle cx="12" cy="12" r="7.5" />
          <path d="M4.5 12h15" />
          <path d="M12 4.5c2.4 2 3.6 4.6 3.6 7.5s-1.2 5.5-3.6 7.5c-2.4-2-3.6-4.6-3.6-7.5s1.2-5.5 3.6-7.5" />
        </>
      ) : null}
      {name === "install" ? (
        <>
          <rect x="6.5" y="3.5" width="11" height="17" rx="2.2" />
          <path d="M12 7.5v6.5M9.3 11.4 12 14l2.7-2.6" />
        </>
      ) : null}
      {name === "about" ? (
        <>
          <circle cx="12" cy="12" r="7.5" />
          <path d="M12 11v5" />
          <circle className="menu-icon-dot" cx="12" cy="8" r="0.9" />
        </>
      ) : null}
      {name === "logout" ? (
        <>
          <path d="M9 7V6a2 2 0 0 1 2-2h7a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-7a2 2 0 0 1-2-2v-1" />
          <path d="M4 12h10" />
          <path d="m11 8 4 4-4 4" />
        </>
      ) : null}
    </svg>
  );
}

function Shell({
  role,
  justSignedIn,
  onLogout,
}: {
  role: User["role"];
  justSignedIn: boolean;
  onLogout: () => void;
}) {
  const loc = useLocation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  useDarkTheme();
  useGuestIdle(role, onLogout);
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);
  // A guest is a passing visitor with a 3-minute session, so only the household is offered the app.
  const phone = role === "guest" ? null : installPhone();
  const install = useInstallPrompt();
  const [installAsk, setInstallAsk] = useState<"sign-in" | "menu" | null>(() =>
    justSignedIn && phone !== null && shouldOfferInstall() ? "sign-in" : null,
  );
  // Where the browser has its own install box, the offer after sign-in waits until that is ready, so it is always
  // one tap. It never becomes ready once the app is installed, and then nothing is offered.
  const showInstall = installAsk === "menu" || (installAsk === "sign-in" && (install !== null || phone === "ios" || !hasInstallBox));
  const closeInstall = useCallback(() => {
    quietInstallOffer();
    setInstallAsk(null);
  }, []);
  const links = [
    { to: "/airwaves", label: "Airwaves", icon: "airwaves" as const },
    { to: "/issues", label: "Issues", icon: "issues" as const },
    ...(role === "admin" || role === "guest" ? [{ to: "/server-health", label: "Server Health", icon: "server" as const }] : []),
    ...(role === "admin" || role === "guest"
      ? [{ to: "/settings/onboarding", label: "Settings", icon: "settings" as const }]
      : []),
  ];

  useEffect(() => {
    setMenuOpen(false);
  }, [loc.pathname]);

  useEffect(() => {
    if (!menuOpen) return;
    function onPointer(event: MouseEvent) {
      if (!menuRef.current?.contains(event.target as Node)) setMenuOpen(false);
    }
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") setMenuOpen(false);
    }
    document.addEventListener("mousedown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [menuOpen]);

  const showBack = loc.pathname !== "/";
  const monitorId = loc.pathname.match(/^\/monitors\/([^/]+)$/)?.[1] ?? null;
  const pathLink = params.get("link") === "wireless" ? "wireless" : params.get("link") === "wired" ? "wired" : null;
  const pathQuery = new URLSearchParams();
  if (monitorId) pathQuery.set("agent", monitorId);
  if (pathLink) pathQuery.set("link", pathLink);
  else if (monitorId) pathQuery.set("link", "wired");
  const pathTo = pathQuery.toString() ? `/path?${pathQuery.toString()}` : "/path";

  function goBack() {
    const idx = (window.history.state as { idx?: number } | null)?.idx ?? 0;
    if (idx > 0) navigate(-1);
    else navigate("/");
  }

  const seeSettings = role === "admin" || role === "guest";

  return (
    <GuestGate role={role}>
      <div className={loc.pathname === "/" ? "app-shell dash-shell" : "app-shell ui-compact"}>
      <header className="topbar">
        <div className="brand">
          <img src="/homenetwatch.png?v=2" alt="HomeNetWatch" />
        </div>
        <div className="topbar-actions">
          {showBack ? (
            <button className="btn icon-button" type="button" aria-label="Go back" onClick={goBack}>
              <svg className="topbar-glyph" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M15.75 4.5 8.25 12l7.5 7.5" />
              </svg>
              <span className="icon-tip">Go back</span>
            </button>
          ) : null}
          {showBack ? (
            <Link className="btn icon-button" to="/" aria-label="Home">
              <svg className="topbar-glyph" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M4.5 11.25 12 4.5l7.5 6.75" />
                <path d="M7 10.25V19.5h10v-9.25" />
              </svg>
              <span className="icon-tip">Home</span>
            </Link>
          ) : null}
          <div className="menu" ref={menuRef}>
          <button
            className="btn icon-button menu-button"
            type="button"
            aria-label="Show more"
            aria-expanded={menuOpen}
            aria-haspopup="menu"
            onClick={() => setMenuOpen((open) => !open)}
          >
            <svg className="topbar-glyph" viewBox="0 0 24 24" aria-hidden="true">
              <circle className="topbar-glyph-dot" cx="12" cy="6.25" r="1.75" />
              <circle className="topbar-glyph-dot" cx="12" cy="12" r="1.75" />
              <circle className="topbar-glyph-dot" cx="12" cy="17.75" r="1.75" />
            </svg>
          </button>
          {menuOpen ? (
            <div className="menu-panel" role="menu">
              {links
                .filter((l) => l.to === "/airwaves")
                .map((l) => {
                  const active = loc.pathname.startsWith(l.to);
                  return (
                    <Link key={l.to} to={l.to} role="menuitem" className={active ? "active" : ""}>
                      <MenuIcon name={l.icon} />
                      {l.label}
                    </Link>
                  );
                })}
              <Link to={pathTo} role="menuitem" className={loc.pathname === "/path" ? "active" : ""}>
                <MenuIcon name="path" />
                Path View
              </Link>
              <Link to="/speed-test" role="menuitem" className={loc.pathname === "/speed-test" ? "active" : ""}>
                <MenuIcon name="speed" />
                Speed Test
              </Link>
              <Link to="/network-test" role="menuitem" className={loc.pathname === "/network-test" ? "active" : ""}>
                <MenuIcon name="network" />
                Network Test
              </Link>
              <Link to="/kpi" role="menuitem" className={loc.pathname === "/kpi" ? "active" : ""}>
                <MenuIcon name="kpi" />
                KPI Dashboard
              </Link>
              <div className="menu-rule" role="separator" />
              {links
                .filter((l) => l.to !== "/airwaves")
                .map((l) => {
                  const active = l.to.startsWith("/settings")
                    ? loc.pathname.startsWith("/settings")
                    : loc.pathname.startsWith(l.to);
                  return (
                    <Link key={l.to} to={l.to} role="menuitem" className={active ? "active" : ""}>
                      <MenuIcon name={l.icon} />
                      {l.label}
                    </Link>
                  );
                })}
              <div className="menu-rule" role="separator" />
              {phone ? (
                <button
                  className="menu-item"
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setMenuOpen(false);
                    if (install) void install();
                    else setInstallAsk("menu");
                  }}
                >
                  <MenuIcon name="install" />
                  Install app
                </button>
              ) : null}
              <Link to="/about" role="menuitem" className={loc.pathname.startsWith("/about") ? "active" : ""}>
                <MenuIcon name="about" />
                About
              </Link>
              <button className="menu-item" type="button" role="menuitem" onClick={onLogout}>
                <MenuIcon name="logout" />
                Log out
              </button>
            </div>
          ) : null}
          </div>
        </div>
      </header>
      <main className="main">
        <Suspense fallback={<div className="state-box">Loading…</div>}>
        <Routes>
          <Route path="/" element={<OverviewPage />} />
          <Route path="/path" element={<PathPage />} />
          <Route path="/speed-test" element={<SpeedTestPage />} />
          <Route path="/network-test" element={<NetworkTestPage />} />
          <Route path="/kpi" element={<KpiPage />} />
          <Route path="/airwaves" element={<AirwavesLayout />}>
            <Route index element={<AirwavesOverview />} />
            <Route path="networks" element={<AirwavesNetworks />} />
            <Route path="clients" element={<AirwavesClients />} />
            <Route path="channels" element={<AirwavesChannels />} />
            <Route path="security" element={<AirwavesSecurity />} />
          </Route>
          <Route path="/monitors/:id/connection" element={<ConnectionDiagramPage />} />
          <Route path="/monitors/:id" element={<MonitorPage />} />
          <Route path="/monitors/:id/log" element={<MonitorLogPage />} />
          <Route path="/sensors/:id/log" element={<LegacyMonitorRedirect log />} />
          <Route path="/sensors/:id" element={<LegacyMonitorRedirect />} />
          <Route path="/tests/:id" element={<TestPage />} />
          <Route path="/about" element={<AboutPage />} />
          <Route path="/about/history" element={<VersionHistoryPage />} />
          <Route
            path="/server-health"
            element={role === "admin" || role === "guest" ? <ServerHealthPage /> : <Navigate to="/" replace />}
          />
          <Route
            path="/server-health/software"
            element={role === "admin" || role === "guest" ? <ServerHealthPackagePage /> : <Navigate to="/" replace />}
          />
          <Route path="/issues" element={<IssuesPage />} />
          <Route path="/issues/:id" element={<IssueDetailPage />} />
          <Route path="/settings" element={seeSettings ? <SettingsLayout /> : <Navigate to="/" replace />}>
            <Route index element={<Navigate to="onboarding" replace />} />
            <Route path="onboarding" element={<MonitorOnboardingPage />} />
            <Route path="internet-service" element={<InternetServicePage />} />
            <Route path="synthetic" element={<SyntheticPage />} />
            <Route path="web-services" element={<WebServicesPage />} />
            <Route path="telegram" element={<TelegramPage />} />
            <Route path="gemini" element={<GeminiPage />} />
            <Route path="passkeys" element={<PasskeysPage />} />
            <Route path="guest-visits" element={<GuestVisitsPage />} />
            <Route path="agents/:id" element={<RemoteAgentPage />} />
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
        </Suspense>
      </main>
      <AppFooter />
      {phone && showInstall ? <InstallDialog phone={phone} install={install} onClose={closeInstall} /> : null}
      </div>
    </GuestGate>
  );
}

export default function App() {
  const qc = useQueryClient();
  const [justSignedIn, setJustSignedIn] = useState(false);
  const me = useQuery({
    queryKey: ["me"],
    queryFn: () => api.me() as Promise<User>,
    // Signed out (an answer from the server) shows the login at once. A timeout or a
    // dropped connection gets one more try before the page says it cannot reach the server.
    retry: (failures, error) => !(error instanceof ApiError) && failures < 1,
    refetchInterval: false,
    // While signed out, coming back to the tab or the network must not re-ask: a phone that is still
    // reconnecting fails that request, and the sign-in form is swapped out and loses what was typed.
    // "Couldn't reach" (not an answer from the server) still retries on both.
    refetchOnWindowFocus: (query) => !(query.state.error instanceof ApiError),
    refetchOnReconnect: (query) => !(query.state.error instanceof ApiError),
  });

  if (me.isLoading) {
    return <div className="state-box">Loading session…</div>;
  }

  if (me.isError && !(me.error instanceof ApiError)) {
    return (
      <div className="state-box" role="alert">
        <p>Couldn’t reach HomeNetWatch. Check your connection and try again.</p>
        <button type="button" className="btn btn-primary" onClick={() => void me.refetch()} disabled={me.isFetching}>
          {me.isFetching ? "Trying…" : "Try again"}
        </button>
      </div>
    );
  }

  if (me.isError || !me.data) {
    return (
      <Login
        onSuccess={() => {
          setJustSignedIn(true);
          void qc.invalidateQueries({ queryKey: ["me"] });
        }}
      />
    );
  }

  return (
    <Shell
      role={me.data.role}
      justSignedIn={justSignedIn}
      onLogout={() => {
        void api.logout().finally(() => {
          qc.setQueryData(["me"], null);
          void qc.invalidateQueries();
        });
      }}
    />
  );
}
