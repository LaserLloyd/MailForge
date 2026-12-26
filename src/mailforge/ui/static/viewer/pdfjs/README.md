# pdf.js 6.5.438, unchanged except for the removed source-map lines

Source: the `pdfjs-dist` package of that version on npm (Mozilla, Apache-2.0, `LICENSE`). Used only inside the
sandboxed file viewer (`ui/file_viewer.py`), never on a MailForge page itself.

- `pdf.min.mjs`, `pdf.worker.min.mjs`: from `legacy/build/`.
- `cmaps/`: character maps for PDFs in Japanese, Chinese and Korean without embedded fonts (Adobe, BSD-3-Clause,
  `cmaps/LICENSE`).
- `wasm/`: the plain JavaScript decoders for JBIG2 (PDFium, BSD-3-Clause / Apache-2.0) and JPEG 2000 (OpenJPEG,
  BSD-2-Clause); licences beside them. No WebAssembly is shipped or allowed.
- Left out on purpose: the PDF scripting engine, the web viewer, WebAssembly and the bundled fonts.

To update: copy the same files from a newer version, remove the source-map lines, write `SHA256SUMS` again and change the
version here and in `THIRD_PARTY_NOTICES.md`.
