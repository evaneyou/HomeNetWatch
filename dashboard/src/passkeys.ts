import { ApiError, api } from "./api";

// WebAuthn speaks in byte buffers and the server in base64url text. Newer browsers can convert by themselves
// (parseRequestOptionsFromJSON, toJSON), but older iPhones and some password managers can't, so it is done here.

/** Errors with a sentence that is ready to show. */
export class PasskeyError extends Error {}

/** False on an old browser, on plain HTTP, and when the page was opened by IP address: browsers refuse all three. */
export function passkeysSupported(): boolean {
  const host = window.location.hostname;
  const isAddress = host.startsWith("[") || /^[\d.]+$/.test(host);
  return window.isSecureContext && !isAddress && typeof window.PublicKeyCredential === "function";
}

function toBytes(text: string): Uint8Array<ArrayBuffer> {
  const raw = atob(text.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (ch) => ch.charCodeAt(0));
}

function toText(buffer: ArrayBuffer): string {
  const raw = Array.from(new Uint8Array(buffer), (byte) => String.fromCharCode(byte)).join("");
  return btoa(raw).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

type Descriptor = { id: string; type: "public-key" };

type RequestOptions = Omit<PublicKeyCredentialRequestOptions, "challenge" | "allowCredentials"> & { challenge: string };

type CreationOptions = Omit<PublicKeyCredentialCreationOptions, "challenge" | "user" | "excludeCredentials"> & {
  challenge: string;
  user: { id: string; name: string; displayName: string };
  excludeCredentials?: Descriptor[];
};

/** Browsers give one vague error for "cancelled", "timed out" and "no passkey here", so the text covers all three. */
function explain(error: unknown, whenRefused: string): unknown {
  const name = error instanceof DOMException ? error.name : "";
  if (name === "NotAllowedError" || name === "AbortError") return new PasskeyError(whenRefused);
  if (name === "InvalidStateError") return new PasskeyError("This device already has a passkey for HomeNetWatch.");
  if (name) return new PasskeyError("This browser could not use a passkey here.");
  return error;
}

export async function signInWithPasskey(): Promise<void> {
  const { challenge, options } = await api.passkeyOptions<RequestOptions>();
  let found: PublicKeyCredential;
  try {
    found = (await navigator.credentials.get({
      publicKey: { ...options, challenge: toBytes(options.challenge), allowCredentials: [] },
    })) as PublicKeyCredential;
  } catch (error) {
    throw explain(
      error,
      "No passkey was used. If you have not added one yet, sign in with your password and open Settings, Passkeys.",
    );
  }
  const response = found.response as AuthenticatorAssertionResponse;
  await api.passkeyLogin(challenge, {
    id: found.id,
    rawId: toText(found.rawId),
    type: found.type,
    response: {
      clientDataJSON: toText(response.clientDataJSON),
      authenticatorData: toText(response.authenticatorData),
      signature: toText(response.signature),
      userHandle: response.userHandle ? toText(response.userHandle) : null,
    },
  });
}

export async function addPasskey(name: string, password: string, csrf: string): Promise<void> {
  const { challenge, options } = await api.passkeyCreateOptions<CreationOptions>(password, csrf);
  let made: PublicKeyCredential;
  try {
    made = (await navigator.credentials.create({
      publicKey: {
        ...options,
        challenge: toBytes(options.challenge),
        user: { ...options.user, id: toBytes(options.user.id) },
        excludeCredentials: (options.excludeCredentials ?? []).map((item) => ({ type: item.type, id: toBytes(item.id) })),
      },
    })) as PublicKeyCredential;
  } catch (error) {
    throw explain(error, "No passkey was added. Try again when you are ready.");
  }
  const response = made.response as AuthenticatorAttestationResponse;
  await api.passkeyAdd(
    challenge,
    {
      id: made.id,
      rawId: toText(made.rawId),
      type: made.type,
      response: {
        clientDataJSON: toText(response.clientDataJSON),
        attestationObject: toText(response.attestationObject),
      },
    },
    name,
    csrf,
  );
}

/** What went wrong, in one sentence. */
export function passkeyMessage(error: unknown): string {
  if (error instanceof PasskeyError) return error.message;
  if (error instanceof ApiError) {
    try {
      const { detail } = JSON.parse(error.message) as { detail?: unknown };
      if (typeof detail === "string") return detail;
    } catch {
      // Not the server's own error format: fall through.
    }
    return "The server could not do that. Try again.";
  }
  return "Couldn’t reach HomeNetWatch. Check your connection and try again.";
}
