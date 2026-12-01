// Sign in as the guest from this site, then open the dashboard.
// The session has to be created here. A cookie set while arriving from another
// site is not the one the dashboard sends on its own requests.
(function () {
  var opened = false;
  function open() {
    if (opened) return;
    opened = true;
    window.location.replace("/");
  }

  // Never leave the visitor on this page: if the request stalls, go on after a few
  // seconds anyway. The dashboard shows the login, or a "Try again" message, from there.
  var fallback = window.setTimeout(open, 6000);
  var controller = typeof AbortController === "function" ? new AbortController() : null;
  if (controller) window.setTimeout(function () { controller.abort(); }, 5000);

  fetch("/api/v1/auth/guest/session", {
    method: "POST",
    credentials: "include",
    signal: controller ? controller.signal : undefined,
  })
    .then(function (response) {
      if (!response.ok) throw new Error(String(response.status));
    })
    .catch(function () {})
    .then(function () {
      window.clearTimeout(fallback);
      open();
    });
})();
