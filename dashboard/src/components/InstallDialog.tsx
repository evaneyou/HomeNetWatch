import { useEffect, useRef, useState } from "react";
import { hasInstallBox, type Phone } from "../install";

function MenuIcon() {
  return (
    <svg className="install-glyph install-glyph-dots" viewBox="0 0 24 24" role="img" aria-label="the three dots">
      <circle cx="12" cy="5" r="1.6" />
      <circle cx="12" cy="12" r="1.6" />
      <circle cx="12" cy="19" r="1.6" />
    </svg>
  );
}

function ShareIcon() {
  return (
    <svg className="install-glyph" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M12 15V3.5M8 7l4-3.5L16 7" />
      <path d="M8.5 10.5H6v10h12v-10h-2.5" />
    </svg>
  );
}

/**
 * Puts the dashboard on the phone's home screen. Where the browser has an install box, the card has one Install
 * button. Chrome decides when that box is ready (after about 30 seconds on the site, and never once the app is
 * installed), so a tap before then shows the browser-menu taps at once: those work at any time. An iPhone and
 * Firefox on Android have no such box and get the taps from the start.
 */
export default function InstallDialog({
  phone,
  install,
  onClose,
}: {
  phone: Phone;
  install: (() => Promise<void>) | null;
  onClose: () => void;
}) {
  const [busy, setBusy] = useState(false);
  // Install was tapped while the browser had no box to open.
  const [asked, setAsked] = useState(false);
  const button = install !== null || (phone === "android" && hasInstallBox && !asked);
  const cardRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    cardRef.current?.focus();
  }, []);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  async function run() {
    if (!install) return setAsked(true);
    setBusy(true);
    try {
      await install();
    } finally {
      onClose();
    }
  }

  return (
    <div className="monitor-dialog-backdrop confirm-backdrop install-backdrop" onClick={onClose}>
      <div
        className="monitor-dialog install-dialog"
        role="dialog"
        aria-modal="true"
        ref={cardRef}
        tabIndex={-1}
        aria-labelledby="install-title"
        onClick={(event) => event.stopPropagation()}
      >
        <img src="/app-icon-192.png?v=1" alt="" width={64} height={64} />
        <h2 id="install-title">Install HomeNetWatch</h2>
        {button ? null : phone === "ios" ? (
          <ol className="install-steps">
            <li>
              <span>
                Tap <ShareIcon /> <strong>Share</strong>, or <strong>•••</strong> then <strong>Share</strong>
              </span>
            </li>
            <li>
              <span>
                Tap <strong>Add to Home Screen</strong>
              </span>
            </li>
            <li>
              <span>
                Tap <strong>Add</strong>
              </span>
            </li>
          </ol>
        ) : (
          <ol className="install-steps">
            <li>
              <span>
                In Chrome, tap <MenuIcon /> beside the address bar
              </span>
            </li>
            <li>
              <span>
                Tap <strong>Add to Home screen</strong> or <strong>Install app</strong>
              </span>
            </li>
            <li>
              <span>
                Tap <strong>Install</strong>
              </span>
            </li>
          </ol>
        )}
        {asked && !install ? (
          <p className="install-note">
            Chrome&apos;s menu, not the one on this page. If it says <strong>Open HomeNetWatch</strong>, the app is
            already on this phone.
          </p>
        ) : null}
        {button ? (
          <button className="btn btn-primary" type="button" onClick={() => void run()} disabled={busy}>
            {busy ? "Installing…" : "Install"}
          </button>
        ) : null}
        <button className="btn" type="button" onClick={onClose} disabled={busy}>
          Not now
        </button>
      </div>
    </div>
  );
}
