import { useCallback, useEffect, useRef, useState } from "react";
import { hasInstallBox, type Phone } from "../install";

function ShareIcon() {
  return (
    <svg className="install-glyph" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M12 15V3.5M8 7l4-3.5L16 7" />
      <path d="M8.5 10.5H6v10h12v-10h-2.5" />
    </svg>
  );
}

// Chrome holds its install box back until someone has spent about 30 seconds on the site. After this long without it,
// it is not coming (the app may be installed already), so the card shows the menu taps.
const GIVE_UP_MS = 35_000;

/**
 * Puts the dashboard on the phone's home screen. Where the browser has an install box, the card has one Install
 * button; tapped before the box is ready, it waits for it. An iPhone and Firefox on Android have no such box, so
 * they get the taps to make instead.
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
  const [waiting, setWaiting] = useState(false);
  const [gaveUp, setGaveUp] = useState(false);
  const button = install !== null || (phone === "android" && hasInstallBox && !gaveUp);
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

  const run = useCallback(async () => {
    if (!install) return setWaiting(true);
    setWaiting(false);
    setBusy(true);
    try {
      await install();
    } finally {
      onClose();
    }
  }, [install, onClose]);

  useEffect(() => {
    if (!waiting) return;
    if (install) {
      // The browser opens its box only within a few seconds of a tap. Later than that, the button asks for another.
      if (navigator.userActivation?.isActive) void run();
      else setWaiting(false);
      return;
    }
    const timer = window.setTimeout(() => {
      setWaiting(false);
      setGaveUp(true);
    }, GIVE_UP_MS);
    return () => window.clearTimeout(timer);
  }, [waiting, install, run]);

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
              <span>Open the browser menu</span>
            </li>
            <li>
              <span>
                Tap <strong>Install app</strong> or <strong>Add to Home screen</strong>
              </span>
            </li>
          </ol>
        )}
        {button ? (
          <button className="btn btn-primary" type="button" onClick={() => void run()} disabled={busy || waiting}>
            {busy ? "Installing…" : waiting ? "Getting ready…" : "Install"}
          </button>
        ) : null}
        <button className="btn" type="button" onClick={onClose} disabled={busy}>
          Not now
        </button>
      </div>
    </div>
  );
}
