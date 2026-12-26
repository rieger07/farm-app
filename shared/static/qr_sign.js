/* Shared Printable QR Code Sign generator (uses window.qrcode from qrcode.min.js).
 * Auto-initializes any [data-qr-sign] container with:
 *   data-qr-url, data-qr-title, data-qr-subtitle, data-qr-filename
 */
(function (root) {
  'use strict';

  const CANVAS_W = 900;
  const CANVAS_H = 1120;
  const SVG_NS = 'http://www.w3.org/2000/svg';

  function getQrFactory() {
    if (typeof root.qrcode === 'function') return root.qrcode;
    if (typeof root.QRCode === 'function') return root.QRCode;
    return null;
  }

  function createQrModel(url) {
    const factory = getQrFactory();
    if (!factory || !url) return null;
    try {
      const qr = factory(0, 'M');
      qr.addData(String(url));
      qr.make();
      return qr;
    } catch (_) {
      return null;
    }
  }

  function sanitizeFilename(raw) {
    const cleaned = String(raw || 'qr-sign')
      .trim()
      .toLowerCase()
      .replace(/\.png$/i, '')
      .replace(/[^a-z0-9._-]+/g, '-')
      .replace(/^-+|-+$/g, '');
    return (cleaned || 'qr-sign') + '.png';
  }

  function formatDisplayUrl(url) {
    return String(url || '').replace(/^https?:\/\//i, '');
  }

  function buildQrSvgElement(qr, marginModules) {
    const count = qr.getModuleCount();
    const margin = marginModules == null ? 2 : marginModules;
    const total = count + margin * 2;
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${total} ${total}`);
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', 'QR code');
    svg.setAttribute('shape-rendering', 'crispEdges');

    const bg = document.createElementNS(SVG_NS, 'rect');
    bg.setAttribute('x', '0');
    bg.setAttribute('y', '0');
    bg.setAttribute('width', String(total));
    bg.setAttribute('height', String(total));
    bg.setAttribute('fill', '#ffffff');
    svg.appendChild(bg);

    const parts = [];
    for (let r = 0; r < count; r++) {
      for (let c = 0; c < count; c++) {
        if (qr.isDark(r, c)) {
          parts.push(`M${c + margin},${r + margin}h1v1h-1z`);
        }
      }
    }
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', parts.join(''));
    path.setAttribute('fill', '#1f3a2d');
    svg.appendChild(path);
    return svg;
  }

  function drawQrToContext(ctx, qr, x, y, boxSize, fgColor) {
    const count = qr.getModuleCount();
    const quiet = 2;
    const totalModules = count + quiet * 2;
    const cell = Math.max(1, Math.floor(boxSize / totalModules));
    const drawnSize = cell * totalModules;
    const offsetX = Math.round(x + (boxSize - drawnSize) / 2);
    const offsetY = Math.round(y + (boxSize - drawnSize) / 2);

    ctx.fillStyle = '#ffffff';
    ctx.fillRect(offsetX, offsetY, drawnSize, drawnSize);

    ctx.fillStyle = fgColor || '#1f3a2d';
    for (let r = 0; r < count; r++) {
      for (let c = 0; c < count; c++) {
        if (qr.isDark(r, c)) {
          ctx.fillRect(
            offsetX + (c + quiet) * cell,
            offsetY + (r + quiet) * cell,
            cell,
            cell
          );
        }
      }
    }
  }

  function buildQrDataUrl(qr, sizePx) {
    const size = sizePx || 640;
    const canvas = document.createElement('canvas');
    canvas.width = size;
    canvas.height = size;
    const ctx = canvas.getContext('2d');
    if (!ctx) return '';
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, size, size);
    drawQrToContext(ctx, qr, 0, 0, size, '#111111');
    return canvas.toDataURL('image/png');
  }

  function wrapLines(ctx, text, maxWidth, maxLines) {
    const clean = String(text || '').trim();
    if (!clean) return [];
    const words = clean.split(/\s+/);
    const lines = [];
    let current = '';

    for (let i = 0; i < words.length; i++) {
      const word = words[i];
      const candidate = current ? current + ' ' + word : word;
      if (ctx.measureText(candidate).width <= maxWidth) {
        current = candidate;
      } else if (!current) {
        // Single long token (e.g. URL) — split by character
        let chunk = '';
        for (let k = 0; k < word.length; k++) {
          const next = chunk + word[k];
          if (ctx.measureText(next).width > maxWidth && chunk) {
            lines.push(chunk);
            chunk = word[k];
            if (lines.length >= maxLines) break;
          } else {
            chunk = next;
          }
        }
        current = lines.length < maxLines ? chunk : '';
      } else {
        lines.push(current);
        current = word;
      }
      if (lines.length >= maxLines) {
        current = '';
        break;
      }
    }
    if (current && lines.length < maxLines) {
      lines.push(current);
    }
    if (lines.length === maxLines && words.length > 0) {
      const lastIdx = lines.length - 1;
      let last = lines[lastIdx];
      while (ctx.measureText(last).width > maxWidth && last.length > 4) {
        last = last.slice(0, -2) + '…';
      }
      lines[lastIdx] = last;
    }
    return lines;
  }

  function drawRoundedRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + w - r, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + r);
    ctx.lineTo(x + w, y + h - r);
    ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    ctx.lineTo(x + r, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - r);
    ctx.lineTo(x, y + r);
    ctx.quadraticCurveTo(x, y, x + r, y);
    ctx.closePath();
  }

  function buildSignCanvas(opts) {
    const qr = opts.qr || createQrModel(opts.url);
    if (!qr) return null;

    const canvas = document.createElement('canvas');
    canvas.width = CANVAS_W;
    canvas.height = CANVAS_H;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;

    const title = String(opts.title || '').trim() || 'Scan QR Code';
    const subtitle = String(opts.subtitle || '').trim();
    const displayUrl = formatDisplayUrl(opts.url);

    // Outer white print background
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, CANVAS_W, CANVAS_H);

    // Subtle card border
    const pad = 44;
    drawRoundedRect(ctx, pad, pad, CANVAS_W - pad * 2, CANVAS_H - pad * 2, 28);
    ctx.fillStyle = '#ffffff';
    ctx.fill();
    ctx.lineWidth = 4;
    ctx.strokeStyle = '#dcd8ca';
    ctx.stroke();

    // Accent bar at top of card
    ctx.save();
    drawRoundedRect(ctx, pad, pad, CANVAS_W - pad * 2, CANVAS_H - pad * 2, 28);
    ctx.clip();
    ctx.fillStyle = '#2d5a43';
    ctx.fillRect(pad, pad, CANVAS_W - pad * 2, 20);
    ctx.restore();

    const maxTextW = CANVAS_W - pad * 2 - 96;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';

    // Title
    let titleFontSize = 52;
    ctx.font = `700 ${titleFontSize}px Georgia, "Times New Roman", serif`;
    if (ctx.measureText(title).width > maxTextW * 1.6) {
      titleFontSize = 42;
      ctx.font = `700 ${titleFontSize}px Georgia, "Times New Roman", serif`;
    }
    const titleLines = wrapLines(ctx, title, maxTextW, 2);
    ctx.fillStyle = '#1f3a2d';
    let yCursor = pad + 64;
    const titleLineH = Math.round(titleFontSize * 1.18);
    titleLines.forEach(line => {
      ctx.fillText(line, CANVAS_W / 2, yCursor);
      yCursor += titleLineH;
    });

    // Subtitle
    if (subtitle) {
      yCursor += 10;
      ctx.font = '500 28px -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif';
      ctx.fillStyle = '#5a6b60';
      const subLines = wrapLines(ctx, subtitle, maxTextW, 2);
      subLines.forEach(line => {
        ctx.fillText(line, CANVAS_W / 2, yCursor);
        yCursor += 36;
      });
    }

    // Crisp QR frame
    const qrBoxSize = 580;
    const qrFramePad = 24;
    const qrFrameSize = qrBoxSize + qrFramePad * 2;
    const qrFrameX = Math.round((CANVAS_W - qrFrameSize) / 2);
    const qrFrameY = Math.max(yCursor + 34, 270);

    drawRoundedRect(ctx, qrFrameX, qrFrameY, qrFrameSize, qrFrameSize, 22);
    ctx.fillStyle = '#ffffff';
    ctx.fill();
    ctx.lineWidth = 3;
    ctx.strokeStyle = '#ebe8dd';
    ctx.stroke();

    drawQrToContext(
      ctx,
      qr,
      qrFrameX + qrFramePad,
      qrFrameY + qrFramePad,
      qrBoxSize,
      '#111111'
    );

    // Human-readable URL below QR
    const urlY = qrFrameY + qrFrameSize + 36;
    ctx.font = '600 26px -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif';
    ctx.fillStyle = '#2d5a43';
    const urlLines = wrapLines(ctx, displayUrl, maxTextW, 2);
    urlLines.forEach((line, idx) => {
      ctx.fillText(line, CANVAS_W / 2, urlY + idx * 34);
    });

    return canvas;
  }

  function downloadPng(opts) {
    const canvas = buildSignCanvas(opts);
    if (!canvas) return false;
    const filename = sanitizeFilename(opts.filename);

    function triggerDownload(href, revokeAfter) {
      const link = document.createElement('a');
      link.href = href;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      if (revokeAfter) {
        setTimeout(() => URL.revokeObjectURL(href), 2000);
      }
    }

    if (canvas.toBlob) {
      canvas.toBlob(blob => {
        if (!blob) {
          triggerDownload(canvas.toDataURL('image/png'), false);
          return;
        }
        const objUrl = URL.createObjectURL(blob);
        triggerDownload(objUrl, true);
      }, 'image/png');
    } else {
      triggerDownload(canvas.toDataURL('image/png'), false);
    }
    return true;
  }

  function openPrintSign(opts) {
    const qr = opts.qr || createQrModel(opts.url);
    if (!qr) return false;
    const qrDataUrl = buildQrDataUrl(qr, 680);
    if (!qrDataUrl) return false;

    const win = root.open('', '_blank', 'width=760,height=960');
    if (!win) return false;
    try {
      win.opener = null;
    } catch (_) {
      // Ignore if read-only in this browser
    }

    const doc = win.document;
    doc.open();
    doc.close();
    doc.title = (opts.title ? String(opts.title) + ' — QR Sign' : 'Printable QR Sign');

    const metaCharset = doc.createElement('meta');
    metaCharset.setAttribute('charset', 'utf-8');
    doc.head.appendChild(metaCharset);

    const style = doc.createElement('style');
    style.textContent = [
      '@page { size: auto; margin: 16mm; }',
      '* { box-sizing: border-box; }',
      'body { margin: 0; padding: 24px; background: #fff; color: #1f3a2d; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; display: flex; align-items: center; justify-content: center; min-height: 100vh; }',
      '.sign { width: 100%; max-width: 620px; border: 2px solid #dcd8ca; border-top: 12px solid #2d5a43; border-radius: 18px; padding: 40px 36px; text-align: center; background: #fff; }',
      '.sign h1 { margin: 0 0 10px; font: 700 36px/1.15 Georgia, "Times New Roman", serif; color: #1f3a2d; }',
      '.sign .sub { margin: 0 0 28px; font-size: 18px; line-height: 1.4; color: #5a6b60; }',
      '.sign .qr-wrap { display: inline-block; padding: 16px; border: 1.5px solid #ebe8dd; border-radius: 14px; background: #fff; margin-bottom: 24px; }',
      '.sign img { display: block; width: 360px; max-width: 100%; height: auto; image-rendering: pixelated; }',
      '.sign .url { margin: 0; font-size: 18px; font-weight: 600; color: #2d5a43; word-break: break-all; }',
      '@media print { body { padding: 0; min-height: auto; } .sign { border-color: #ccc; } }',
    ].join('\n');
    doc.head.appendChild(style);

    const card = doc.createElement('main');
    card.className = 'sign';

    const h1 = doc.createElement('h1');
    h1.textContent = String(opts.title || 'Scan QR Code');
    card.appendChild(h1);

    if (opts.subtitle) {
      const sub = doc.createElement('p');
      sub.className = 'sub';
      sub.textContent = String(opts.subtitle);
      card.appendChild(sub);
    }

    const qrWrap = doc.createElement('div');
    qrWrap.className = 'qr-wrap';
    const img = doc.createElement('img');
    img.alt = 'QR code for ' + String(opts.title || opts.url || '');
    img.src = qrDataUrl;
    qrWrap.appendChild(img);
    card.appendChild(qrWrap);

    const urlP = doc.createElement('p');
    urlP.className = 'url';
    urlP.textContent = formatDisplayUrl(opts.url);
    card.appendChild(urlP);

    doc.body.appendChild(card);

    let printed = false;
    function triggerPrint() {
      if (printed) return;
      printed = true;
      try {
        win.focus();
        win.print();
      } catch (_) {}
    }

    if (img.complete) {
      setTimeout(triggerPrint, 60);
    } else {
      img.addEventListener('load', () => setTimeout(triggerPrint, 60));
      setTimeout(triggerPrint, 500);
    }
    return true;
  }

  function initContainer(el) {
    if (!el || el.dataset.qrSignReady === '1') return;
    const url = (el.dataset.qrUrl || '').trim();
    const title = (el.dataset.qrTitle || '').trim() || 'Scan QR Code';
    const subtitle = (el.dataset.qrSubtitle || '').trim();
    const filename = (el.dataset.qrFilename || '').trim() || 'qr-sign';

    el.textContent = '';
    if (!url) {
      const note = document.createElement('small');
      note.className = 'muted';
      note.textContent = 'Save a public URL slug to generate a printable QR sign.';
      el.appendChild(note);
      return;
    }

    const qr = createQrModel(url);
    if (!qr) {
      const note = document.createElement('small');
      note.className = 'muted';
      note.textContent = 'QR code generator unavailable.';
      el.appendChild(note);
      return;
    }

    el.dataset.qrSignReady = '1';

    const previewWrap = document.createElement('div');
    previewWrap.className = 'qr-sign-preview';
    previewWrap.appendChild(buildQrSvgElement(qr, 2));

    const metaWrap = document.createElement('div');
    metaWrap.className = 'qr-sign-meta';

    const titleEl = document.createElement('b');
    titleEl.className = 'qr-sign-title';
    titleEl.textContent = title;
    metaWrap.appendChild(titleEl);

    if (subtitle) {
      const subEl = document.createElement('small');
      subEl.className = 'muted';
      subEl.textContent = subtitle;
      metaWrap.appendChild(subEl);
    }

    const urlEl = document.createElement('code');
    urlEl.className = 'qr-sign-url';
    urlEl.textContent = formatDisplayUrl(url);
    metaWrap.appendChild(urlEl);

    const actions = document.createElement('div');
    actions.className = 'qr-sign-actions';

    const dlBtn = document.createElement('button');
    dlBtn.type = 'button';
    dlBtn.className = 'btn sm primary';
    dlBtn.textContent = 'Download PNG';
    dlBtn.addEventListener('click', () => {
      downloadPng({ qr, url, title, subtitle, filename });
    });

    const printBtn = document.createElement('button');
    printBtn.type = 'button';
    printBtn.className = 'btn sm';
    printBtn.textContent = 'Print Sign';

    const msgEl = document.createElement('small');
    msgEl.className = 'muted';
    msgEl.hidden = true;

    printBtn.addEventListener('click', () => {
      msgEl.hidden = true;
      const ok = openPrintSign({ qr, url, title, subtitle });
      if (!ok) {
        msgEl.textContent = 'Pop-up blocked — use Download PNG to print your sign.';
        msgEl.hidden = false;
      }
    });

    actions.append(dlBtn, printBtn);
    metaWrap.append(actions, msgEl);
    el.append(previewWrap, metaWrap);
  }

  function initAll() {
    document.querySelectorAll('[data-qr-sign]').forEach(initContainer);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initAll);
  } else {
    initAll();
  }

  root.QRSign = {
    initContainer,
    initAll,
    buildSignCanvas,
    downloadPng,
    openPrintSign,
  };
})(window);
