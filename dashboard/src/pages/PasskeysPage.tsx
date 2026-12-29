import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import type { FormEvent } from "react";
import { Navigate } from "react-router-dom";
import { api } from "../api";
import ConfirmDialog from "../components/ConfirmDialog";
import { addPasskey, passkeyMessage, passkeysSupported } from "../passkeys";
import type { Passkey, User } from "../types";
import "../telegram.css";

function when(value: string): string {
  return new Date(value).toLocaleString([], { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
}

/** A starting name for the new passkey. It can be changed before saving. */
function deviceName(): string {
  const agent = navigator.userAgent;
  if (/iPhone/.test(agent)) return "iPhone";
  if (/iPad/.test(agent)) return "iPad";
  if (/Android/.test(agent)) return "Android phone";
  if (/Mac/.test(agent)) return "Mac";
  if (/Windows/.test(agent)) return "Windows PC";
  return "This device";
}

export default function PasskeysPage() {
  const qc = useQueryClient();
  const me = useQuery({ queryKey: ["me"], queryFn: () => api.me() as Promise<User> });
  const admin = me.data?.role === "admin";
  const csrf = me.data?.csrf_token ?? "";
  const list = useQuery({ queryKey: ["passkeys"], queryFn: () => api.passkeys(), enabled: admin });
  const [name, setName] = useState(deviceName);
  const [password, setPassword] = useState("");
  const [removing, setRemoving] = useState<Passkey | null>(null);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const supported = passkeysSupported();

  const refresh = () => qc.invalidateQueries({ queryKey: ["passkeys"] });

  const add = useMutation({
    mutationFn: () => addPasskey(name, password, csrf),
    onSuccess: () => {
      setPassword("");
      setNotice({ ok: true, text: "Passkey added. Use it next time with “Sign in with a passkey”." });
      return refresh();
    },
    onError: (error) => setNotice({ ok: false, text: passkeyMessage(error) }),
  });

  const remove = useMutation({
    mutationFn: (passkey: Passkey) => api.passkeyRemove(passkey.id, csrf),
    onSuccess: () => setNotice({ ok: true, text: "Passkey removed. You can also delete it from the device’s own password settings." }),
    onError: (error) => setNotice({ ok: false, text: passkeyMessage(error) }),
    onSettled: () => {
      setRemoving(null);
      return refresh();
    },
  });

  if (me.isLoading) return <div className="state-box">Loading…</div>;
  if (!admin) return <Navigate to="/settings/onboarding" replace />;
  if (list.isLoading) return <div className="state-box">Loading…</div>;
  if (!list.data) return <div className="state-box">Could not load your passkeys.</div>;

  function submit(event: FormEvent) {
    event.preventDefault();
    setNotice(null);
    add.mutate();
  }

  return (
    <div className="tg">
      <div>
        <h2 className="page-title">Passkeys</h2>
        <p className="page-sub">
          Sign in with your face, fingerprint or device PIN, with no password and no emailed code. Your password keeps working.
        </p>
      </div>

      {notice ? (
        <div className={`tg-note ${notice.ok ? "ok" : "bad"}`} role={notice.ok ? "status" : "alert"}>
          {notice.text}
        </div>
      ) : null}

      <section className="panel tg-panel">
        <h3>Your passkeys</h3>
        {list.data.length === 0 ? <p className="muted">None yet.</p> : null}
        <ul className="passkey-list">
          {list.data.map((passkey) => (
            <li key={passkey.id}>
              <div>
                <b>{passkey.name}</b>
                <small>
                  Added {when(passkey.created_at)} · {passkey.last_used_at ? `Last used ${when(passkey.last_used_at)}` : "Not used yet"}
                </small>
              </div>
              <button className="btn" type="button" aria-label={`Remove ${passkey.name}`} onClick={() => setRemoving(passkey)}>
                Remove
              </button>
            </li>
          ))}
        </ul>
      </section>

      <section className="panel tg-panel">
        <h3>Add a passkey</h3>
        {supported ? (
          <form onSubmit={submit}>
            <div className="tg-fields">
              <label className="tg-field">
                <span>Name</span>
                <input type="text" value={name} maxLength={64} required onChange={(e) => setName(e.target.value)} />
              </label>
              <label className="tg-field">
                <span>Your current password</span>
                <input
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  maxLength={256}
                  required
                  onChange={(e) => setPassword(e.target.value)}
                />
              </label>
            </div>
            <div className="tg-actions">
              <button className="btn btn-primary" type="submit" disabled={add.isPending || !password || !name.trim()}>
                {add.isPending ? "Waiting for your device…" : "Add a passkey"}
              </button>
            </div>
          </form>
        ) : (
          <p className="muted">This browser can’t use passkeys here. Open HomeNetWatch by its HTTPS name in a current browser.</p>
        )}
      </section>

      {removing ? (
        <ConfirmDialog
          title="Remove passkey"
          confirmLabel="Remove"
          busy={remove.isPending}
          onConfirm={() => remove.mutate(removing)}
          onCancel={() => setRemoving(null)}
        >
          {`“${removing.name}” will no longer be able to sign in.`}
        </ConfirmDialog>
      ) : null}
    </div>
  );
}
