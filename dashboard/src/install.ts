import { useEffect, useState } from "react";

/** Chrome's install event. It is not in TypeScript's DOM types because only Chromium browsers fire it. */
interface InstallPromptEvent extends Event {
  prompt: () => Promise<void>;
  userChoice: Promise<{ outcome: "accepted" | "dismissed" }>;
}

export type Phone = "android" | "ios";

const QUIET_KEY = "hnw-install-later-until";
const QUIET_MS = 30 * 24 * 60 * 60 * 1000;

/** The phone or tablet this browser runs on, or null where the app cannot be added to a home screen. */
function phoneBrowser(): Phone | null {
  const ua = navigator.userAgent;
  // iPadOS calls itself a Mac; the touch screen tells them apart.
  if (/iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) {
    // A page opened inside another app (mail, chat) has no Add to Home Screen, and no "Safari/" in its name.
    return /Safari\//.test(ua) ? "ios" : null;
  }
  if (/Android/.test(ua)) return /; wv\)/.test(ua) ? null : "android";
  return null;
}

function runsAsApp(): boolean {
  return (
    window.matchMedia("(display-mode: standalone)").matches ||
    (navigator as Navigator & { standalone?: boolean }).standalone === true
  );
}

/** The phone to show install help for: null on a computer and inside the installed app. */
export function installPhone(): Phone | null {
  return runsAsApp() ? null : phoneBrowser();
}

/** Keep the offer quiet for 30 days. The menu entry stays. */
export function quietInstallOffer() {
  try {
    window.localStorage.setItem(QUIET_KEY, String(Date.now() + QUIET_MS));
  } catch {
    // Private mode can refuse storage: the offer comes back at the next visit.
  }
}

/** Whether to offer the install when a signed-in phone opens the dashboard. */
export function shouldOfferInstall(): boolean {
  if (!installPhone()) return false;
  try {
    return Number(window.localStorage.getItem(QUIET_KEY) ?? 0) < Date.now();
  } catch {
    return true;
  }
}

/** Chrome, Edge, Samsung Internet and the like can open an install box from a button. Firefox and iOS cannot. */
export const hasInstallBox = "onbeforeinstallprompt" in window;

// Chrome fires its event once per page load, so it is caught here and kept. On a first visit it comes only after a tap
// and about 30 seconds on the site; from then on it comes as the page opens, before anyone has signed in.
let kept: InstallPromptEvent | null = null;
const listeners = new Set<() => void>();

function keep(event: InstallPromptEvent | null) {
  kept = event;
  listeners.forEach((listener) => listener());
}

/** Start listening. Called once, before the first render. */
export function watchInstallPrompt() {
  const phone = installPhone();
  if (!phone) return;
  // Without a service worker Chrome on Android still installs from its own menu, but never sends the event below.
  // public/sw.js passes every request straight through.
  if (phone === "android" && "serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {
      // Refused (private mode, a blocked script): the card falls back to the browser-menu taps.
    });
  }
  window.addEventListener("beforeinstallprompt", (event) => {
    event.preventDefault();
    keep(event as InstallPromptEvent);
  });
  window.addEventListener("appinstalled", () => {
    keep(null);
    quietInstallOffer();
  });
}

/** Opens the browser's own install box, or null while the browser has not offered one. */
export function useInstallPrompt(): (() => Promise<void>) | null {
  const [event, setEvent] = useState(kept);
  useEffect(() => {
    const apply = () => setEvent(kept);
    apply();
    listeners.add(apply);
    return () => {
      listeners.delete(apply);
    };
  }, []);
  if (!event) return null;
  return async () => {
    await event.prompt();
    await event.userChoice;
    // An event can be used only once. Chrome sends a new one if the install was turned down.
    if (kept === event) keep(null);
  };
}
