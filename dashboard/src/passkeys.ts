import { ApiError, api } from "./api";

// WebAuthn speaks in byte buffers and the server in base64url text. Newer browsers can convert by themselves
// (parseRequestOptionsFromJSON, toJSON), but older iPhones and some password managers can't, so it is done here.

/** Errors with a sentence that is ready to show. */
export class PasskeyError extends Error {}

/** The device refused to make a second passkey for this account: it already has one that works. */
class PasskeyExistsError extends PasskeyError {}

// What this browser remembers, only to choose what the sign-in page shows. The server never relies on it.
const HERE_KEY = "hnw-passkey-here";
const QUIET_KEY = "hnw-passkey-quiet-until";
const QUIET_MS = 30 * 24 * 60 * 60 * 1000;

function remember(key: string, value: string | null) {
  try {
    if (value === null) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, value);
  } catch {
    // Private mode can refuse storage. The page then shows the offer again at the next sign-in.
  }
}

function recall(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

/** True when a passkey was made or used in this browser, so the sign-in page can put it first. */
export function hasPasskeyHere(): boolean {
  return passkeysSupported() && recall(HERE_KEY) !== null;
}

/** Forget what was remembered, so the next password sign-in offers a passkey again. */
export function forgetPasskeyHere() {
  remember(HERE_KEY, null);
  remember(QUIET_KEY, null);
}

/** Keep the offer after a password sign-in quiet for 30 days. Settings always has it. */
export function quietPasskeyOffer() {
  remember(QUIET_KEY, String(Date.now() + QUIET_MS));
}

/** Whether to offer a passkey right after a password sign-in on this device. */
export async function shouldOfferPasskey(role: string): Promise<boolean> {
  if (role !== "admin" || !passkeysSupported() || hasPasskeyHere()) return false;
  if (Number(recall(QUIET_KEY) ?? 0) > Date.now()) return false;
  try {
    // True when the device itself has a face, fingerprint or PIN unlock set up.
    return await window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable();
  } catch {
    return false;
  }
}

/** A starting name for a new passkey. */
export function deviceName(): string {
  const agent = navigator.userAgent;
  if (/iPhone/.test(agent)) return "iPhone";
  // iPadOS calls itself a Mac; the touch screen tells them apart.
  if (/iPad/.test(agent) || (/Mac/.test(agent) && navigator.maxTouchPoints > 1)) return "iPad";
  if (/Android/.test(agent)) return "Android phone";
  if (/Mac/.test(agent)) return "Mac";
  if (/Windows/.test(agent)) return "Windows PC";
  return "This device";
}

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
  if (name === "InvalidStateError") return new PasskeyExistsError("This device already has a passkey for HomeNetWatch.");
  if (name) return new PasskeyError("This browser could not use a passkey here.");
  return error;
}

export async function signInWithPasskey(): Promise<void> {
  try {
    await askForPasskey();
  } catch (error) {
    // Cancelled, no passkey here, or one the server no longer knows. Offer a new one after the password.
    if (error instanceof PasskeyError || (error instanceof ApiError && error.status === 401)) forgetPasskeyHere();
    throw error;
  }
  remember(HERE_KEY, "1");
}

async function askForPasskey(): Promise<void> {
  const { challenge, options } = await api.passkeyOptions<RequestOptions>();
  let found: PublicKeyCredential;
  try {
    found = (await navigator.credentials.get({
      publicKey: { ...options, challenge: toBytes(options.challenge), allowCredentials: [] },
    })) as PublicKeyCredential;
  } catch (error) {
    throw explain(
      error,
      "No passkey was used. If this device has none yet, sign in with your password once and you can turn it on.",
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

/** Make a passkey on this device. The password can be null in the first minutes after signing in with it. */
export async function addPasskey(name: string, password: string | null, csrf: string): Promise<void> {
  try {
    await makePasskey(name, password, csrf);
  } catch (error) {
    if (error instanceof PasskeyExistsError) remember(HERE_KEY, "1");
    throw error;
  }
  remember(HERE_KEY, "1");
}

async function makePasskey(name: string, password: string | null, csrf: string): Promise<void> {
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
