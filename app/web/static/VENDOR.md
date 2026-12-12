# Vendored static files

Served from this directory only; no CDN is contacted at runtime
(Content-Security-Policy: `script-src 'self'`).

| File | Package | Version | Source | SRI (sha384) |
|---|---|---|---|---|
| `htmx.min.js` | htmx.org | 2.0.4 | `https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js` (identical on jsDelivr) | `sha384-HGfztofotfshcF7+8n44JQL2oJmowVChPTg48S+jvZoztPfvwD79OC/LTtG6dMp+` |

The SRI hash matches the one published in the htmx 2.0.4 docs and is also the
`integrity` attribute in `templates/page.html`. `tests/unit/test_web_static.py`
recomputes it, so a changed file fails CI.

To upgrade: download the new `dist/htmx.min.js`, verify it against the
upstream published SRI, then update this table, the `integrity` attribute
and `HTMX_SRI` in the test.

```sh
openssl dgst -sha384 -binary htmx.min.js | openssl base64 -A
```

htmx is BSD Zero-Clause licensed (0BSD).
