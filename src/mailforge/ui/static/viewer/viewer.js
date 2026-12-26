// Runs inside the sandboxed frame. It takes ONE message, from the parent only,
// with a file's bytes, and draws them. No text layer, no links, no scripting,
// and file content only ever becomes pixels or textContent.
import { imageSize } from './imagesize.js';

const view = document.getElementById('view');
const lib = new URL('./', import.meta.url);
const MAX_PAGES = 200;
// A small hostile file must not be able to take gigabytes of memory.
const MAX_PAGE_PIXELS = 8 * 1000 * 1000;   // one page's canvas
const MAX_ALL_PIXELS = 64 * 1000 * 1000;   // all canvases together
const MAX_SIDE = 16384;                    // the largest canvas side browsers take
const MAX_IMAGE_PIXELS = 50 * 1000 * 1000;
const MAX_CHARS = 500000;

function say(sentence) {
  const line = document.createElement('p');
  line.className = 'note';
  line.textContent = sentence;
  view.replaceChildren(line);
}

async function showPdf(bytes) {
  const pdfjs = await import('./pdfjs/pdf.min.mjs');
  // Sets globalThis.pdfjsWorker, so pdf.js runs here and creates no Worker.
  await import('./pdfjs/pdf.worker.min.mjs');
  let doc;
  try {
    doc = await pdfjs.getDocument({
      data: new Uint8Array(bytes),
      useWasm: false,
      enableXfa: false,
      isEvalSupported: false,
      useSystemFonts: true,
      stopAtErrors: false,
      maxImageSize: 50000000,
      cMapUrl: new URL('pdfjs/cmaps/', lib).href,
      cMapPacked: true,
      wasmUrl: new URL('pdfjs/wasm/', lib).href,
      useWorkerFetch: false,
    }).promise;
  } catch (error) {
    say(error && error.name === 'PasswordException'
      ? 'This PDF is protected by a password. Download it to open it.'
      : 'This PDF could not be read. It may be damaged.');
    return;
  }
  const first = (await doc.getPage(1)).getViewport({ scale: 1 });
  const count = Math.min(doc.numPages, MAX_PAGES);
  // Until a page is known its placeholder takes the first page's shape, within bounds.
  const guess = Math.min(5, Math.max(0.2, first.height / first.width));
  const visible = new Set();
  const drawn = new Map(); // holder -> pixels of its canvas
  const waiting = new Set(); // visible, but over the budget
  const pending = [];
  let used = 0;
  let drawing = false;
  let busyWith = null;

  function free(holder) {
    if (!drawn.has(holder)) return;
    const canvas = holder.querySelector('canvas');
    if (canvas) {
      canvas.width = 0;
      canvas.height = 0;
    }
    holder.replaceChildren(); // the holder keeps its size by its aspect ratio
    used -= drawn.get(holder);
    drawn.delete(holder);
    delete holder.dataset.drawn;
    pending.push(...waiting);
    waiting.clear();
  }

  async function drawNext() {
    if (drawing) return;
    drawing = true;
    while (pending.length) {
      const holder = pending.shift();
      if (!visible.has(holder) || drawn.has(holder)) continue; // only what is in view now
      try {
        const page = await doc.getPage(Number(holder.dataset.page));
        if (!visible.has(holder)) continue;
        const base = page.getViewport({ scale: 1 });
        holder.style.aspectRatio = `${base.width} / ${base.height}`;
        const scale = Math.min(
          (holder.clientWidth || base.width) * (window.devicePixelRatio || 1) / base.width,
          Math.sqrt(MAX_PAGE_PIXELS / (base.width * base.height)),
          MAX_SIDE / base.width, MAX_SIDE / base.height,
        );
        const viewport = page.getViewport({ scale });
        const width = Math.max(1, Math.floor(viewport.width));
        const height = Math.max(1, Math.floor(viewport.height));
        // a broken page size (NaN) would switch the budget off for good
        if (!Number.isFinite(width * height)) throw new Error('page size');
        if (used + width * height > MAX_ALL_PIXELS) {
          waiting.add(holder);
          continue;
        }
        const canvas = document.createElement('canvas');
        canvas.width = width;
        canvas.height = height;
        used += width * height;
        drawn.set(holder, width * height);
        busyWith = holder;
        holder.replaceChildren(canvas);
        await page.render({ canvas, canvasContext: canvas.getContext('2d'), viewport }).promise;
        holder.dataset.drawn = '1';
        page.cleanup();
      } catch (error) {
        free(holder);
        visible.delete(holder);
        seen.unobserve(holder);
        holder.textContent = 'This page could not be drawn.';
      }
      busyWith = null;
      if (!visible.has(holder)) free(holder); // it left the view while it was drawn
    }
    drawing = false;
  }

  const seen = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      const holder = entry.target;
      if (entry.isIntersecting) {
        visible.add(holder);
        pending.push(holder);
      } else {
        visible.delete(holder);
        waiting.delete(holder);
        if (holder !== busyWith) free(holder);
      }
    }
    drawNext();
  }, { rootMargin: '200px' });

  view.replaceChildren();
  for (let number = 1; number <= count; number += 1) {
    const holder = document.createElement('div');
    holder.className = 'page';
    holder.dataset.page = String(number);
    holder.style.aspectRatio = `1 / ${guess}`;
    view.appendChild(holder);
    seen.observe(holder);
  }
  if (doc.numPages > count) {
    const more = document.createElement('p');
    more.className = 'note';
    more.textContent = `Only the first ${count} pages are shown. Download the file for the rest.`;
    view.appendChild(more);
  }
}

function imageType(head) {
  if (head[0] === 0x89 && head[1] === 0x50) return 'image/png';
  if (head[0] === 0xff && head[1] === 0xd8) return 'image/jpeg';
  if (head[0] === 0x47 && head[1] === 0x49) return 'image/gif';
  if (head[0] === 0x52 && head[8] === 0x57) return 'image/webp';
  return '';
}

function showImage(bytes) {
  const type = imageType(new Uint8Array(bytes, 0, Math.min(16, bytes.byteLength)));
  const size = type && imageSize(new Uint8Array(bytes));
  if (!size) { say('This picture could not be read.'); return; }
  if (size[0] * size[1] > MAX_IMAGE_PIXELS) {
    say('This picture is too large to show here (more than 50 megapixels). Download it to open it.');
    return;
  }
  const image = document.createElement('img');
  image.alt = '';
  image.onerror = () => say('This picture could not be read.');
  image.src = URL.createObjectURL(new Blob([bytes], { type }));
  view.replaceChildren(image);
}

function showText(bytes) {
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch (error) {
    text = new TextDecoder('shift_jis').decode(bytes);
  }
  const block = document.createElement('pre');
  block.textContent = text.slice(0, MAX_CHARS);
  view.replaceChildren(block);
}

let timer = null;

async function onMessage(event) {
  if (event.source !== window.parent) return;
  window.removeEventListener('message', onMessage);
  clearInterval(timer);
  const { kind, bytes } = event.data || {};
  try {
    if (kind === 'pdf' && bytes) await showPdf(bytes);
    else if (kind === 'image' && bytes) showImage(bytes);
    else if (kind === 'text' && bytes) showText(bytes);
    else say('This file could not be loaded. Close the preview and open it again.');
  } catch (error) {
    say('This file could not be shown. Download it to open it.');
  }
}

say('Loading…');
window.addEventListener('message', onMessage);
// "ready" is repeated because the page may start to listen after this script ran.
let tries = 0;
const ready = () => window.parent.postMessage({ viewer: 'ready' }, '*');
timer = setInterval(() => {
  tries += 1;
  if (tries > 150) clearInterval(timer);
  else ready();
}, 200);
ready();
