// Drop files anywhere on an editor card: they go to that card's uploader.
window.mfDrop = window.mfDrop || (() => {
  const hasFiles = (event) => Array.from(event.dataTransfer?.types || []).includes('Files');

  function uploader(card) {
    const element = window.getElement(Number(card.dataset.mfUploader));
    return element && element.$refs ? element.$refs.qRef : null;
  }

  function wire(card) {
    let depth = 0;
    const clear = () => { depth = 0; card.classList.remove('mf-dropping'); };
    const taken = (event) => {
      if (!hasFiles(event) || !uploader(card)) return false;
      event.preventDefault();
      event.stopPropagation(); // or the uploader would take the same files again
      return true;
    };
    card.addEventListener('dragenter', (event) => {
      if (!taken(event)) return;
      depth += 1;
      card.classList.add('mf-dropping');
    }, true);
    card.addEventListener('dragover', taken, true);
    card.addEventListener('dragleave', (event) => {
      if (!hasFiles(event)) return;
      depth -= 1;
      if (depth <= 0) clear();
    }, true);
    card.addEventListener('drop', (event) => {
      if (!taken(event)) return;
      clear();
      uploader(card).addFiles(event.dataTransfer.files);
    }, true);
  }

  function attach(blockId, uploaderId, tries = 0) {
    const block = document.getElementById('c' + blockId);
    const card = block && block.closest('.q-card, .mf-editor');
    if (!card) {
      if (tries < 40) setTimeout(() => attach(blockId, uploaderId, tries + 1), 50);
      return;
    }
    const wired = card.dataset.mfUploader !== undefined;
    card.dataset.mfUploader = String(uploaderId);
    if (!wired) wire(card);
  }

  return { attach };
})();
