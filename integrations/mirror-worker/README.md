# Onyx mirror Worker

A Cloudflare Worker serving read-only published objects and a separate append-only
encrypted inbox in one private R2 bucket. The Mac publishes
encrypted blobs into the bucket; the phone fetches them through this Worker with
a bearer token. The Worker never sees a key or a plaintext, only opaque bytes.
The design is in [`docs/plans/phone-mirror.md`](../../docs/plans/phone-mirror.md)
(gate 7 and "Wire format v1").

## What it serves

`GET` or `HEAD` on `/o/<64 lowercase hex>` with `Authorization: Bearer <read token>`:

- `200` with the object, `Content-Type: application/octet-stream`, the R2
  `ETag`, `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`
  (`HEAD` gets the headers and no body);
- `304` with no body when `If-None-Match` matches the `ETag`.

## What it refuses

Outside the read and inbox capabilities, requests get an empty `404` with `Cache-Control: no-store`, so a caller
learns nothing about which ids exist:

- on the read surface, any method but `GET` and `HEAD`;
- on the read surface, any path but `/o/` plus exactly 64 lowercase hex characters (no trailing slash,
  no uppercase, no encoded characters, no traversal, no listing route);
- a missing, malformed or wrong token, compared in constant time (both sides are
  hashed with SHA-256 and the digests compared byte by byte);
- a missing object.

The query string is ignored; the path decides. If `READ_TOKEN` is unset or empty
the Worker refuses every read request. No CORS headers are sent (the phone is a native
app), and the token and `Authorization` header are never logged.

On the read surface, storage failure returns `500` when R2 itself fails for a caller
who already presented the right token, so an outage never looks like a deletion.

## Encrypted inbox

`PUT /in/<64 lowercase hex>` accepts only `Authorization: Bearer <upload token>`.
`UPLOAD_TOKEN` is independent of `READ_TOKEN`; an absent, empty, non-string or
trimmed-equal upload binding disables uploads without affecting reads. Uploads
can never read/list/delete objects or write `o/`; read credentials cannot upload.
Route and authorization are checked before reading the body or touching R2.

Require `Content-Type: application/octet-stream` and absent or identity content
encoding. Bodies must be 28–8,388,608 bytes. The streaming cap applies even with
missing or dishonest Content-Length. Invalid lengths/short bodies return `400`,
oversized bodies `413`, and unsupported media/encoding `415`.

First durable creation returns `201`. R2 conditional put with `If-None-Match: *`
prevents replacement, including concurrent requests: identical bytes return
`204`, conflicting bytes `409`. Retries do not refresh object age. Storage or
uncertain admission failures return `500`. A bounded, paginated `in/` list counts
all objects, including malformed keys, before accepting a new id. At 64 objects,
new ids get `429` with `Retry-After: 60`; existing-id retries still work. The count
check can race, as accepted by the build cut. There is no Durable Object, hourly
rate state or aggregate byte quota. Revoking the upload secret stops new uploads.

Every inbox response is empty, `Cache-Control: no-store`, without CORS, content,
metadata or credentials. Tokens, ciphertext and storage exceptions are not logged.
The Worker stores opaque ciphertext, not validated/decrypted handwritten payloads.

## Deploy

The bucket must have **public access off**: no managed public URL and no custom
domain on it. This Worker is the only way in.

1. Create the bucket: `npx wrangler r2 bucket create <your-bucket>`.
2. `cp wrangler.example.toml wrangler.toml` and fill in the Worker and bucket
   names. `wrangler.toml` is gitignored; never commit it.
3. Set the phone's read token: `npx wrangler secret put READ_TOKEN`. It prompts,
   so the token never lands in shell history.
4. For inbox use, provision a separate upload secret with
   `npx wrangler secret put UPLOAD_TOKEN`. Its value must arrive **via stdin
   only**, from the dedicated Mac provisioner reading the Keychain value in memory.
   Never put the value in argv, shell expansions, environment variables, temporary
   files, transcripts or deployment config. Only the binding name is on argv.
   Leave the binding absent to keep uploads disabled; delete/revoke it to stop
   uploads independently of reads.
5. Before enabling inbox uploads, configure an R2 object lifecycle rule in the
   dashboard: prefix **`in/`**, expire/delete objects **30 days after creation**.
   Do not apply it to `o/` or the whole bucket. Verify the prefix-specific rule
   with synthetic objects before enablement. This is an operational bucket rule,
   not something this Worker or the Wrangler example provisions. Pending uploads
   on the phone must disclose the 30-day retention limit.
6. `npx wrangler deploy`. An account with no `workers.dev` subdomain refuses a
   `workers_dev = true` deploy; either register one in the dashboard, or set
   `workers_dev = false` and serve it on a hostname in a zone you own:
   `routes = [{ pattern = "<host>", custom_domain = true }]`. Wrangler prints the Worker's URL; that URL and the read
   token go into the pairing code on the Mac, nowhere else.
7. In the Cloudflare dashboard, create an R2 API token scoped to that one bucket
   with object read and write. The Mac writes with it; the phone never has it.

Rotate the phone's access by running step 3 again with a new token and re-pairing.

## Test

```
npm test
```

Runs `node --test` against an in-memory fake of the R2 bucket. No dependencies,
no network, nothing deployed.

## Optional artifact links

Set the non-secret `LINK_APP_ID` Worker variable to the signed iOS application
identifier to enable the public Apple app association and generic `/open/<id>`
fallback. They never access R2 and never disclose whether an id exists. Without
this variable both routes remain 404. See [artifact links](../../docs/artifact-links.md).
