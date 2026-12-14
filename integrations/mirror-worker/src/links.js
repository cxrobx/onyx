// Public routing metadata only. Neither route checks page existence or touches R2.
const OPEN = /^\/open\/([a-f0-9]{64})$/;
const APP_ID = /^[A-Z0-9]{10}\.[A-Za-z0-9.-]+$/;

export function linkResponse(request, env) {
  if (!APP_ID.test(env.LINK_APP_ID ?? "") || !["GET", "HEAD"].includes(request.method)) return null;
  const url = new URL(request.url);
  if (url.search) return null;
  let body, type, policy;
  if (url.pathname === "/.well-known/apple-app-site-association") {
    body = JSON.stringify({ applinks: { details: [{ appIDs: [env.LINK_APP_ID],
      components: [{ "/": "/open/*" }] }] } });
    type = "application/json";
  } else {
    const match = OPEN.exec(url.pathname);
    if (!match) return null;
    const target = `onyx://artifact/${match[1]}`;
    body = `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer"><title>Open in Onyx</title><body><h1>Open in Onyx</h1><p>This artifact opens in Onyx: the Onyx app on your Mac, or the paired Onyx app on your iPhone.</p><p><a href="${target}">Open in Onyx</a></p><p>If nothing opens, install Onyx on this device (on iPhone, pair it with your Mac). In a browser that asks, allow it to open Onyx.</p><script>location.replace(${JSON.stringify(target)} + location.hash)</script></body></html>`;
    type = "text/html; charset=utf-8";
    policy = "default-src 'none'; script-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'";
  }
  return new Response(request.method === "HEAD" ? null : body, { headers: {
    "Content-Type": type, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex, nofollow",
    ...(policy ? { "Content-Security-Policy": policy } : {}),
  } });
}
