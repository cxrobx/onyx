# Links from a session to Onyx on iPhone

The personal iOS companion can open an artifact from an HTTPS link in T3 Code.
The link contains the mirror's opaque page id. It carries no file path, title,
content, token or key; the paired phone resolves it against its own index.

After filing a page in Artifacts, generate the handoff link with:

```bash
~/Projects/ask-widget/scripts/phone-link --publish 'Artifacts/Project/guide.html'
```

Use the exact **mirror path**, including `Artifacts/`. A guide folder with an
`index.html` may be indexed at the folder's path instead of the index file.
`--publish` uses the existing mirror include/exclude gates and publishes before
returning. Progress goes to stderr; stdout is one URL. Without `--publish`, the
command uses the last published encrypted index. An unpublished page is refused.
Return that URL as a normal Markdown link labelled **Open in Onyx** in the session.
The equivalent CLI is `onyx mirror link [--publish] <mirror path>`.

On iPhone, a cached page opens immediately, including offline. A missing page
gets one sync attempt before an explanation. An unpaired app retains the pending
link until pairing succeeds. The URL never changes which server the phone trusts.

## Deployment

The mirror Worker serves two optional public metadata routes when `LINK_APP_ID`
is configured as the signed iOS app's application identifier (team prefix plus
bundle id):

- `GET/HEAD /.well-known/apple-app-site-association`: associates `/open/*` with the app.
- `GET/HEAD /open/<64 lowercase hex>`: a generic fallback with an `onyx://artifact/…`
  button and an automatic app-open attempt. It returns the same page for every
  well-formed id and never reads the bucket or reveals whether an artifact exists.

No other object or inbox permissions change. The fallback has no external
resources, no referrer, no indexing, and no caching. Do not put an artifact's
content or credentials in either public route. With `LINK_APP_ID` absent these
routes return 404, as before.

In the private iOS checkout, run `scripts/configure-links.py`, then
`xcodegen generate`. This reads only the existing mirror host and writes it to
an ignored xcconfig. The entitlements and Info.plist use that build setting;
no private endpoint is tracked in this public repo. Deploy the Worker before
installing the app, then verify Apple's association cache and the signed app's
associated-domains entitlement. Run `OnyxMirrorUITests` for actual URL-to-reader
navigation. A simulator test against the live host uses synthetic content only.

## Current limits

This release targets the iOS companion. Desktop scheme handling is separate.
Mirror ids are derived from mirror paths and the pairing key: links survive
content updates, but a rename, move or key rotation needs a new link. A link
never opts a page into publishing. Pages outside the mirror stay on the Mac.
Apple and the source app control universal-link dispatch; the fallback may ask
for an additional **Open** tap when direct app dispatch is unavailable.
