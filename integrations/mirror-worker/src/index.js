// Onyx phone mirror: read-only published objects and an append-only encrypted inbox.
// The two bearer capabilities never cross namespaces. No keys or plaintext here.
// See docs/plans/phone-mirror.md, including the Inbox v1 build cut.

import { linkResponse } from "./links.js";

const OBJECT_PATH = /^\/o\/([0-9a-f]{64})$/;

const INBOX_PATH = /^\/in\/([0-9a-f]{64})$/;
const MAX_BODY = 8 * 1024 * 1024;
const MAX_PENDING = 64;

const NO_STORE = "no-store";

function notFound() {
  return new Response(null, {
    status: 404,
    headers: { "Cache-Control": NO_STORE },
  });
}

async function sha256(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return new Uint8Array(digest);
}

// Both sides are hashed first, so the compared values always have the same
// length and the loop never exits early on a mismatch.
async function tokenMatches(presented, expected) {
  const [a, b] = await Promise.all([sha256(presented), sha256(expected)]);
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

function bearerToken(request) {
  const header = request.headers.get("Authorization") ?? "";
  return header.slice(0, 7).toLowerCase() === "bearer " ? header.slice(7) : "";
}

// Weak comparison, as RFC 9110 prescribes for If-None-Match: `W/` is ignored and
// `*` matches any stored object.
function etagMatches(ifNoneMatch, etag) {
  const bare = (tag) => tag.trim().replace(/^W\//, "");
  return ifNoneMatch
    .split(",")
    .some((tag) => tag.trim() === "*" || bare(tag) === bare(etag));
}

function empty(status, headers = {}) {
  return new Response(null, { status, headers: { "Cache-Control": NO_STORE, ...headers } });
}

// Buffer at most the admitted ciphertext; never hand an unchecked request stream
// to R2, where a rejected upload could otherwise leave a partial/new object.
async function boundedBody(body) {
  if (body === null) return new Uint8Array();
  const reader = body.getReader();
  // A fixed byte buffer also bounds bookkeeping for a stream of tiny chunks.
  const bytes = new Uint8Array(MAX_BODY);
  let length = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      if (value.byteLength > MAX_BODY - length) {
        await reader.cancel();
        return null;
      }
      bytes.set(value, length);
      length += value.byteLength;
    }
  } finally {
    reader.releaseLock();
  }
  return bytes.subarray(0, length);
}

async function compareStored(object, bytes) {
  const stored = await boundedBody(object.body);
  if (stored === null) return empty(409);
  return empty(stored.length === bytes.length && stored.every((b, i) => b === bytes[i]) ? 204 : 409);
}

async function inboxFull(bucket) {
  let count = 0;
  let cursor;
  // R2 may return short pages. Follow cursors, with a fixed request bound even
  // if storage returns empty truncated pages; uncertain admission fails closed.
  for (let page = 0; page < MAX_PENDING; page++) {
    const listed = await bucket.list({ prefix: "in/", limit: MAX_PENDING - count, ...(cursor ? { cursor } : {}) });
    count += listed.objects.length;
    if (count >= MAX_PENDING) return true;
    if (!listed.truncated) return false;
    if (!listed.cursor || listed.cursor === cursor) throw new Error("admission");
    cursor = listed.cursor;
  }
  throw new Error("admission");
}

async function upload(request, env, id) {
  const type = request.headers.get("Content-Type") ?? "";
  const encoding = request.headers.get("Content-Encoding");
  if (type.trim().toLowerCase() !== "application/octet-stream" ||
      (encoding !== null && encoding.trim().toLowerCase() !== "identity")) return empty(415);

  const length = request.headers.get("Content-Length");
  if (length !== null && (!/^[0-9]+$/.test(length) || !Number.isSafeInteger(Number(length)))) return empty(400);
  if (length !== null && Number(length) > MAX_BODY) return empty(413);
  let bytes;
  try {
    bytes = await boundedBody(request.body);
  } catch {
    return empty(400);
  }
  if (bytes === null) return empty(413);
  if (bytes.length < 28 || (length !== null && Number(length) !== bytes.length)) return empty(400);

  const key = `in/${id}`;
  try {
    const existing = await env.BUCKET.get(key);
    if (existing !== null) return await compareStored(existing, bytes);
    if (await inboxFull(env.BUCKET)) return empty(429, { "Retry-After": "60" });

    // R2 accepts HTTP conditional Headers in onlyIf: If-None-Match: * creates
    // only when absent; a failed precondition returns null, never overwrites.
    // https://developers.cloudflare.com/r2/api/workers/workers-api-reference/#conditional-operations
    // https://datatracker.ietf.org/doc/html/rfc7232#section-3.2
    const created = await env.BUCKET.put(key, bytes, {
      onlyIf: new Headers({ "If-None-Match": "*" }),
      httpMetadata: { contentType: "application/octet-stream" },
    });
    if (created !== null) return empty(201);
    const winner = await env.BUCKET.get(key);
    if (winner === null) return empty(500);
    return await compareStored(winner, bytes);
  } catch {
    // Never echo storage errors: they may contain credentials or object data.
    return empty(500);
  }
}

export async function handle(request, env) {
  const link = linkResponse(request, env);
  if (link) return link;
  // The header a client sends is trimmed by the runtime, so a secret saved with
  // a trailing newline would never match; trimming it here removes that trap.
  const expected = typeof env.READ_TOKEN === "string" ? env.READ_TOKEN.trim() : "";
  let pathname;
  try {
    pathname = new URL(request.url).pathname;
  } catch {
    return notFound();
  }
  if (request.method === "PUT") {
    const match = INBOX_PATH.exec(pathname);
    if (match === null) return notFound();
    const uploadToken = typeof env.UPLOAD_TOKEN === "string" ? env.UPLOAD_TOKEN.trim() : "";
    if (uploadToken === "" || await tokenMatches(uploadToken, expected)) return notFound();
    if (!(await tokenMatches(bearerToken(request), uploadToken))) return notFound();
    return upload(request, env, match[1]);
  }
  if (expected === "" || (request.method !== "GET" && request.method !== "HEAD")) return notFound();

  const match = OBJECT_PATH.exec(pathname);
  if (match === null) return notFound();

  if (!(await tokenMatches(bearerToken(request), expected))) return notFound();

  let object;
  try {
    object = await env.BUCKET.get(`o/${match[1]}`);
  } catch {
    // Only an authenticated caller gets here, and a storage outage must not
    // read as "object deleted", so this is the one answer that is not a 404.
    return new Response(null, {
      status: 500,
      headers: { "Cache-Control": NO_STORE },
    });
  }
  if (object === null) return notFound();

  const headers = {
    ETag: object.httpEtag,
    "Cache-Control": NO_STORE,
    "X-Content-Type-Options": "nosniff",
  };

  const ifNoneMatch = request.headers.get("If-None-Match");
  if (ifNoneMatch !== null && etagMatches(ifNoneMatch, object.httpEtag)) {
    await object.body.cancel();
    return new Response(null, { status: 304, headers });
  }

  headers["Content-Type"] = "application/octet-stream";
  if (request.method === "HEAD") {
    await object.body.cancel();
    if (typeof object.size === "number") headers["Content-Length"] = String(object.size);
    return new Response(null, { status: 200, headers });
  }
  return new Response(object.body, { status: 200, headers });
}

export default {
  fetch(request, env) {
    return handle(request, env);
  },
};
