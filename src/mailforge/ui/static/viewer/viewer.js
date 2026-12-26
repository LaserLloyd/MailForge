// Runs inside the sandboxed frame. It takes ONE message, from the parent only,
// with a file's bytes, and draws them. No text layer, no links, no scripting,
// and file content only ever becomes pixels or textContent.
const view = document.getElementById('view');
const lib = new URL('./', import.meta.url);
const MAX_PAGES = 200;
const MAX_PIXELS = 16 * 1000 * 1000;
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
  const pending = [];
  let drawing = false;

  async function drawNext() {
    if (drawing) return;
    drawing = true;
    while (pending.length) {
      const holder = pending.shift();
      try {
        const page = await doc.getPage(Number(holder.dataset.page));
        const base = page.getViewport({ scale: 1 });
        let scale = (holder.clientWidth || base.width) * (window.devicePixelRatio || 1) / base.width;
        scale = Math.min(scale, Math.sqrt(MAX_PIXELS / (base.width * base.height)));
        const viewport = page.getViewport({ scale });
        const canvas = document.createElement('canvas');
        canvas.width = Math.max(1, Math.floor(viewport.width));
        canvas.height = Math.max(1, Math.floor(viewport.height));
        holder.style.aspectRatio = `${base.width} / ${base.height}`;
        holder.replaceChildren(canvas);
        await page.render({ canvas, canvasContext: canvas.getContext('2d'), viewport }).promise;
        holder.dataset.drawn = '1';
      } catch (error) {
        holder.textContent = 'This page could not be drawn.';
      }
    }
    drawing = false;
  }

  const seen = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      seen.unobserve(entry.target);
      pending.push(entry.target);
    }
    drawNext();
  }, { rootMargin: '200px' });

  view.replaceChildren();
  for (let number = 1; number <= count; number += 1) {
    const holder = document.createElement('div');
    holder.className = 'page';
    holder.dataset.page = String(number);
    holder.style.aspectRatio = `${first.width} / ${first.height}`;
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
  if (!type) { say('This picture could not be read.'); return; }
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
