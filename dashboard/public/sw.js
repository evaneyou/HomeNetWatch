// Chrome on Android offers its install box (the one-tap Install) only to a site whose service worker handles
// "fetch". This one changes nothing: every request goes to the network as before, and nothing is cached, so the
// dashboard still needs a connection and a new release shows up as it always did.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
