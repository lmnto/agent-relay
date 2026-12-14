# Vendored frontend libraries (no CDN at runtime)

Pinned, downloaded once from jsDelivr npm, served loopback-only by
`ui_server.py` under `/vendor/`. Update by replacing files + bumping the
versions in this table and re-running `test_ui.py`.

| Library | Version | File | Bytes | License |
|---|---|---|---|---|
| markdown-it | 14.1.0 | `markdown-it.min.js` | 123618 | MIT (`LICENSE-markdown-it.txt`) |
| DOMPurify | 3.2.6 | `purify.min.js` | 22305 | MPL-2.0/Apache-2.0 (`LICENSE-dompurify.txt`) |
| KaTeX | 0.16.22 | `katex.min.js`, `katex.min.css` | 276701 + 23352 | MIT (`LICENSE-katex.txt`) |
| KaTeX fonts | 0.16.22 | `fonts/*.woff2` (20 files) | 259792 total | MIT (KaTeX) |

Total vendored: ~706 KB JS/CSS/fonts + ~30 KB license texts.

Tradeoff: fonts are woff2-only. The `.woff`/`.ttf` alternates in the KaTeX
CSS are not vendored; every current browser accepts woff2, and skipping the
other formats saves ~2x the font weight. No font subsetting beyond that —
the full 20-face woff2 set is only 260 KB.

Rendering pipeline (escape-first, fail closed): math spans are extracted
to placeholders, markdown-it runs with `html: false` (raw HTML escaped),
DOMPurify sanitizes with an allowlist (tables, code, links with
`rel="noopener"` enforced), then KaTeX renders math into the sanitized DOM.
If any library fails to load, the body falls back to plain text rendering.
