// The size of a PNG, JPEG, GIF or WebP, read from its header so that a picture
// too large to decode is never handed to the decoder. [width, height] or null.
export function imageSize(b) {
  const be16 = (i) => (b[i] << 8) | b[i + 1];
  const le16 = (i) => b[i] | (b[i + 1] << 8);
  const le24 = (i) => le16(i) | (b[i + 2] << 16);
  const size = (w, h) => (w > 0 && h > 0 ? [w, h] : null);
  const tag = (i) => String.fromCharCode(b[i], b[i + 1], b[i + 2], b[i + 3]);

  if (b[0] === 0x89 && tag(1).startsWith('PNG') && tag(12) === 'IHDR') {
    return size(be16(16) * 65536 + be16(18), be16(20) * 65536 + be16(22));
  }
  if (tag(0) === 'GIF8') {
    let w = le16(6);
    let h = le16(8);
    // A first frame may reach past the screen size, and browsers then grow to it.
    let i = 13 + (b[10] & 0x80 ? 3 << ((b[10] & 7) + 1) : 0);
    while (b[i] === 0x21) {
      i += 2;
      while (b[i]) i += b[i] + 1;
      i += 1;
    }
    if (b[i] === 0x2c) {
      w = Math.max(w, le16(i + 1) + le16(i + 5));
      h = Math.max(h, le16(i + 3) + le16(i + 7));
    }
    return size(w, h);
  }
  if (tag(0) === 'RIFF' && tag(8) === 'WEBP') {
    if (tag(12) === 'VP8X') return size(le24(24) + 1, le24(27) + 1);
    if (tag(12) === 'VP8 ') return size(le16(26) & 0x3fff, le16(28) & 0x3fff);
    if (tag(12) === 'VP8L') {
      const bits = (le16(21) | (le16(23) << 16)) >>> 0;
      return size((bits & 0x3fff) + 1, ((bits >>> 14) & 0x3fff) + 1);
    }
    return null;
  }
  if (b[0] === 0xff && b[1] === 0xd8) {
    let i = 2;
    while (i + 9 < b.length) {
      if (b[i] !== 0xff) { i += 1; continue; }
      const marker = b[i + 1];
      if (marker === 0xff) { i += 1; continue; }
      if (marker === 0x01 || (marker >= 0xd0 && marker <= 0xd9) || marker === 0) { i += 2; continue; }
      if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
        return size(be16(i + 7), be16(i + 5));
      }
      i += 2 + be16(i + 2);
    }
  }
  return null;
}
