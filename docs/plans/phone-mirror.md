# Plan: a read-only phone mirror

Status: built 2026-09-30 (Mac publisher, Worker, iOS app in its own private repo). Phases 1–4 done; still to confirm on the phone: the QR scan and a first sync against the live Worker.

Read your notes and Artifacts on an iPhone without Obsidian Sync. The Mac publishes
an encrypted copy to free object storage, and a small iOS app keeps a copy of its
own and reads it offline. The phone never writes back, so there is nothing to merge:
the Mac's vault is the only version, and the phone shows its last copy.

**This repo is public.** The feature ships in Onyx's code, so it has to be safe to
publish that code: it does nothing on anyone's Mac, the owner's included, until it
is deliberately turned on, and no destination, credential or vault content ever
lands in a tracked file. The gates below are the design, not an add-on.

## Shape

```
Mac (Onyx)                        Cloudflare                     iPhone
─────────────                     ──────────                     ──────
vault + Artifacts                 R2 bucket (private)            Onyx Mirror app
  │ build pages (viewer.py)         holds only ciphertext,         fetch index
  │ encrypt each file               objects named by opaque ids    download changed ids
  │ upload changed objects ──────▶                                 decrypt on read
  │   (write-only R2 key)         Worker: GET /o/<id> + token ◀──  (read-only token)
```

- **Storage: Cloudflare R2.** Free tier is 10 GB stored and free downloads; the
  copy is a few hundred MB. No machine to maintain.
- **Worker, about 20 lines.** Checks the phone's bearer token and returns one
  object by id. Free up to 100,000 requests a day.
- **Encryption: AES-256-GCM**, done on the Mac, undone on the phone (CryptoKit's
  `AES.GCM.SealedBox(combined:)` reads the same nonce‖ciphertext‖tag layout
  Python's `AESGCM` writes). Cloudflare sees neither contents nor names.

## The gates

Each gate gets a test, listed under Invariants. A change that makes one fail is
wrong, as with the rest of `AGENTS.md`.

1. **Inert without its config file.** The mirror runs only when
   `~/Library/Application Support/Onyx/mirror.toml` exists and says
   `enabled = true`. No default turns it on, it has no row in the SQLite
   `settings` table, and the Settings pane shows nothing about it unless that file
   exists. Without the file: no network call, no files written, no background task.
2. **Its dependency is opt-in.** Encryption needs `cryptography`, which Onyx does
   not depend on today. It goes in a `mirror` extra in `pyproject.toml`
   (`pip install onyx[mirror]`), imported lazily inside the mirror module, so a
   normal install doesn't even contain the code path's requirements.
3. **An explicit include list, never "the whole vault".** `mirror.toml` names the
   paths to publish. There is no default list. A page is published only if
   Onyx's own vault index (`vault.VaultIndex`, what the sidebar lists) has it
   under an included path, so the mirror never walks the disk on its own and
   follows exactly the links the vault already follows: an Artifacts entry is a
   symlink the owner made on purpose, and a linked folder in the notes vault is
   one the sidebar already shows. Always excluded: anything under a dot-folder
   (`.obsidian`, `.trash`, plugin caches such as `.smart-env`), any path under an
   `exclude` entry, and any note whose frontmatter says `mirror: false`.
4. **Assets: only what a page references.** A page's images and files go up only
   if the page itself references them, the same boundary `/_fs` enforces
   (`prepare_html`'s asset sink). The mirror never uploads a folder wholesale.
5. **Credentials live in the Keychain, nowhere else.** The R2 write key, the
   Worker URL and the encryption key are stored under Onyx's own Keychain service
   (`onyx-mirror`) by a setup command that reads them from a prompt, never from
   argv. They never appear in `mirror.toml`, the settings table,
   `/api/settings`, `/api/diagnostics`, logs or error pages.
6. **Nothing readable leaves the Mac.** Every object is encrypted, the index
   included. Object names are an HMAC of the page's path under a key of their
   own, so a folder or client name never reaches Cloudflare as a filename.
7. **The Worker refuses by default.** The bucket has no public `r2.dev` access.
   The Worker answers only `GET /o/<64 hex chars>` with a valid bearer token
   (constant-time compare), has no listing route, and returns 404 for everything
   else. The phone's token can only read; the Mac writes with a separate R2 key
   scoped to that one bucket.
8. **No private endpoint in the repo.** The Worker's `wrangler.toml` (bucket
   name, account id, route) is gitignored; only `wrangler.example.toml` is
   tracked. A test scans tracked files for `*.workers.dev` hosts, R2 account
   endpoints and bearer-shaped strings, and fails on anything but the
   placeholders. Test fixtures are synthetic vaults only.
9. **A kill switch.** `onyx mirror stop` turns publishing off. `onyx mirror wipe`
   deletes every object in the bucket. Rotating the encryption key makes every old
   copy, anywhere, unreadable. Revoking the phone token locks the app.

## Wire format v1

The Mac, the Worker and the phone agree on exactly this. Changing any of it is a
new version (`v` in the index, the salt below, and the pairing prefix together).

**Keys.** One random 32-byte master key `M`. Two keys derive from it with
HKDF-SHA256, salt `b"onyx-mirror/v1"`, 32 bytes each:
`K_enc` with info `b"enc"`, `K_id` with info `b"id"`.

**Object ids.** `id(name) = hex(HMAC-SHA256(K_id, utf8(name)))`, 64 lowercase
hex characters. Names:
- `index` for the index;
- `page:` + the page's mirror path, which is `Notes/<path in the vault>` or
  `Artifacts/<path of its entry in Artifacts>` (POSIX separators), or, for another
  notes vault (Settings ▸ Vaults ▸ Other vaults, added 2026-10-02),
  `<its folder's name>/<path in that vault>`: `Dark Label/Patterns/Offers.md`. A
  name already taken takes a number (`Notes 2`). It is still v1: ids derive the
  same way, and a phone lists any top-level name it doesn't know as a folder;
  the app orders the roots as the Mac's Library does, Notes, the other vaults,
  then Artifacts;
- `asset:` + the asset file's realpath.

**Blobs.** `blob = nonce(12 random bytes) ‖ AES-256-GCM(K_enc, nonce, plaintext,
aad = ascii(id))`, the ciphertext followed by its 16-byte tag. This is Python
`AESGCM(K_enc).encrypt(nonce, data, id.encode())` with the nonce prepended, and
CryptoKit `AES.GCM.SealedBox(combined: blob)` opened with
`authenticating: Data(id.utf8)`. The id as AAD binds each blob to its name, so a
store that swaps two objects makes both fail to open.

**Storage and fetch.** R2 key `o/<id>`. The Worker serves `GET`/`HEAD`
`/o/<id>` with `Authorization: Bearer <read token>`: 200 with the blob, an
`ETag`, `Cache-Control: no-store`; 304 on a matching `If-None-Match`; 404 for
everything else, a bad or missing token included.

**Index.** The plaintext is raw DEFLATE (RFC 1951, no zlib header: Python
`zlib.compressobj(wbits=-15)`, Apple `NSData.decompressed(using: .zlib)`) of
UTF-8 JSON:

```json
{
  "v": 1,
  "published_at": "2026-09-30T12:00:00Z",
  "pages": [{"id": "…", "path": "Notes/Folder/Note.md", "title": "Note",
             "kind": "markdown", "sha": "…", "size": 1234,
             "mtime": 1790000000.0, "text": "plain text for search"}],
  "assets": [{"id": "…", "mime": "image/png", "sha": "…", "size": 5678}]
}
```

`kind` is `markdown`, `html` or `text`. `sha` is SHA-256 hex of the **blob**
(what the phone stores), `size` its byte length. `text` is at most 20,000
characters. A blob is re-encrypted only when its plaintext changes, so an
unchanged page keeps its `sha` and the phone doesn't download it again.

**Look (optional, added 2026-09-30).** The index may carry `"look"`, so the phone
wears what the Mac app wears. A phone that doesn't know it ignores it, so it is still
v1:

```json
"look": {
  "vault": {"mode": "light", "base": [253, 246, 227], "tokens": {"--bg-primary": "253 246 227", "…": "…"}},
  "vaults": {"light": {"mode": "light", "…": "…"}, "dark": {"mode": "dark", "…": "…"}},
  "follow_page": true,
  "appearance": "system"
}
```

- `vault` is `vault_look.palette(markdown snapshot, sidebar snapshot)` exactly as the
  Mac computes it (`current_vault_look`): `mode`, `base`, and `tokens`, whose values
  are space-separated RGB triplets (`"253 246 227"`), `rgb(r g b/.14)` strings for
  `--line`, `--line-soft` and `--selected`, and a CSS font list for the optional
  `--ui-font`. It is `null` when "Match vault appearance" is off or the snapshots
  give no readable palette. While it is set, the whole app, its web views included,
  takes `mode`, as the Mac's window does. It is in the mode the Mac's Color theme
  picks while the look is on (`vault_mode`: Same as Obsidian, System, Light or Dark).
- `vaults` (optional, added 2026-10-02) is the same palette for each of the vault's
  colour modes the Obsidian plugin has measured: it measures the mode Obsidian shows
  and the other one beside it. A mode not measured yet is `null`, and `vaults` is
  `null` whenever `vault` is off. The phone's own Appearance setting (Same as Mac,
  System, Light or Dark) wears `vaults[mode]`. Notes are published with both modes'
  reading styles, each under its `prefers-color-scheme` block, once both are measured,
  so a note follows the mode the phone holds its web views to.
- `follow_page` is the Mac's "follow the page" setting (`html_follow_page`). While
  it is on, an HTML page's measured colours (the page's opaque body ground, or the
  root's when the body is transparent; none when either has a background image; the
  body's text colour; the first visible link's colour, or Onyx blue
  `rgb(58, 131, 247)` when there is none) go through the same palette rules as
  `POST /api/page-look`. The chrome wears that palette while the page is showing.
  `tests/fixtures/mirror_look_vectors.json` holds the cases a port must reproduce.
- `appearance` is the Mac's app theme (`system`, `light` or `dark`), used when
  `vault` is `null`.

**Library (optional, added 2026-09-30).** A second small object, named `library`
(`id("library")`, sealed and raw-DEFLATEd like the index), carries what the Mac's
Library home shows. It is its own object because it changes whenever a page is
opened, and re-sending the 1.7 MB index for that would be waste:

```json
{
  "v": 1,
  "recent": [{"id": "<page id>", "opened_at": 1790000000.0}],
  "chats": [{"id": "<chat page id>", "doc": "<page id>", "title": "…",
             "action": "ask", "turns": 3, "started_at": 1790000000.0,
             "updated_at": 1790000500.0}]
}
```

- `recent`: the Mac's recently opened documents (newest first, at most 30), only
  those that are published pages; a document outside the mirror is never listed.
- `chats`: conversation threads (a question and its follow-ups), newest first by
  `updated_at`, at most 100, only completed asks, and only when `mirror.toml` says
  `chats = true` (off by default) and only for a thread whose document is a
  published page. `action` is `ask`, `eli5` or `prove` (the thread's first
  turn); `turns` counts completed answers in it.
- Each thread is also a page in the index: `kind` `"chat"`, path
  `Chats/<first request id>`, name `page:Chats/<first request id>`. Its HTML is
  built on the Mac: a link back to its document (`href="<page id>"`), then each
  turn's label, the highlighted passage (first turn), the question, and the answer
  rendered from Markdown with raw HTML off, in the vault's reading theme. Links in
  an answer are kept only for `http(s)`; anything else becomes
  `#onyx-unpublished`. Chat pages are searchable on the phone but are not part of
  the folder tree.
- The phone may merge `recent` with its own record of pages it opened (it never
  writes back), newest first.
- Remove from Recents on the Mac drops the page from `recent` and the thread from
  `chats`. The phone has its own Remove from Recents, which hides a row on the
  phone only, since it never writes back. A row hidden there returns when its
  `opened_at` or `updated_at` moves past the time it showed when it was removed.
- The library is uploaded after the index, so everything it names is already
  there; the phone ignores any id the index doesn't list.

**Pages.** UTF-8 HTML, complete documents. A link to another published page is
the relative `href="<id>"` (plus `#fragment`); an image or other asset is
`src="<id>"`; a link to a page that isn't published is
`href="#onyx-unpublished"`. The phone serves every object at
`onyx-mirror://o/<id>`, so relative ids resolve with no scheme in the page.

**Pairing.** `onyxmirror1:` + base64url, no padding, of JSON
`{"u": "<Worker base URL, no trailing slash>", "t": "<read token>",
"k": "<base64url M, no padding>"}`. The Mac shows it as a QR code in the
terminal (`onyx mirror pair`) or copies it (`--copy`); the phone scans or pastes
it and keeps it in its Keychain.

**Mac-side config.** `~/Library/Application Support/Onyx/mirror.toml`:

```toml
enabled = true
interval_minutes = 5
include = ["Notes/Areas", "Artifacts"]   # mirror paths; "Notes" is the whole vault
# Another notes vault is reached by its folder's name, and stays home until named:
# include = ["Notes", "Dark Label/Patterns", "Artifacts"]
exclude = []
```

Keychain service `onyx-mirror`, one item per account: `master_key`,
`read_token`, `worker_url`, `r2_account_id`, `r2_bucket`, `r2_access_key_id`,
`r2_secret_access_key`.

## Pieces

| Piece | Where | Public? |
|---|---|---|
| Publisher, crypto, uploader | `src/onyx/mirror/` | Yes (generic, inert by default) |
| Worker | `integrations/mirror-worker/` (+ `wrangler.example.toml`) | Yes (no config) |
| iOS app | its own private repo (decided) | No |

**Publisher.** For each included page:
- Markdown goes through `viewer.load_local_document(path, display_path=…,
  vault=index)` with its vault's Markdown theme CSS added (another vault's own
  once Obsidian has measured it, else the primary's), as `/view` does, so the
  page matches the app. Its `RenderContext.view_url` is overridden to point
  links at mirror ids instead of `/view?src=…`, which covers wikilinks and
  relative links, since both go through it.
- Artifacts HTML is published as the author wrote it (scripts kept, as trusted
  local HTML already is), with its asset references rewritten to mirror ids
  through the same `_ASSET_RE` pass `prepare_html` uses. No `ask.js` is added.
- The index (encrypted, one object) lists every page's id, title, folder, kind,
  size and a hash of its encrypted bytes, plus a plain-text extract per page for
  search on the phone.
- It re-publishes a page when its built output's hash changes (so a theme change
  counts), uploads only changed objects, and deletes the objects the new index no
  longer lists. It runs every 5 minutes while enabled, plus a *Publish now*.
- Upload is stdlib `urllib` plus a small SigV4 signer. No `boto3`.

**iOS app (SwiftUI).**
- Fetches the index (with ETag), downloads only ids whose hash changed, deletes
  what the index dropped.
- Stores the encrypted objects as they came. A `WKURLSchemeHandler` for
  `onyx-mirror://` decrypts each one when the reader asks for it, so relative
  links and images work and no plaintext is written to disk.
- Sidebar tree, title and full-text search over the index, dark mode, and a
  "published 12 min ago" line so a stale copy says so.
- The reader's CSP allows no network connections: pages read offline and can't
  phone home.
- Goes onto the phone by direct Xcode device install; no TestFlight.

## Phases

1. **Gates, crypto and publisher, to a local folder.** No network. All
   invariant tests below pass; a synthetic vault publishes, decrypts back and
   matches.
   *Risk:* link rewriting diverges from the reader's. *Handle:* build through
   `viewer`'s own renderer with an overridden `view_url`, never a second renderer.
2. **R2 and Worker.** Create the bucket (no public access), the Worker, the
   scoped write key and the read token. *Verify:* `curl` without a token → 404,
   with a token → ciphertext only, no listing route.
   *Risk:* a key set as a command argument or printed. *Handle:* keys go in with
   `wrangler secret put` and the Keychain prompt, and are never echoed.
3. **iOS app v1.** Index sync, decrypt, sidebar, reader, offline.
   *Risk:* Artifacts pages with scripts or relative assets break in the scheme
   handler. *Handle:* test the heaviest page (narrated explainers with inlined
   audio) first.
4. **Search and polish.** Full-text search, staleness line, wipe/lock flows.

## Invariants (tests to add)

- `test_mirror_is_inert_without_its_config` (no socket, no file, no task)
- `test_mirror_publishes_only_included_folders` (dot-folders, `mirror: false`
  notes and symlinks escaping the include roots stay out)
- `test_mirror_uploads_only_assets_a_page_references`
- `test_mirror_sends_no_plaintext` (a canary string in a note's body, title,
  filename and folder name appears in no uploaded byte and no object key)
- `test_mirror_credentials_never_reach_settings_or_logs`
- `test_repo_tracks_no_private_endpoint`
- Worker: refuses without a token, has no listing route, serves only well-formed ids

Once built, these join the Invariants section of `AGENTS.md`.

## Decisions

- The iOS app stays in its own private repo (decided 2026-09-30).
- Publish every 5 minutes while enabled, plus *Publish now* (decided 2026-09-30).
- Still open: which folders go in the include list. Client folders are the ones
  to decide on deliberately; encryption makes including them safe, but it's
  still a copy on a phone. This lives only in `mirror.toml`, never in the repo.

## Inbox v1

Status: specification, not built. One handwritten page saved on the phone becomes
one new Markdown note on the Mac. This is the first phone → Mac path. It is an
append-only inbox, not a second editor or a sync protocol.

**Contract change.** For this feature, replace the opening sentence “The phone
never writes back, so there is nothing to merge” with “The phone never edits an
existing Mac note. It may submit a new handwritten page to a separate encrypted
inbox, which the Mac files as a new note; there is still nothing to merge.” The
Mac's vault remains authoritative. The Library's local recents and removals still
never write back. This section is the narrow amendment to Shape, gate 7 and
Storage and fetch: the existing read token remains read-only; a different token
allows only the new inbox PUT. No existing read, publication, filesystem or model
capability becomes a write capability.

Citations below are to the current checkout, before implementation. Phone paths
are relative to `/Users/cx/Projects/xcode/onyx-mirror`; other paths are relative to
this repo. Requirements described as new are not claims that the code already
implements them.

**Opt-in and gates.** Add a non-secret `inbox = true` switch in `mirror.toml`,
absent or false by default. It enables import into the primary notes vault only,
not Artifacts or another notes vault. The destination comes from the Mac's
`vault_root`, mapped to Notes by `src/onyx/mirror/service.py:49–51`; the phone
cannot choose it. No configured, existing primary vault means no import and no
acknowledgement or deletion. The switch must survive config rendering and stop;
the current config has only `chats` as its extra switch
(`src/onyx/mirror/config.py:25–33`, `:96–117`).

Every existing gate still holds, with these explicit additions:

- Gate 1: the real entry point's `AppConfig.mirror`, an enabled, valid config and
  a non-empty include remain prerequisites for any inbox task, network or state.
  These checks exist at `src/onyx/app.py:418–426`,
  `src/onyx/mirror/service.py:182–188` and `src/onyx/mirror/config.py:73–87`.
  Inbox additionally requires its own switch; setup or pairing does not enable it.
- Gate 2: crypto stays lazy and opt-in (`src/onyx/mirror/crypto.py:54–59`). No
  new importer dependency is loaded by a normal, mirror-disabled install.
- Gate 3: importing does not add an include. Read-back requires the vault index,
  include, exclude, dot-folder and frontmatter checks, unchanged. Enabling inbox
  explicitly authorizes creation only in `Inbox/Handwritten` within Notes.
- Gate 4: publication still collects only referenced, allowed assets under home;
  import never walks or uploads the attachment directory wholesale.
- Gate 5: the new upload token has the same Keychain-only local custody as the
  other credentials; the Worker has its secret binding. No secrets in settings,
  diagnostics, config, reports, logs, argv or tracked files.
- Gate 6: PNG, OCR, drawing, timestamps and metadata leave the phone encrypted.
  New object names are HMACs, never note titles or dates. The Worker sees sizes,
  request times and opaque ids, as it already sees for publication.
- Gate 7: only authenticated GET/HEAD of `o/` and upload-token PUT of `in/` exist.
  There is no inbox GET, HEAD, list, delete, CORS or public bucket access. The
  read token gains no permission. Everything outside these two capabilities is
  an empty, no-store 404 before touching storage.
- Gate 8: only synthetic credentials, hosts, keys and handwritten samples in
  tests. Deployment identifiers and secret values remain untracked.
- Gate 9: stop disables both directions at the next cycle, matching today's
  config reload (`src/onyx/mirror/service.py:155–159`). A cycle rechecks the
  switches before starting each import; an already-started durable commit may
  finish. Stop does not revoke Worker uploads: revoke the upload secret to stop
  those. Wipe must now delete both `o/` and `in/`, including malformed keys,
  under the same process lock; it must not delete filed notes or replay records.
  Today's wipe only lists the `o/` store (`src/onyx/mirror/cli.py:253–264` and
  `src/onyx/mirror/store.py:193–212`), despite the plan's “every object” wording.
  Key rotation stops old ciphertext opening under the new key; it cannot erase
  keys or plaintext already obtained by a stolen phone. Read-token revocation
  prevents future downloads, not offline reading of its existing copy.

The AGENTS.md invariants also remain: this is a separate user-authorized create
path, with no model write tool, no change to source-edit capabilities or origin
checks, no broader `/_fs` access, no remote script execution and no write through
a linked folder. Implementation must update the old read-only wording in its
comments and invariant descriptions to this precise exception, not remove tests.

**Phone capture and wire envelope.** A new Handwritten page presents a
`PKCanvasView` and tool picker, with finger drawing on iPhone. It does not require
an Apple Pencil. One fixed portrait page, white background, black ink initially;
the picker can change ink and eraser. Save snapshots the drawing, renders a PNG
at no more than 2048 × 3072 pixels, and runs Vision text recognition locally on
that image. No OCR service or model request. Empty recognition is a valid empty
string. Recognition failure offers Retry or Save without text, never silently
loses the ink. Save is disabled while that snapshot is being committed; later
changes become a new save, never a revision of an uploaded object.

The new plaintext is uncompressed UTF-8 JSON, with an inbox schema version of 1,
kind `handwritten`, a random UUID in canonical lowercase form as `capture_id`,
`created_at` in UTC RFC 3339 to seconds, the integer capture-time UTC offset in
minutes, `ocr_text`, and unpadded base64url `png` and `drawing` fields. `drawing`
is the exact `PKDrawing.dataRepresentation()` of the snapshot. There are no
client filenames, vault paths, titles, URLs or arbitrary metadata in v1; reject
unknown fields, duplicate JSON keys and wrong types. Timestamp is captured at
Save, not retry. The offset is between −840 and +840; the date must be a real
year 0001–9999 date. A badly set clock is not a reason to discard the note.

The object id is the existing HMAC function applied to the new name
`inbox:` followed by `capture_id`. The Mac recomputes it after decryption and
requires equality with the URL id. This separates ids from page, asset, index
and library names without changing derivation. Seal with the existing master
key's `K_enc`, a fresh random 12-byte nonce, and the 64 ASCII id bytes as AAD;
bytes are nonce, ciphertext, 16-byte tag, exactly Wire format v1
(`src/onyx/mirror/crypto.py:70–105`; phone
`OnyxMirror/Core/MirrorCrypto.swift:16–49`). This adds a name and a distinct
payload schema; it changes neither the existing index version, HKDF salt,
cryptographic layout nor pairing prefix. Inbox JSON is not DEFLATEd, so it has
no inflation bomb. Promote the phone's existing seal operation out of DEBUG;
it is currently unavailable in a release build (`MirrorCrypto.swift:44–51`).

Require PNG ≤4 MiB, drawing ≤1 MiB, OCR ≤64 KiB UTF-8, PNG dimensions each
positive and no more than 3072 with at most 8 million pixels. The Mac checks the
PNG signature, structural validity, dimensions and bounded decoded pixel count;
no executing or launching an image/drawing helper. Drawing is opaque bounded
binary on the Mac, not a trusted or executable document. Total plaintext ≤7 MiB;
sealed body ≤8 MiB (8,388,608 bytes), at least 28 bytes. Five MiB of binary becomes
about 6.67 MiB in base64, leaving room for OCR and fields; the cap comfortably
fits one page without accepting arbitrary large documents. Exceeding any phone
limit leaves the canvas available and explains that Save did not queue it.

Commit the sealed bytes atomically to a separate protected outbox before showing
“Queued”. It is outside the downloaded `o/` store, whose sync sweeps dropped ids
(`OnyxMirror/Core/SyncEngine.swift:138–150`). Drafts, saved snapshots and OCR
also persist only as encrypted blobs, never plaintext PNG/JSON/drawing or temp
files. Use complete file protection and exclusion from backup, as the phone's
CLAUDE.md requires. Limit the outbox to 64 entries and 256 MiB, refusing further
saves without dropping anything. Keep id, bytes and key-generation association
stable across crashes and retries: never reseal the same submission on retry.

A separate upload client uses HTTPS, an ephemeral no-cookie/no-cache session and
refuses redirects, following the existing read client's protections
(`OnyxMirror/Core/MirrorClient.swift:38–49`, `:76–83`). It uses only the upload
token on PUT. Retry on launch, foreground, connectivity recovery and explicit
Retry, with exponential backoff and jitter from 5 seconds to 5 minutes. No
promise of iOS background execution. Network errors, 429 and 5xx retain the item;
404 pauses retries and offers re-pairing, without distinguishing a missing route
from revocation. 400, 409, 413 and 415 keep a visible failed item for review;
they do not generate a fresh id automatically. Successful 201 or 204 means
“Uploaded; waiting for Mac”, not “Filed”. Retain the encrypted local submission
until read-back confirms its id, or the user explicitly discards it. Unpairing
warns about unsent pages, then removes credentials and all outbox/draft blobs;
launching unpaired sweeps leftovers. A changed master key never silently resends
old-key blobs or relabels them as new captures.

**Worker admission.** Add exactly `PUT /in/<64 lowercase hex>` with
`Authorization: Bearer <upload token>`. Store opaque bytes at `in/<id>` with
content type `application/octet-stream`. Require that request content type;
reject content encoding other than absent/identity. Missing, empty or non-string
`UPLOAD_TOKEN` disables uploads only. If its trimmed value equals `READ_TOKEN`,
disable uploads rather than accidentally granting the reader writes. Apply the
existing hash-both-values and full-length XOR comparison to this token too
(`integrations/mirror-worker/src/index.js:20–32`). Authenticate route and method
before reading the body or contacting storage; the read-token PUT, upload-token
GET/HEAD, any inbox read/list, other methods and malformed paths all get 404.
Existing GET/HEAD, ETag, no-store and no-CORS behaviour stays unchanged
(`integrations/mirror-worker/src/index.js:50–114`).

For an authenticated, well-formed upload: 415 for wrong content type or encoding,
400 for a body shorter than 28 bytes or invalid length header, 413 above 8 MiB,
201 for first durable creation, 204 for an identical retry, 409 for different
bytes at an occupied id, 429 with Retry-After for capacity/rate refusal, 500 for
storage/admission failure. All responses have empty bodies, no-store and no CORS;
no response echoes token, metadata or stored content. Enforce the size while
streaming, not just Content-Length; abort after cap plus one, including a missing
or dishonest length. No partial R2 object survives a rejected upload.

First bytes win. Atomic create-if-absent and comparison of bounded stored
ciphertext make concurrent retries safe; never implement this as an unguarded
GET then PUT. Identical retry must not refresh retention age. A different body
cannot replace an accepted page, even with the upload token. An authenticated
caller can learn occupied/not-occupied for a guessed id through these statuses,
not its contents; ids have no listing or predictable date namespace.

A size cap alone does not bound R2. Require one internal Durable Object admission
coordinator per inbox, not an in-memory Worker counter: serialize all creations,
rate checks and conflict checks through it, with no public coordinator endpoint.
Before accepting a new id, enforce at most 64 outstanding objects, 256 MiB of
`in/` ciphertext and 60 new ids per rolling hour. Keep rate state durable across
restarts; identical retries do not spend another slot. Reconcile occupancy against
R2 under serialized admission, with bounded listing (stop at 65), so direct Mac
deletions free capacity and crash leftovers cannot cause quota undercounting.
Count malformed inbox objects too. Fail closed on uncertain quota or conflicting
state. A lifecycle rule expires `in/` after 30 days as a final bound on abandoned
uploads; never apply it to `o/`. Show this retention limit beside pending uploads.
The phone's retained encrypted copy allows an explicit re-upload of the same id
and bytes after expiration. Reconcile expiry/deletion before admitting more;
test crashes between reservation, R2 commit and response. These are new required
deployment pieces, not capabilities present in today's Worker.

### Mac-side transcription

With `inbox = true`, `handwriting = "claude"` (the default) reads the validated PNG
using `claude -p --model claude-haiku-5-5` through the same binary discovery and
subscription-only environment as Ask. This sends the image to Claude. The PNG is
an in-memory base64 image block on stream-json stdin, never a path or temp image.
All tools, MCP servers, customizations and session persistence are disabled;
the process runs from a fresh empty temporary directory. It has a 90-second
wall-clock budget and a 64 KiB output cap. Invalid or error JSON is a failed reading.

Claude failure falls back to Apple's `SystemLanguageModel.default` on macOS 27+
through `Contents/Helpers/onyx-handwriting` (60 seconds, 64 KiB), with no network
or Private Cloud Compute. `handwriting = "on-device"` uses only that helper;
`handwriting = "off"` disables transcription. Values are parsed strictly.

Success adds `transcribed_by: claude-haiku-5-5` or `apple-on-device` to frontmatter
and literal fenced `## Text`; the phone reading remains under `## OCR (phone)`.
Fences outsize every backtick run. Failed readers leave the original `## OCR`
format intact and never prevent filing. Both run under the existing publisher
lock, before note publication and journal commit.

`onyx mirror inbox-retext <note.md>` retries with the configured engine and the
same fallback, retaining other frontmatter and phone OCR. An optional
`--engine claude|on-device` overrides the setting (including `off`). It takes
`state.lock`, reads only the note's `Attachments/<onyx_inbox_id>/page.png`, refuses
paths outside `Inbox/Handwritten` and linked components, and replaces the note
only when a reading is available and the note has not changed. For development,
`ONYX_HANDWRITING_HELPER` must name an absolute executable path; the bundled app
otherwise uses its fixed helper path.

**Mac import and durable filing.** Run a bounded inbox drain inside the existing
publisher cycle, after its config check and before building the outgoing mirror.
It shares the publisher/wipe process lock (currently
`src/onyx/mirror/publish.py:65–74`); refactor lock ownership rather than recursively
acquiring it. Import and publication have separate error handling, so an inbox
failure does not prevent outbound publishing. The current cycle just invokes
publish and catches one cycle's errors (`src/onyx/mirror/service.py:155–179`).

Use the existing Mac Keychain R2 credentials and SigV4 transport directly, not
the phone's Worker token. The Mac already builds `R2Store.from_secrets` in the
cycle, and the store signs S3 requests and lists with GET
(`src/onyx/mirror/service.py:163–165`; `src/onyx/mirror/store.py:145–176`,
`:193–212`). The diagram's “write-only R2 key” is misleading: listing already
requires read/list access. Reuse the bucket-scoped credential if it permits
object GET; otherwise explicitly provision that permission on the Mac alone.
The repo cannot establish the deployed credential's permissions. Add separate,
fixed-prefix inbox list, bounded get and delete operations. Today's Store has no
object get and hardcodes `o/` (`src/onyx/mirror/store.py:25–42`, `:185–212`);
do not turn it into an arbitrary-key or arbitrary-path API. Existing `o/`
listing, publication cleanup and phone downloads must never sweep `in/`.

List with pagination, persisting a cursor for fairness. Process at most 16
objects or 64 MiB fetched per cycle, checking size before and during GET. One
object at a time, no unbounded list, read, JSON parse or decoded image allocation.
Authenticate with the URL id as AAD, validate the entire schema and all the
limits above, decode base64 strictly and recompute the HMAC id before writing
any vault file. Ignore no invalid field. A valid encrypted payload proves the
sender had the shared mirror key, not which phone or person wrote it.

File in `<notes vault>/Inbox/Handwritten/YYYY-MM-DD HHmm.md`, using capture time
plus its captured UTC offset, not the Mac's timezone on delivery. A taken minute
gets `YYYY-MM-DD HHmm (2).md`, then `(3)`, and so on. Reserve names exclusively;
never replace an existing file, even if it has apparently matching metadata.
Create attachments in `<notes vault>/Inbox/Handwritten/Attachments/<id>/`, named
`page.png` and `page.drawing`. A pre-existing foreign directory is a conflict,
not a place to reuse or overwrite. No phone field participates in a filesystem
path except the verified hex id and the strictly parsed/formatted timestamp.

The Markdown contains generated frontmatter `onyx_inbox_id`, `created_at` and
`capture_utc_offset_minutes`, a date heading, a standard Markdown image reference
to `Attachments/<id>/page.png`, a standard link labelled Original drawing to
`Attachments/<id>/page.drawing`, then an OCR heading and recognized text. Escape
OCR as literal Markdown text, preserving line breaks; it must not introduce
frontmatter, links, images, HTML, scripts, includes or filesystem references.
Empty OCR gets a fixed “No text recognized.” line. This preserves searchable
text without treating an authenticated but hostile sender as Markdown authority.
All metadata is generated from validated typed fields, never interpolated raw.

Anchor the root from trusted Mac settings, and traverse/create descendants with
directory handles and no-follow checks on every component. Refuse linked inbox,
attachment or staging folders, and root/ancestor identity changes during commit;
checking only final realpath or O_NOFOLLOW on the leaf is insufficient. Use
exclusive file creation and no-replace publication for every name, under the
lock, with checks against folder-swap races. A write cannot escape the original
vault even when an attacker swaps a folder for a symlink during import. Refuse
hard-linked/pre-existing targets rather than writing through them.

Add a private import journal in the Mac data directory, keyed by R2 destination,
master-key fingerprint and id, with a unique key, ciphertext hash, reserved note
and attachment paths, output hashes and prepared/filed/rejected states. Paths in
this private journal are local, not telemetry. Store no note bodies there.
Durably record the prepared reservation before creating files. Stage files in a
private importer-owned directory on the vault filesystem; flush and fsync both
attachments, then publish them without replacement and fsync their directories.
Publish the complete Markdown last without replacement and fsync its parent.
Only then durably mark filed (including the journal's directory on first create),
then delete the R2 object. A failed delete is retried next cycle without writing
another note. The visible Markdown is never half written or ahead of attachments.

Recovery resumes a prepared reservation only for verified importer-owned files
whose bytes match journal hashes; it cannot appropriate an unrelated file. A
crash after Markdown publication but before marking filed reconciles that same
reservation and marks it filed, not a new minute suffix. A changed/replaced
partial file pauses that id for review, never overwrites it. Filed ids remain
tombstones even if the user moves or deletes the note; a replay, including a
re-upload after R2 deletion, is deleted without another note. A different blob
for a filed id is rejected, never a revision. Losing/corrupting the journal
pauses imports for recovery rather than treating it as empty. Keep a protected
backup; do not prune filed tombstones or clear them on publish, stop or wipe.

Bad ciphertext, wrong AAD, wrong HMAC, unsupported version or malformed/oversized
payload: no local quarantine payload and no vault file. Record only a bounded
rejected-id/hash/reason tombstone, then delete the rejected R2 object. Continue
with other objects. For an object too large to fetch, use listing size/ETag as
its rejection mark and delete without reading it. Fixed reason codes and counts
only in logs, never OCR, filenames, URLs, tokens or library exception text;
this follows the current sanitized cycle errors (`service.py:169–178`). No
unbounded local hostile-blob archive. Transport/Keychain/disk/permission failures
are retryable, not invalid uploads: leave the remote object and do not mark filed.

Bound local damage even from a sender with both keys: at most 1 GiB of cumulative
new import files per explicitly enabled import budget, at most 100,000 journal
rows, and always leave at least 1 GiB free on both vault and journal volumes.
Include staging, attachments and note bytes in reservations; reclaim only owned
abandoned staging. At a limit, pause new imports with a fixed local status,
leave objects in R2 and keep outbound publication running. Resuming a spent
budget is a deliberate local action after review, never automatic pruning of
replay history. Rate-limit repeated rejection logging. Remote quota and expiry
still protect a Mac left off or paused.

**Read-back.** The next build (the same cycle if import finished first) discovers
the `.md` through `VaultIndex.build`, applies the ordinary gates and renders it
as any other note (`src/onyx/mirror/build.py:393–424`). Nothing inserts it directly
into the index or bypasses exclusion to manufacture a receipt. Publication
uploads objects before committing its index; phone sync downloads before index
commit and sweeps afterwards (`src/onyx/mirror/publish.py:1–6`;
`OnyxMirror/Core/SyncEngine.swift:138–150`).

PNG becomes a normal referenced asset, still subject to the home boundary and
extension allowlist (`src/onyx/mirror/build.py:161–177`). Raw `.drawing` is filed
and linked on the Mac but is not added to the mirror's asset allowlist in v1.
The existing allowlist lookup refuses unknown extensions; no broadening just to
return an opaque native attachment. Read-back is OCR plus PNG, not phone editing.
Add an optional `inbox_id` on a published page entry, obtained from the validated
generated frontmatter, to let the phone retire its local pending copy when that
entry is committed. Carry it only on included, published pages, never in an
independent global receipt list. Old phones ignore this optional field. A note
excluded by configuration, or assets outside home, stays excluded; pending UI
explains that upload acceptance alone does not guarantee mirrored read-back.

**Provisioning, pairing and revocation.** Explicit inbox setup generates a new
256-bit random base64url upload token, independent of the read token and master
key. Add account `upload_token` to the Mac's `onyx-mirror` Keychain allowlist;
it is optional for old mirrors and not a required publication credential
(`src/onyx/mirror/secrets.py:21–40`). Use the existing stdin-only `security -i`
writer (`secrets.py:97–105`). A dedicated provision step reads that Keychain
value in memory and passes it on stdin to `wrangler secret put UPLOAD_TOKEN`;
only the binding name is on argv. Never copy through env variables, a shell
expansion, a temporary file, a transcript or deployment config. Worker secret
storage is the explicit server-side exception to local Keychain-only custody.

New pairing codes retain `onyxmirror1:` and the existing `u`, `t`, `k`, adding
optional `w` for upload token. Only an explicit inbox pairing includes `w`;
ordinary read pairing stays unchanged. Phone parsing and its stored Keychain
form accept missing `w` as read-only, validate a present token as non-empty,
canonical base64url decoding to 32 bytes, and refuse one equal to `t`. The
current parser decodes only `u/t/k`, enforces HTTPS and a 32-byte master key;
its Keychain uses WhenUnlockedThisDeviceOnly
(`OnyxMirror/Core/Pairing.swift:35–85`, `:122–128`). Extend both parsed and
stored forms with this optional field; older apps ignore it and remain readers.
An already-paired updated phone remains read-only until explicitly re-paired;
no token discovery route, upgrade request using the read token, or automatic
permission grant. Hide/disable Save with a “Pair for handwritten notes” action
when upload capability is absent.

The plan's terminal QR description is already stale: current default pairing
writes a temporary QR PNG opened in Preview, with terminal and clipboard modes
also available (`src/onyx/mirror/cli.py:215–241`). To meet Keychain-only custody
for the new credential, inbox pairing displays a QR rendered entirely in memory
in a local native window, closing clears it, with no PNG/temp file, clipboard or
terminal output option for a code carrying `w`. The phone scans into memory and
stores the optional token only inside its existing Keychain pairing record.
The code is a bearer secret; anyone scanning it gets both capabilities and the
master key. No screenshots, analytics or QR contents in logs.

Rotation replaces the single Worker upload binding, then updates the Mac
Keychain and explicitly re-pairs authorized phones. No old-token grace period;
a failure part-way is fail-closed and can be retried locally. Deleting/unsetting
the binding revokes uploads without changing reads, `o/` or filed notes. Old
queued ciphertext may use the new upload token if the master key is unchanged.
Revoking reads is independent; losing a whole phone calls for rotating both
tokens and the master key and republishing, not merely unpairing this Mac.
Before planned master-key rotation, drain the inbox or explicitly review/discard
pending captures; otherwise old-key uploads will be rejected. Neither stop nor
rotation silently promises recovery of lost old keys.

**Threat model.** A stolen locked phone has protected encrypted local files and
an unlock-only, non-migrating Keychain item; an unlocked/compromised phone may
have the master key and both tokens. It can read the published copy and submit
valid new pages within quotas, but cannot edit an existing vault note, delete
remote objects, list the inbox or select a destination. Encryption cannot hide
content from a phone holding its decryption key. There is no per-device identity
or selective device revocation in v1.

A leaked upload token alone can submit garbage and consume the bounded inbox,
rate allowance and Worker requests. It cannot decrypt, read/list, overwrite an
occupied id or forge a payload that passes GCM and HMAC checks without the
master key. A leaked read token alone can fetch guessed `o/` ids and ciphertext,
not plaintext without the key, not `in/`, and cannot PUT. A key leak alone can
open ciphertext already obtained but is not a Worker authorization credential.
Replay of genuine bytes never files twice while the durable journal is intact.
With master key and upload token, an attacker can create plausible new notes;
there is no claim that OCR is trusted. Literal rendering, path isolation and
no-execution preserve the filesystem and script boundaries.

Oversized/chunked bodies are stopped at admission; malformed encrypted bodies
are bounded before parse; hostile fields cannot become paths or active Markdown;
PNG decoding is bounded and drawing bytes are never opened automatically. R2
filling is contained by admission quotas and expiry rather than the free tier's
size; saturation denies new uploads and can delay legitimate notes, not corrupt
or expose `o/`. An authorized attacker can keep the quota saturated until
revoked. Request charges and an unavailable Worker/R2 remain availability risks;
quotas are not a guarantee of free service. Mac disk and journal budgets prevent
unattended uploads consuming the whole disk. Existing cloud contents and revoked
phones' offline copies are not retroactively erased.

**Out of scope.** Editing an existing note from the phone, which reintroduces
versions and merging. Typed text and ink on the same canvas. Multiple pages per
submission, phone editing of the raw drawing after filing, per-device tokens,
server-side OCR, a delivery receipt bypassing include gates and automatic
publication of inbox notes regardless of configuration.

**Invariants (tests to add).** These are acceptance tests, not assertions that
new tests have been written by this specification. Keep all existing invariant
tests. Worker prose names follow its current `node:test` style; its existing
“only GET and HEAD are served” and “only /o/<64 lowercase hex> is served” tests
remain scoped to the read surface, with the new surface tested independently.
Run Worker tests with `node --test` in `integrations/mirror-worker`; Mac tests
with `PYTHONPATH=src python -m unittest discover -s tests`; phone tests in the
`OnyxMirrorTests` Xcode test target.

- Gates, default-off inbox, missing primary vault, lazy dependencies, stop and
  config round trips: `test_mirror_inbox_is_inert_without_every_gate` and
  `test_stop_preserves_inbox_config_and_stops_imports` in
  `tests/test_mirror_inbox.py`; retain `test_mirror_is_inert_without_its_config`.
- Exact shared envelope, HMAC namespace, AAD, nonce randomness and strict bounded
  schema: `test_mirror_inbox_matches_the_shared_vectors` and
  `test_mirror_inbox_rejects_invalid_payloads_before_writing` in
  `tests/test_mirror_inbox.py`; `testInboxMatchesTheSharedVectors` and
  `testInboxSavesUseFreshNoncesAndStableRetryBytes` in
  `OnyxMirrorTests/InboxTests.swift`. Synthetic vectors cover both directions,
  wrong ids/keys/tags, duplicate keys, all fields/types and size boundaries.
- Canvas snapshot, PNG/drawing agreement, local-only OCR, blank/error handling
  and pre-queue limits: `testSaveSnapshotsInkAndRunsOnlyLocalOCR` and
  `testFailedOrOversizedCaptureKeepsTheCanvas` in
  `OnyxMirrorTests/InboxTests.swift` (injected renderer/OCR plus a real
  PencilKit/Vision fixture); manually verify tool picker and finger ink on device.
- Encrypted drafts/outbox, atomic crash recovery, separate sweep, limits,
  unpair cleanup and key generation: `testInboxPersistsOnlyCiphertextAndSurvivesRestart`,
  `testInboxSurvivesMirrorSweepAndRefusesAFullOutbox` and
  `testUnpairAndKeyChangesDoNotLeakOrResendDrafts` in
  `OnyxMirrorTests/InboxTests.swift`.
- Separate upload client, redirects, status handling, retry triggers/backoff
  and honest uploaded/filed states: `testInboxUploadNeverUsesReadTokenOrFollowsRedirects`
  and `testInboxRetriesStableBytesAndRetainsUnconfirmedPages` in
  `OnyxMirrorTests/InboxClientTests.swift`.
- Worker capability split, missing/equal bindings, constant-time comparison,
  malformed paths, no reads/listing and refusals before body/storage:
  `PUT accepts only the separate upload bearer on /in/<64 lowercase hex>` and
  `upload credentials never grant reads and read credentials never grant writes`
  in `integrations/mirror-worker/test/inbox.test.js`. Assert the fixed digest
  comparison loop as well as wrong-length/last-byte token cases.
- Streaming cap, type/encoding, empty responses, no CORS/logged secrets and
  errors: `inbox bodies are bounded even without an honest Content-Length` and
  `inbox responses expose no content credentials or CORS headers` in
  `integrations/mirror-worker/test/inbox.test.js`.
- Atomic first-write-wins and retries: `concurrent inbox retries never replace accepted bytes`
  in `integrations/mirror-worker/test/inbox.test.js`, including conflicting
  bodies and failure after storage before response.
- Durable admission, rate/count/byte limits, reconciliation and expiry:
  `inbox admission stays bounded across concurrency crashes deletion and expiry`
  in `integrations/mirror-worker/test/inbox.test.js`; exercise the real admission
  coordinator in its local runtime, not only a fake bucket. Verify deployment's
  prefix-specific 30-day lifecycle rule with synthetic objects before enablement.
- Direct signed bounded/paginated R2 import, fair cycle budgets, namespace
  separation, wipe and failure isolation:
  `test_mirror_inbox_uses_signed_r2_and_never_sweeps_outgoing_objects` and
  `test_mirror_inbox_is_bounded_and_cannot_block_publishing` in
  `tests/test_mirror_inbox.py`.
- New-only filenames, minute collisions, literal OCR, attachments, UTC offset
  and hostile paths/symlink swaps/hard links:
  `test_mirror_inbox_creates_only_new_notes_and_their_attachments` and
  `test_mirror_inbox_never_writes_through_a_swapped_or_linked_folder` in
  `tests/test_mirror_inbox.py`.
- Durable commit, crash at every boundary, failed delete, replay after move or
  deletion and changed partial files:
  `test_mirror_inbox_recovery_files_each_id_once_and_deletes_only_after_commit`
  in `tests/test_mirror_inbox.py`.
- Rejection without payload quarantine, transport versus validation failures,
  local budgets, logging and corrupt-journal fail-closed behaviour:
  `test_mirror_inbox_rejects_bad_objects_without_unbounded_disk_or_logs` and
  `test_mirror_inbox_pauses_at_local_limits_or_lost_journal` in
  `tests/test_mirror_inbox.py`.
- Ordinary gated read-back, PNG-only asset inclusion, optional receipt metadata,
  no unpublished receipts and no duplicate filing:
  `test_mirror_inbox_readback_obeys_every_publication_gate` in
  `tests/test_mirror_inbox.py`; `testInboxIsConfirmedOnlyByACommittedPublishedPage`
  in `OnyxMirrorTests/InboxTests.swift`. Include excluded notes and a vault
  outside home, and old index/page entries without `inbox_id`.
- Provisioning, no argv/env/files/logs/QR artifacts, optional capability pairing,
  old stored pairings, rotation and revocation:
  `test_mirror_inbox_credentials_stay_in_keychain_and_secret_stdin` and
  `test_mirror_inbox_pairing_and_rotation_preserve_read_only_clients` in
  `tests/test_mirror_inbox.py`; `testOldPairingsRemainReadOnly`,
  `testUploadPairingRoundTripsOnlyInKeychain` and
  `testUploadRotationNeverChangesTheMasterKeyOrReadToken` in
  `OnyxMirrorTests/PairingTests.swift`; `revoking uploads leaves existing reads unchanged`
  in `integrations/mirror-worker/test/inbox.test.js`. Extend the existing
  credential-leak and tracked-private-endpoint tests with synthetic upload canaries.

**Reviewer decisions still to confirm.** Is the primary Notes vault the right
fixed destination? Are 8 MiB per page, 256 MiB/64 pending pages, 30-day remote
retention and the explicit 1 GiB local import budget suitable for actual pages?
Does the operational cost of durable admission fit this small Worker? Those
numbers and admission must be reviewed before implementation, not omitted in
favour of an unbounded upload route. Confirm the deployed Mac credential can
GET as well as list/delete and who performs lifecycle and secret provisioning.

### Inbox v1 build cut (2026-11-09)

Chris approved building without the prose review. One user, one phone, one Mac
that runs around the clock, so v1 builds the contract above with these cuts.
Where this list and the section above disagree, this list wins. Everything not
listed here is built as specified.

- **No Durable Object admission coordinator.** The Worker bounds R2 with the
  8 MiB streaming cap, a bounded `in/` list before accepting a new id (refuse with
  429 at 64 outstanding objects), first-write-wins through R2's conditional put
  (create only if absent; on a lost race compare bytes, 204 when they match, 409
  when they don't), and the 30-day `in/` lifecycle rule. The count check can race.
  Accept that: the upload token is the real gate, and revoking it stops a flood.
  No hourly rate state.
- **No local import budget** (the 1 GiB / 100,000-row limits). Keep only the
  free-space floor: skip importing and leave objects in R2 while either volume
  has less than 1 GiB free.
- **Journal** is one small SQLite or JSON file in the Mac data directory, holding
  filed and rejected ids with their ciphertext hash. A missing journal is a fresh
  start. A corrupt journal pauses imports. Filing order is unchanged: attachments,
  then the Markdown (both exclusive-create), then the journal, then the R2 delete.
  Fsync the files; directory fsyncs are optional.
- **Path safety stays in full**: `lstat` every component from the vault root
  down, refuse symlinks and hard links, exclusive create, never replace.
- **Phone**: there are no drafts. The canvas lives in memory until Save. The
  outbox stores only sealed bytes, with complete file protection and excluded
  from backup. The phone deletes an item after a 201 or 204. It does not wait for
  read-back, and there is no `inbox_id` receipt in the index.
- **Pairing** adds the optional `w` field through the existing pairing display
  modes. Those already carry the master key and the read token, so `w` adds no
  new exposure. No new native QR window.
- **Read-back** is just the ordinary publication of the new `.md` and its PNG.
- **Tests**: keep the invariant names above for what is built. Drop the tests
  for the parts cut here.

### Inbox v2: the phone library, revisions and folders (2026-11-13)

Chris decided the phone keeps every handwritten note in a local library instead of
deleting it after upload. Notes reopen and can be re-inked; each re-save (and each
move to another phone folder) is a new **revision** of the same note. This
supersedes "later changes become a new save, never a revision" above. Where this
section and the ones above disagree, this one wins.

- **Library on the phone.** Drawing, page PNG, thumbnail, title, dates, folder and
  upload state live in the app's Application Support (`ink-library/`), complete
  file protection, excluded from backup (the Mac's vault is the copy). The outbox
  stays transport only: sealed bytes, removed after 201/204. Unpairing removes the
  outbox, not the library; after pairing again, unsent revisions are sealed under
  the new key. Delete is explicit, confirmed, and phone-only.
- **Payload v2** is v1's fields plus `revision` (integer 1–1,000,000) and `folder`
  (the phone folder's name, string, at most 1,020 UTF-8 bytes, `""` for none). Both
  travel only inside the sealed payload. `capture_id` is the note's stable id and
  `created_at` its first capture time. A revision-1 note with no folder is still
  sent as v1, byte-compatible with the build above.
- **Object id per revision.** Revision 1 keeps v1's name, `inbox:<capture_id>`;
  revision n > 1 is `inbox:<capture_id>:<n>`. The Worker is unchanged: each
  revision is a new id, so first-bytes-win still holds per object.
- **Folders on the Mac.** `inbox.sanitize_folder` reduces the name to one ordinary
  folder name: NFC, trimmed, no `/`, `\` or `:`, no control/format/separator
  characters, no leading `.` or `~`, not `Attachments`, at most 255 bytes. Anything
  else files into `Inbox/Handwritten` itself. A folder's notes and their
  `Attachments/<id>/` live together in `Inbox/Handwritten/<folder>/`.
- **Revisions update in place.** The journal gains `notes`, keyed by a hash of the
  destination namespace and the note's revision-1 id, holding only where its note
  went: folder, file name, attachment directory, the SHA-256 of the Markdown the Mac
  wrote, and the revision. A newer revision re-transcribes, then replaces
  `page.png`, `page.drawing` and the note (staged, then renamed over plain,
  singly linked files) while the note is byte-identical to that hash. A changed
  folder then moves the attachment directory and links the note into the new
  folder under the next free name, never over anything. An older or equal revision
  changes nothing. A note edited, moved or removed in the vault is never touched:
  the revision is filed as a new note with its own upload id as its attachment
  directory, and the journal follows that note from then on. `inbox-retext` keeps
  the recorded hash current. Revision notes carry `onyx_revision: <n>` in their
  frontmatter.
- **Legacy.** v1 payloads drain exactly as before, and are recorded as revision 1
  so a later revision of a migrated phone note updates them.
