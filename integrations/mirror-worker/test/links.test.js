import assert from "node:assert/strict";
import test from "node:test";
import { handle } from "../src/index.js";
const id = "a".repeat(64);
const env = { LINK_APP_ID: "ABCDEFGHIJ.com.example.onyx", BUCKET: new Proxy({}, { get() { throw Error("link touched storage"); } }) };
const request = (path, method = "GET") => new Request("https://mirror.test" + path, { method });

test("association is public and names only the app and link route", async () => {
  const response = await handle(request("/.well-known/apple-app-site-association"), env);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { applinks: { details: [{ appIDs: [env.LINK_APP_ID], components: [{ "/": "/open/*" }] }] } });
});
test("fallback has no content, credentials, or existence oracle", async () => {
  const response = await handle(request("/open/" + id), env);
  assert.equal(response.status, 200);
  const html = await response.text();
  assert.ok(html.includes("onyx://artifact/" + id));
  assert.ok(!html.includes("token"));
  assert.equal(response.headers.get("Referrer-Policy"), "no-referrer");
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.ok(response.headers.get("Content-Security-Policy").includes("frame-ancestors 'none'"));
  assert.equal((await handle(request("/open/" + id, "HEAD"), env)).status, 200);
});
test("links are opt-in; invalid routes and methods stay refused", async () => {
  for (const path of ["/open/" + id + "/", "/open/" + id.toUpperCase(), "/open/" + id + "?x=y", "/open/%61" + id.slice(1), "/open/../secret"]) {
    assert.equal((await handle(request(path), env)).status, 404, path);
  }
  for (const method of ["PUT", "POST", "DELETE"]) assert.equal((await handle(request("/open/" + id, method), env)).status, 404);
  assert.equal((await handle(request("/open/" + id), {})).status, 404);
  assert.equal((await handle(request("/.well-known/apple-app-site-association"), {})).status, 404);
});
