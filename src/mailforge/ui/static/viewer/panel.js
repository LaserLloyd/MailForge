// On the MailForge page: hand a file's bytes to the sandboxed viewer frame.
// The only thing believed from that frame is "ready", and only from that frame.
window.mfViewer = window.mfViewer || (() => {
  let stop = null;

  function show(frameElementId, url, kind) {
    if (stop) stop();
    let tries = 0;
    const onMessage = async (event) => {
      const frame = document.getElementById('c' + frameElementId);
      if (!frame || event.source !== frame.contentWindow) return;
      if (!event.data || event.data.viewer !== 'ready') return;
      stop();
      let message = { kind: 'error' };
      let transfer = [];
      try {
        const response = await fetch(url, { credentials: 'same-origin' });
        if (response.ok) {
          const bytes = await response.arrayBuffer();
          message = { kind, bytes };
          transfer = [bytes];
        }
      } catch (error) {
        console.warn('preview could not be fetched');
      }
      // The frame has an opaque origin, which has no other address than "*".
      if (frame.contentWindow) frame.contentWindow.postMessage(message, '*', transfer);
    };
    stop = () => { window.removeEventListener('message', onMessage); stop = null; };
    window.addEventListener('message', onMessage);
  }

  function focusClose(tries = 0) {
    const button = document.querySelector('.mf-panel [data-mf-close]');
    if (button) button.focus();
    else if (tries < 20) setTimeout(() => focusClose(tries + 1), 50);
  }

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || document.querySelector('.q-dialog')) return;
    const button = document.querySelector('.mf-panel [data-mf-close]');
    if (button) button.click();
  });

  return { show, focusClose };
})();
