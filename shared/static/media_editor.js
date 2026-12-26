/* Shared Media Editor: client-side image compression, crop/rotate/focal-point modal, and dropzone picker.
 * Reusable across /inventory and /website (loaded via /shared-static/media_editor.js).
 */
(function (global) {
  'use strict';

  const HARD_MAX_BYTES = 1900 * 1024; // Strictly under 1.9 MB / 2 MB cap
  const QUALITY_STEPS = [0.86, 0.76, 0.66, 0.56];
  const DOWNSCALE_FACTOR = 0.85;
  const MAX_DOWNSCALE_STEPS = 8;
  const MIN_DOWNSCALE_EDGE = 64;
  const MIN_CROP_FRAC = 0.1;

  const SLOT_SPECS = {
    sku: {
      maxEdge: 1200,
      targetBytes: 350 * 1024,
      maxBytes: 1024 * 1024,
      preserveAlpha: false,
      defaultFit: 'cover',
      defaultAspect: '1:1',
      aspects: ['free', '1:1', '4:3', '16:9'],
      label: 'Product photo',
    },
    hero: {
      maxEdge: 1920,
      targetBytes: 800 * 1024,
      maxBytes: HARD_MAX_BYTES,
      preserveAlpha: false,
      defaultFit: 'cover',
      defaultAspect: '16:9',
      aspects: ['free', '16:9', '4:3', '1:1'],
      label: 'Hero banner',
    },
    gallery: {
      maxEdge: 1600,
      targetBytes: 600 * 1024,
      maxBytes: 1536 * 1024,
      preserveAlpha: false,
      defaultFit: 'cover',
      defaultAspect: '4:3',
      aspects: ['free', '4:3', '16:9', '1:1'],
      label: 'Gallery photo',
    },
    logo: {
      maxEdge: 512,
      targetBytes: 250 * 1024,
      maxBytes: 1024 * 1024,
      preserveAlpha: true,
      defaultFit: 'contain',
      defaultAspect: '1:1',
      aspects: ['free', '1:1', '4:3'],
      label: 'Farm logo',
    },
  };

  const ASPECT_RATIOS = {
    free: null,
    '1:1': 1,
    '4:3': 4 / 3,
    '16:9': 16 / 9,
  };

  const ASPECT_LABELS = {
    free: 'Free',
    '1:1': '1:1',
    '4:3': '4:3',
    '16:9': '16:9',
  };

  const PREVIEW_PRESETS = {
    sku: [
      { label: '1:1 Thumb', cls: 'me-prev-sku-sq' },
      { label: '4:3 Card', cls: 'me-prev-sku-card' },
    ],
    hero: [
      { label: 'Desktop Banner', cls: 'me-prev-hero-desk' },
      { label: 'Mobile 220px Strip', cls: 'me-prev-hero-mob' },
    ],
    gallery: [
      { label: '4:3 Tile', cls: 'me-prev-gal-card' },
      { label: '1:1 Square', cls: 'me-prev-gal-sq' },
    ],
    logo: [
      { label: '34px Header', cls: 'me-prev-logo-sm' },
      { label: '64px Badge', cls: 'me-prev-logo-lg' },
    ],
  };

  let _webpSupportPromise = null;

  function supportsWebpEncode() {
    if (_webpSupportPromise) return _webpSupportPromise;
    _webpSupportPromise = new Promise(resolve => {
      try {
        const c = document.createElement('canvas');
        c.width = 2;
        c.height = 2;
        const ctx = c.getContext('2d');
        if (!ctx || !c.toBlob) {
          resolve(false);
          return;
        }
        ctx.fillStyle = '#2d5a43';
        ctx.fillRect(0, 0, 2, 2);
        c.toBlob(blob => {
          resolve(Boolean(blob && blob.type === 'image/webp' && blob.size > 0));
        }, 'image/webp', 0.8);
      } catch (_) {
        resolve(false);
      }
    });
    return _webpSupportPromise;
  }

  function getSlotSpec(slot) {
    const key = String(slot || 'sku').trim().toLowerCase();
    return SLOT_SPECS[key] || SLOT_SPECS.sku;
  }

  function clamp(val, min, max) {
    const n = Number(val);
    if (!Number.isFinite(n)) return min;
    return Math.min(max, Math.max(min, n));
  }

  function clampFocal(val, fallback) {
    const d = fallback === undefined ? 50 : fallback;
    if (val === null || val === undefined || val === '') return d;
    const n = Number(val);
    if (!Number.isFinite(n)) return d;
    return Math.round(Math.min(100, Math.max(0, n)) * 10) / 10;
  }

  function normalizeFitMode(val, fallback) {
    const d = fallback === 'contain' ? 'contain' : 'cover';
    const s = String(val || '').trim().toLowerCase();
    return (s === 'cover' || s === 'contain') ? s : d;
  }

  function formatBytes(bytes) {
    const n = Math.max(0, Number(bytes) || 0);
    if (n >= 1024 * 1024) {
      return (n / (1024 * 1024)).toFixed(1).replace(/\.0$/, '') + ' MB';
    }
    return Math.max(1, Math.round(n / 1024)) + ' KB';
  }

  function mimeShortLabel(mime) {
    if (mime === 'image/webp') return 'WebP';
    if (mime === 'image/png') return 'PNG';
    return 'JPEG';
  }

  function mimeExtension(mime) {
    if (mime === 'image/webp') return '.webp';
    if (mime === 'image/png') return '.png';
    return '.jpg';
  }

  function isHeicFile(file) {
    if (!file) return false;
    const name = String(file.name || '').toLowerCase();
    const type = String(file.type || '').toLowerCase();
    return (
      /\.(heic|heif)$/i.test(name) ||
      type === 'image/heic' ||
      type === 'image/heif' ||
      type === 'image/heic-sequence' ||
      type === 'image/heif-sequence'
    );
  }

  function isForbiddenOrNonImage(file) {
    if (!file) return 'No file selected.';
    const name = String(file.name || '').toLowerCase();
    const type = String(file.type || '').toLowerCase();
    if (type === 'image/svg+xml' || /\.svg$/i.test(name)) {
      return 'SVG files are not supported. Please choose a JPEG, PNG, or WebP photo.';
    }
    if (isHeicFile(file)) {
      return null; // Let decode try (Safari supports HEIC); provide explicit HEIC error if decode fails.
    }
    const knownImageExt = /\.(jpe?g|png|webp|gif|bmp|avif)$/i.test(name);
    if (type && !type.startsWith('image/')) {
      return 'Unsupported file type. Please choose a JPEG, PNG, or WebP image.';
    }
    if (!type && !knownImageExt) {
      return 'Unsupported file type. Please choose a JPEG, PNG, or WebP image.';
    }
    return null;
  }

  function loadImageViaElement(url) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => {
        const w = img.naturalWidth || img.width;
        const h = img.naturalHeight || img.height;
        if (!w || !h) {
          reject(new Error('Image has invalid dimensions.'));
          return;
        }
        resolve({ drawable: img, width: w, height: h, close: function () {} });
      };
      img.onerror = () => reject(new Error('Could not decode image.'));
      img.src = url;
    });
  }

  async function decodeImageFile(file) {
    const validationErr = isForbiddenOrNonImage(file);
    if (validationErr) {
      throw new Error(validationErr);
    }

    if (typeof global.createImageBitmap === 'function') {
      try {
        let bmp;
        try {
          bmp = await global.createImageBitmap(file, { imageOrientation: 'from-image' });
        } catch (_) {
          bmp = await global.createImageBitmap(file);
        }
        if (bmp && bmp.width > 0 && bmp.height > 0) {
          return {
            drawable: bmp,
            width: bmp.width,
            height: bmp.height,
            close: function () {
              try { bmp.close(); } catch (_) {}
            },
          };
        }
      } catch (_) {
        // Fallback to <img> decode below
      }
    }

    const objUrl = URL.createObjectURL(file);
    try {
      const loaded = await loadImageViaElement(objUrl);
      return {
        drawable: loaded.drawable,
        width: loaded.width,
        height: loaded.height,
        close: function () {
          URL.revokeObjectURL(objUrl);
        },
      };
    } catch (_) {
      URL.revokeObjectURL(objUrl);
      if (isHeicFile(file)) {
        throw new Error(
          'This browser cannot decode HEIC/HEIF photos directly. Convert to JPEG/PNG/WebP or enable "Most Compatible" in iPhone Camera settings.'
        );
      }
      throw new Error('Could not read this image file. Please choose a valid JPEG, PNG, or WebP photo.');
    }
  }

  function canvasToBlob(canvas, mime, quality) {
    return new Promise((resolve, reject) => {
      if (!canvas.toBlob) {
        reject(new Error('Canvas export is not supported in this browser.'));
        return;
      }
      canvas.toBlob(
        blob => {
          if (!blob) reject(new Error('Could not encode compressed image.'));
          else resolve(blob);
        },
        mime,
        mime === 'image/png' ? undefined : quality
      );
    });
  }

  function drawCroppedRotated(source, rotDeg, crop, outW, outH, preserveAlpha) {
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(outW));
    canvas.height = Math.max(1, Math.round(outH));
    const ctx = canvas.getContext('2d');
    if (!ctx) throw new Error('Canvas 2D context unavailable.');

    if (preserveAlpha) {
      ctx.clearRect(0, 0, canvas.width, canvas.height);
    } else {
      // Fill solid white background before drawing so transparent PNGs never turn black.
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
    }

    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';

    const rot = ((rotDeg % 360) + 360) % 360;
    const origW = source.width;
    const origH = source.height;
    const rotW = (rot === 90 || rot === 270) ? origH : origW;
    const rotH = (rot === 90 || rot === 270) ? origW : origH;
    const cw = Math.max(1, crop.w * rotW);
    const ch = Math.max(1, crop.h * rotH);

    if (rot === 0) {
      ctx.drawImage(
        source.drawable,
        crop.x * origW,
        crop.y * origH,
        crop.w * origW,
        crop.h * origH,
        0,
        0,
        canvas.width,
        canvas.height
      );
    } else {
      ctx.save();
      ctx.scale(canvas.width / cw, canvas.height / ch);
      ctx.translate(-crop.x * rotW, -crop.y * rotH);
      ctx.translate(rotW / 2, rotH / 2);
      ctx.rotate((rot * Math.PI) / 180);
      ctx.drawImage(source.drawable, -origW / 2, -origH / 2, origW, origH);
      ctx.restore();
    }
    return canvas;
  }

  function resizeCanvas(srcCanvas, newW, newH, preserveAlpha) {
    const c = document.createElement('canvas');
    c.width = Math.max(1, Math.round(newW));
    c.height = Math.max(1, Math.round(newH));
    const ctx = c.getContext('2d');
    if (preserveAlpha) {
      ctx.clearRect(0, 0, c.width, c.height);
    } else {
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, c.width, c.height);
    }
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(srcCanvas, 0, 0, c.width, c.height);
    return c;
  }

  async function compressDecodedImage(source, opts) {
    const slotKey = String((opts && opts.slot) || 'sku').toLowerCase();
    const spec = getSlotSpec(slotKey);
    const rot = (((opts && opts.rotation) || 0) % 360 + 360) % 360;
    const crop = (opts && opts.crop) || { x: 0, y: 0, w: 1, h: 1 };
    const originalSize = (opts && opts.originalSize) || 0;
    const baseName = ((opts && opts.fileName) || slotKey).replace(/\.[^.]+$/, '') || slotKey;

    const rotW = (rot === 90 || rot === 270) ? source.height : source.width;
    const rotH = (rot === 90 || rot === 270) ? source.width : source.height;
    let outW = Math.max(1, Math.round(crop.w * rotW));
    let outH = Math.max(1, Math.round(crop.h * rotH));
    const longest = Math.max(outW, outH);
    if (longest > spec.maxEdge) {
      const s = spec.maxEdge / longest;
      outW = Math.max(1, Math.round(outW * s));
      outH = Math.max(1, Math.round(outH * s));
    }

    const webpOk = await supportsWebpEncode();
    let mime;
    if (webpOk) {
      mime = 'image/webp';
    } else if (spec.preserveAlpha) {
      mime = 'image/png';
    } else {
      mime = 'image/jpeg';
    }

    const targetBytes = spec.targetBytes;
    const hardCap = Math.min(spec.maxBytes || HARD_MAX_BYTES, HARD_MAX_BYTES);

    let workingCanvas = drawCroppedRotated(source, rot, crop, outW, outH, spec.preserveAlpha);
    let bestBlob = null;
    let bestW = workingCanvas.width;
    let bestH = workingCanvas.height;

    function record(blob, w, h) {
      if (!bestBlob || blob.size < bestBlob.size) {
        bestBlob = blob;
        bestW = w;
        bestH = h;
      }
    }

    if (mime === 'image/png') {
      for (let step = 0; step <= MAX_DOWNSCALE_STEPS; step++) {
        const blob = await canvasToBlob(workingCanvas, mime);
        record(blob, workingCanvas.width, workingCanvas.height);
        if (blob.size <= targetBytes) break;
        if (step === MAX_DOWNSCALE_STEPS || Math.max(workingCanvas.width, workingCanvas.height) <= MIN_DOWNSCALE_EDGE) {
          break;
        }
        const nw = Math.max(MIN_DOWNSCALE_EDGE, Math.round(workingCanvas.width * DOWNSCALE_FACTOR));
        const nh = Math.max(MIN_DOWNSCALE_EDGE, Math.round(workingCanvas.height * DOWNSCALE_FACTOR));
        if (nw === workingCanvas.width && nh === workingCanvas.height) break;
        workingCanvas = resizeCanvas(workingCanvas, nw, nh, spec.preserveAlpha);
      }
    } else {
      let metTarget = false;
      for (let i = 0; i < QUALITY_STEPS.length; i++) {
        const q = QUALITY_STEPS[i];
        const blob = await canvasToBlob(workingCanvas, mime, q);
        record(blob, workingCanvas.width, workingCanvas.height);
        if (blob.size <= targetBytes) {
          bestBlob = blob;
          bestW = workingCanvas.width;
          bestH = workingCanvas.height;
          metTarget = true;
          break;
        }
      }

      if (!metTarget) {
        for (let step = 0; step < MAX_DOWNSCALE_STEPS; step++) {
          if (Math.max(workingCanvas.width, workingCanvas.height) <= MIN_DOWNSCALE_EDGE) break;
          const nw = Math.max(MIN_DOWNSCALE_EDGE, Math.round(workingCanvas.width * DOWNSCALE_FACTOR));
          const nh = Math.max(MIN_DOWNSCALE_EDGE, Math.round(workingCanvas.height * DOWNSCALE_FACTOR));
          if (nw === workingCanvas.width && nh === workingCanvas.height) break;
          workingCanvas = resizeCanvas(workingCanvas, nw, nh, spec.preserveAlpha);

          // Try balanced quality first, then lowest quality
          const lowQ = QUALITY_STEPS[QUALITY_STEPS.length - 1];
          const midQ = QUALITY_STEPS[1];
          const midBlob = await canvasToBlob(workingCanvas, mime, midQ);
          record(midBlob, workingCanvas.width, workingCanvas.height);
          if (midBlob.size <= targetBytes) {
            bestBlob = midBlob;
            bestW = workingCanvas.width;
            bestH = workingCanvas.height;
            break;
          }
          const lowBlob = await canvasToBlob(workingCanvas, mime, lowQ);
          record(lowBlob, workingCanvas.width, workingCanvas.height);
          if (lowBlob.size <= targetBytes) {
            bestBlob = lowBlob;
            bestW = workingCanvas.width;
            bestH = workingCanvas.height;
            break;
          }
        }
      }
    }

    if (!bestBlob) {
      throw new Error('Could not compress image.');
    }
    if (bestBlob.size > hardCap) {
      throw new Error('Image is still larger than the upload size limit after compression. Please try cropping closer.');
    }

    const actualMime = bestBlob.type || mime;
    const outFile = new File([bestBlob], baseName + mimeExtension(actualMime), {
      type: actualMime,
      lastModified: Date.now(),
    });

    const fmtLabel = mimeShortLabel(actualMime);
    const statusText = originalSize > 0
      ? `Compressed ${formatBytes(originalSize)} → ${formatBytes(bestBlob.size)} ${fmtLabel}`
      : `Optimized ${formatBytes(bestBlob.size)} ${fmtLabel} (${bestW}×${bestH})`;

    return {
      file: outFile,
      blob: bestBlob,
      mime: actualMime,
      width: bestW,
      height: bestH,
      originalSize: originalSize,
      compressedSize: bestBlob.size,
      statusText: statusText,
    };
  }

  async function compressFile(file, slot) {
    const decoded = await decodeImageFile(file);
    try {
      return await compressDecodedImage(decoded, {
        slot: slot,
        rotation: 0,
        crop: { x: 0, y: 0, w: 1, h: 1 },
        originalSize: file.size || 0,
        fileName: file.name || slot,
      });
    } finally {
      decoded.close();
    }
  }

  function assignFileToInput(fileInput, file) {
    if (!fileInput || typeof DataTransfer === 'undefined') return false;
    try {
      const dt = new DataTransfer();
      if (file) dt.items.add(file);
      fileInput.files = dt.files;
      return true;
    } catch (_) {
      return false;
    }
  }

  function extractClipboardImage(event) {
    const cd = event && event.clipboardData;
    if (!cd) return null;
    if (cd.items && cd.items.length) {
      for (let i = 0; i < cd.items.length; i++) {
        const it = cd.items[i];
        if (it.kind === 'file' && (!it.type || it.type.startsWith('image/'))) {
          const f = it.getAsFile();
          if (f) return f;
        }
      }
    }
    if (cd.files && cd.files.length) {
      for (let i = 0; i < cd.files.length; i++) {
        if (!cd.files[i].type || cd.files[i].type.startsWith('image/')) {
          return cd.files[i];
        }
      }
    }
    return null;
  }

  function computeFittedCrop(rotW, rotH, aspectKey) {
    const ratio = ASPECT_RATIOS[aspectKey];
    if (!ratio) return { x: 0, y: 0, w: 1, h: 1 };
    const imgRatio = rotW / rotH;
    let cw, ch;
    if (imgRatio >= ratio) {
      ch = 1;
      cw = Math.min(1, ratio / imgRatio);
    } else {
      cw = 1;
      ch = Math.min(1, imgRatio / ratio);
    }
    return {
      x: (1 - cw) / 2,
      y: (1 - ch) / 2,
      w: cw,
      h: ch,
    };
  }

  // =========================================================================
  // Singleton Interactive Editor Modal (<dialog>)
  // =========================================================================

  let _modal = null;

  function ensureModal() {
    if (_modal) return _modal;

    const dlg = document.createElement('dialog');
    dlg.className = 'card me-dialog';
    dlg.setAttribute('aria-labelledby', 'me-modal-title');
    dlg.innerHTML = `
      <div class="modal-head">
        <div>
          <h2 id="me-modal-title">Edit photo</h2>
          <small id="me-modal-sub" class="muted"></small>
        </div>
        <button type="button" class="modal-close" data-me-close aria-label="Close">×</button>
      </div>

      <div id="me-modal-error" class="notice err mb-sm" hidden role="alert"></div>

      <div id="me-replace-bar" class="me-replace-bar" hidden>
        <div class="me-replace-copy">
          <small class="muted"><b>Replace photo (optional)</b> · Drop, paste, choose file, or camera</small>
          <small id="me-replace-status" class="muted" hidden></small>
        </div>
        <div class="row">
          <button type="button" class="btn sm" id="me-replace-file-btn">Choose file</button>
          <button type="button" class="btn sm" id="me-replace-cam-btn">Camera</button>
          <button type="button" class="btn sm" id="me-replace-undo-btn" hidden>Keep current</button>
        </div>
        <input type="file" id="me-replace-file-in" accept="image/jpeg,image/png,image/webp,image/*" hidden>
        <input type="file" id="me-replace-cam-in" accept="image/*" capture="environment" hidden>
      </div>

      <div class="me-toolbar" id="me-edit-toolbar">
        <div class="seg-group" id="me-tool-mode" role="tablist" aria-label="Editor tool">
          <button type="button" class="seg-btn on" data-tool="crop">Crop &amp; Zoom</button>
          <button type="button" class="seg-btn" data-tool="focal">Focal Point</button>
        </div>
        <div class="row" id="me-rotate-group">
          <button type="button" class="btn sm" id="me-rot-l" title="Rotate 90° left">↺ 90°</button>
          <button type="button" class="btn sm" id="me-rot-r" title="Rotate 90° right">↻ 90°</button>
          <button type="button" class="btn sm" id="me-crop-reset" title="Reset crop">Reset</button>
        </div>
      </div>

      <div class="me-aspect-row" id="me-aspect-row">
        <small class="muted">Aspect:</small>
        <div class="row" id="me-aspect-btns"></div>
      </div>

      <div class="me-stage-wrap" id="me-stage-wrap">
        <div class="me-stage" id="me-stage">
          <canvas id="me-stage-canvas" class="me-stage-canvas"></canvas>
          <div id="me-crop-box" class="me-crop-box">
            <span class="me-crop-grid" aria-hidden="true"></span>
            <span class="me-crop-handle nw" data-handle="nw" aria-hidden="true"></span>
            <span class="me-crop-handle ne" data-handle="ne" aria-hidden="true"></span>
            <span class="me-crop-handle sw" data-handle="sw" aria-hidden="true"></span>
            <span class="me-crop-handle se" data-handle="se" aria-hidden="true"></span>
            <div id="me-crosshair" class="me-crosshair" role="slider" tabindex="0" aria-label="Focal point crosshair">
              <span class="me-crosshair-dot"></span>
            </div>
          </div>
        </div>
      </div>

      <div class="me-controls">
        <div class="me-zoom-row" id="me-zoom-row">
          <label for="me-zoom-range"><small>Zoom</small></label>
          <input type="range" id="me-zoom-range" min="1" max="3" step="0.02" value="1">
          <small id="me-zoom-val" class="muted">1.0×</small>
        </div>
        <div class="me-framing-row">
          <div class="me-fit-group">
            <small class="muted">Fit mode:</small>
            <div class="seg-group" id="me-fit-toggle">
              <button type="button" class="seg-btn on" data-fit="cover">Cover (fill)</button>
              <button type="button" class="seg-btn" data-fit="contain">Contain (fit all)</button>
            </div>
          </div>
          <div class="me-focal-readout">
            <small class="muted" id="me-focal-text">Focal: 50% × 50%</small>
            <button type="button" class="link" id="me-focal-center">Center</button>
          </div>
        </div>
      </div>

      <div class="me-previews-section">
        <small class="muted"><b>Live preview</b> (drag crosshair to keep the subject centered across crops)</small>
        <div id="me-previews" class="me-previews"></div>
      </div>

      <div id="me-meta-fields" class="fgrid mt-sm" hidden>
        <label id="me-caption-wrap" class="full" hidden>Caption (optional)
          <input type="text" id="me-caption-in" maxlength="160" placeholder="Optional caption">
        </label>
        <label id="me-alt-wrap" class="full" hidden>Alt text (for accessibility &amp; SEO)
          <input type="text" id="me-alt-in" maxlength="240" placeholder="Describe what's in the photo">
        </label>
      </div>

      <div class="me-footer">
        <small id="me-footer-status" class="muted"></small>
        <div class="row">
          <button type="button" class="btn" data-me-close>Cancel</button>
          <button type="button" class="btn primary" id="me-save-btn">Apply photo</button>
        </div>
      </div>
    `;
    document.body.appendChild(dlg);

    const els = {
      dlg,
      title: dlg.querySelector('#me-modal-title'),
      sub: dlg.querySelector('#me-modal-sub'),
      err: dlg.querySelector('#me-modal-error'),
      replaceBar: dlg.querySelector('#me-replace-bar'),
      replaceStatus: dlg.querySelector('#me-replace-status'),
      replaceFileBtn: dlg.querySelector('#me-replace-file-btn'),
      replaceCamBtn: dlg.querySelector('#me-replace-cam-btn'),
      replaceUndoBtn: dlg.querySelector('#me-replace-undo-btn'),
      replaceFileIn: dlg.querySelector('#me-replace-file-in'),
      replaceCamIn: dlg.querySelector('#me-replace-cam-in'),
      editToolbar: dlg.querySelector('#me-edit-toolbar'),
      toolMode: dlg.querySelector('#me-tool-mode'),
      rotateGroup: dlg.querySelector('#me-rotate-group'),
      rotL: dlg.querySelector('#me-rot-l'),
      rotR: dlg.querySelector('#me-rot-r'),
      cropReset: dlg.querySelector('#me-crop-reset'),
      aspectRow: dlg.querySelector('#me-aspect-row'),
      aspectBtns: dlg.querySelector('#me-aspect-btns'),
      stageWrap: dlg.querySelector('#me-stage-wrap'),
      stage: dlg.querySelector('#me-stage'),
      stageCanvas: dlg.querySelector('#me-stage-canvas'),
      cropBox: dlg.querySelector('#me-crop-box'),
      crosshair: dlg.querySelector('#me-crosshair'),
      zoomRow: dlg.querySelector('#me-zoom-row'),
      zoomRange: dlg.querySelector('#me-zoom-range'),
      zoomVal: dlg.querySelector('#me-zoom-val'),
      fitToggle: dlg.querySelector('#me-fit-toggle'),
      focalText: dlg.querySelector('#me-focal-text'),
      focalCenter: dlg.querySelector('#me-focal-center'),
      previews: dlg.querySelector('#me-previews'),
      metaFields: dlg.querySelector('#me-meta-fields'),
      captionWrap: dlg.querySelector('#me-caption-wrap'),
      captionIn: dlg.querySelector('#me-caption-in'),
      altWrap: dlg.querySelector('#me-alt-wrap'),
      altIn: dlg.querySelector('#me-alt-in'),
      footerStatus: dlg.querySelector('#me-footer-status'),
      saveBtn: dlg.querySelector('#me-save-btn'),
    };

    const state = {
      mode: 'upload', // 'upload' | 'reframe'
      slot: 'sku',
      tool: 'crop', // 'crop' | 'focal'
      hasEditableImage: false,
      source: null, // { drawable, width, height, close }
      origFile: null,
      existingImageUrl: '',
      rotation: 0,
      aspect: 'free',
      crop: { x: 0, y: 0, w: 1, h: 1 },
      focalX: 50,
      focalY: 50,
      fitMode: 'cover',
      busy: false,
      opts: null,
      previewImgs: [],
      previewRaf: 0,
      stageRotCanvas: null,
    };

    function showError(msg) {
      if (!msg) {
        els.err.hidden = true;
        els.err.textContent = '';
      } else {
        els.err.textContent = msg;
        els.err.hidden = false;
      }
    }

    function releaseSource() {
      if (state.source && typeof state.source.close === 'function') {
        state.source.close();
      }
      state.source = null;
      state.stageRotCanvas = null;
    }

    function rotDims() {
      if (!state.source) return { w: 1, h: 1 };
      const r = ((state.rotation % 360) + 360) % 360;
      return (r === 90 || r === 270)
        ? { w: state.source.height, h: state.source.width }
        : { w: state.source.width, h: state.source.height };
    }

    function rebuildStageCanvas() {
      if (!state.source) return;
      const dims = rotDims();
      const maxStage = 1000;
      let sw = dims.w;
      let sh = dims.h;
      if (Math.max(sw, sh) > maxStage) {
        const s = maxStage / Math.max(sw, sh);
        sw = Math.max(1, Math.round(sw * s));
        sh = Math.max(1, Math.round(sh * s));
      }
      const spec = getSlotSpec(state.slot);
      state.stageRotCanvas = drawCroppedRotated(
        state.source,
        state.rotation,
        { x: 0, y: 0, w: 1, h: 1 },
        sw,
        sh,
        spec.preserveAlpha
      );
      els.stageCanvas.width = sw;
      els.stageCanvas.height = sh;
      const ctx = els.stageCanvas.getContext('2d');
      ctx.clearRect(0, 0, sw, sh);
      ctx.drawImage(state.stageRotCanvas, 0, 0);
      els.stage.style.aspectRatio = `${sw} / ${sh}`;
    }

    function buildPreviews() {
      const presets = PREVIEW_PRESETS[state.slot] || PREVIEW_PRESETS.sku;
      els.previews.innerHTML = '';
      state.previewImgs = [];
      presets.forEach(p => {
        const card = document.createElement('div');
        card.className = 'me-prev-card';
        const frame = document.createElement('div');
        frame.className = 'me-prev-frame ' + p.cls;
        const img = document.createElement('img');
        img.alt = '';
        frame.appendChild(img);
        const lbl = document.createElement('small');
        lbl.className = 'muted';
        lbl.textContent = p.label;
        card.append(frame, lbl);
        els.previews.appendChild(card);
        state.previewImgs.push(img);
      });
    }

    function updatePreviewStyles() {
      const pos = `${state.focalX}% ${state.focalY}%`;
      state.previewImgs.forEach(img => {
        img.style.objectPosition = pos;
        img.style.objectFit = state.fitMode;
      });
      els.focalText.textContent = `Focal: ${Math.round(state.focalX)}% × ${Math.round(state.focalY)}%`;
      els.fitToggle.querySelectorAll('[data-fit]').forEach(btn => {
        btn.classList.toggle('on', btn.dataset.fit === state.fitMode);
      });
      els.crosshair.style.left = state.focalX + '%';
      els.crosshair.style.top = state.focalY + '%';
    }

    function schedulePreviewPixels() {
      if (state.previewRaf) return;
      state.previewRaf = requestAnimationFrame(() => {
        state.previewRaf = 0;
        renderPreviewPixels();
      });
    }

    function renderPreviewPixels() {
      if (state.mode === 'reframe' && !state.hasEditableImage && state.existingImageUrl) {
        state.previewImgs.forEach(img => {
          if (img.dataset.boundUrl !== state.existingImageUrl) {
            img.src = state.existingImageUrl;
            img.dataset.boundUrl = state.existingImageUrl;
          }
        });
        updatePreviewStyles();
        return;
      }
      if (!state.stageRotCanvas) return;
      const src = state.stageRotCanvas;
      const sx = state.crop.x * src.width;
      const sy = state.crop.y * src.height;
      const sw = Math.max(1, state.crop.w * src.width);
      const sh = Math.max(1, state.crop.h * src.height);
      const maxP = 360;
      let pw = sw;
      let ph = sh;
      if (Math.max(pw, ph) > maxP) {
        const s = maxP / Math.max(pw, ph);
        pw = Math.max(1, Math.round(pw * s));
        ph = Math.max(1, Math.round(ph * s));
      }
      const pCanvas = document.createElement('canvas');
      pCanvas.width = pw;
      pCanvas.height = ph;
      const pCtx = pCanvas.getContext('2d');
      const spec = getSlotSpec(state.slot);
      if (!spec.preserveAlpha) {
        pCtx.fillStyle = '#ffffff';
        pCtx.fillRect(0, 0, pw, ph);
      }
      pCtx.drawImage(src, sx, sy, sw, sh, 0, 0, pw, ph);
      const dataUrl = pCanvas.toDataURL(spec.preserveAlpha ? 'image/png' : 'image/jpeg', 0.75);
      state.previewImgs.forEach(img => {
        img.src = dataUrl;
        img.dataset.boundUrl = '';
      });
      updatePreviewStyles();
    }

    function syncCropOverlay() {
      const canCrop = state.hasEditableImage;
      els.cropBox.classList.toggle('is-crop-editable', canCrop && state.tool === 'crop');
      els.cropBox.classList.toggle('is-focal-mode', !canCrop || state.tool === 'focal');

      if (!canCrop) {
        els.cropBox.style.left = '0%';
        els.cropBox.style.top = '0%';
        els.cropBox.style.width = '100%';
        els.cropBox.style.height = '100%';
      } else {
        els.cropBox.style.left = (state.crop.x * 100) + '%';
        els.cropBox.style.top = (state.crop.y * 100) + '%';
        els.cropBox.style.width = (state.crop.w * 100) + '%';
        els.cropBox.style.height = (state.crop.h * 100) + '%';
      }

      // Sync zoom slider based on inverse of crop size vs base fitted crop
      if (canCrop) {
        const dims = rotDims();
        const base = computeFittedCrop(dims.w, dims.h, state.aspect);
        const z = clamp(base.w / Math.max(MIN_CROP_FRAC, state.crop.w), 1, 3);
        els.zoomRange.value = z.toFixed(2);
        els.zoomVal.textContent = z.toFixed(1) + '×';
      }
      updatePreviewStyles();
      schedulePreviewPixels();
    }

    function syncToolVisibility() {
      const canCrop = state.hasEditableImage;
      els.editToolbar.hidden = !canCrop;
      els.aspectRow.hidden = !canCrop;
      els.zoomRow.hidden = !canCrop;
      if (!canCrop) {
        state.tool = 'focal';
      }
      els.toolMode.querySelectorAll('[data-tool]').forEach(btn => {
        btn.classList.toggle('on', btn.dataset.tool === state.tool);
      });
      els.aspectBtns.querySelectorAll('[data-aspect]').forEach(btn => {
        btn.classList.toggle('on', btn.dataset.aspect === state.aspect);
      });
      syncCropOverlay();
    }

    function renderAspectButtons() {
      const spec = getSlotSpec(state.slot);
      els.aspectBtns.innerHTML = '';
      spec.aspects.forEach(aKey => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn sm me-aspect-btn' + (state.aspect === aKey ? ' on' : '');
        btn.dataset.aspect = aKey;
        btn.textContent = ASPECT_LABELS[aKey] || aKey;
        btn.addEventListener('click', () => {
          state.aspect = aKey;
          const dims = rotDims();
          state.crop = computeFittedCrop(dims.w, dims.h, aKey);
          els.aspectBtns.querySelectorAll('[data-aspect]').forEach(b => {
            b.classList.toggle('on', b.dataset.aspect === aKey);
          });
          syncCropOverlay();
        });
        els.aspectBtns.appendChild(btn);
      });
    }

    function applyZoom(zoomLevel) {
      if (!state.hasEditableImage) return;
      const z = clamp(zoomLevel, 1, 3);
      const dims = rotDims();
      const base = computeFittedCrop(dims.w, dims.h, state.aspect);
      const cx = state.crop.x + state.crop.w / 2;
      const cy = state.crop.y + state.crop.h / 2;
      const nw = clamp(base.w / z, MIN_CROP_FRAC, 1);
      const nh = clamp(base.h / z, MIN_CROP_FRAC, 1);
      const nx = clamp(cx - nw / 2, 0, 1 - nw);
      const ny = clamp(cy - nh / 2, 0, 1 - nh);
      state.crop = { x: nx, y: ny, w: nw, h: nh };
      syncCropOverlay();
    }

    function setFocalFromClientPoint(clientX, clientY) {
      const rect = els.cropBox.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      state.focalX = clampFocal(((clientX - rect.left) / rect.width) * 100);
      state.focalY = clampFocal(((clientY - rect.top) / rect.height) * 100);
      updatePreviewStyles();
    }

    // Pointer interactions on crop box & focal crosshair
    let dragOp = null;

    els.cropBox.addEventListener('pointerdown', ev => {
      if (state.busy) return;
      const target = ev.target;
      const isCrosshair = Boolean(target.closest && target.closest('#me-crosshair'));
      const handleEl = target.closest && target.closest('.me-crop-handle');

      if (isCrosshair || !state.hasEditableImage || state.tool === 'focal') {
        ev.preventDefault();
        dragOp = { type: 'focal' };
        els.cropBox.setPointerCapture(ev.pointerId);
        setFocalFromClientPoint(ev.clientX, ev.clientY);
        return;
      }

      if (handleEl) {
        ev.preventDefault();
        const stageRect = els.stage.getBoundingClientRect();
        dragOp = {
          type: 'resize',
          handle: handleEl.dataset.handle,
          startX: ev.clientX,
          startY: ev.clientY,
          stageW: stageRect.width || 1,
          stageH: stageRect.height || 1,
          orig: { x: state.crop.x, y: state.crop.y, w: state.crop.w, h: state.crop.h },
        };
        els.cropBox.setPointerCapture(ev.pointerId);
        return;
      }

      // Move crop box
      ev.preventDefault();
      const stageRect = els.stage.getBoundingClientRect();
      dragOp = {
        type: 'move',
        startX: ev.clientX,
        startY: ev.clientY,
        stageW: stageRect.width || 1,
        stageH: stageRect.height || 1,
        orig: { x: state.crop.x, y: state.crop.y, w: state.crop.w, h: state.crop.h },
      };
      els.cropBox.setPointerCapture(ev.pointerId);
    });

    els.cropBox.addEventListener('pointermove', ev => {
      if (!dragOp) return;
      if (dragOp.type === 'focal') {
        setFocalFromClientPoint(ev.clientX, ev.clientY);
        return;
      }

      const dx = (ev.clientX - dragOp.startX) / dragOp.stageW;
      const dy = (ev.clientY - dragOp.startY) / dragOp.stageH;
      const o = dragOp.orig;

      if (dragOp.type === 'move') {
        state.crop.x = clamp(o.x + dx, 0, 1 - o.w);
        state.crop.y = clamp(o.y + dy, 0, 1 - o.h);
        syncCropOverlay();
        return;
      }

      if (dragOp.type === 'resize') {
        const h = dragOp.handle;
        let left = o.x;
        let top = o.y;
        let right = o.x + o.w;
        let bottom = o.y + o.h;

        if (h.includes('w')) left = clamp(o.x + dx, 0, right - MIN_CROP_FRAC);
        if (h.includes('e')) right = clamp(o.x + o.w + dx, left + MIN_CROP_FRAC, 1);
        if (h.includes('n')) top = clamp(o.y + dy, 0, bottom - MIN_CROP_FRAC);
        if (h.includes('s')) bottom = clamp(o.y + o.h + dy, top + MIN_CROP_FRAC, 1);

        const ratio = ASPECT_RATIOS[state.aspect];
        if (ratio) {
          const dims = rotDims();
          const imgRatio = dims.w / dims.h;
          const normRatio = ratio / imgRatio; // w / h in normalized [0..1] space
          let nw = right - left;
          let nh = nw / normRatio;

          // Respect vertical bounds
          const maxH = h.includes('n') ? bottom : (1 - top);
          if (nh > maxH) {
            nh = maxH;
            nw = nh * normRatio;
          }
          const maxW = h.includes('w') ? right : (1 - left);
          if (nw > maxW) {
            nw = maxW;
            nh = nw / normRatio;
          }
          if (nw < MIN_CROP_FRAC) {
            nw = MIN_CROP_FRAC;
            nh = nw / normRatio;
          }
          if (nh < MIN_CROP_FRAC) {
            nh = MIN_CROP_FRAC;
            nw = nh * normRatio;
          }

          if (h.includes('w')) left = right - nw;
          else right = left + nw;
          if (h.includes('n')) top = bottom - nh;
          else bottom = top + nh;
        }

        state.crop = {
          x: clamp(left, 0, 1 - MIN_CROP_FRAC),
          y: clamp(top, 0, 1 - MIN_CROP_FRAC),
          w: clamp(right - left, MIN_CROP_FRAC, 1),
          h: clamp(bottom - top, MIN_CROP_FRAC, 1),
        };
        syncCropOverlay();
      }
    });

    function endDrag(ev) {
      if (!dragOp) return;
      dragOp = null;
      try { els.cropBox.releasePointerCapture(ev.pointerId); } catch (_) {}
    }
    els.cropBox.addEventListener('pointerup', endDrag);
    els.cropBox.addEventListener('pointercancel', endDrag);

    // Keyboard nudging on focal crosshair
    els.crosshair.addEventListener('keydown', ev => {
      const step = ev.shiftKey ? 5 : 2;
      if (ev.key === 'ArrowLeft') { state.focalX = clampFocal(state.focalX - step); ev.preventDefault(); updatePreviewStyles(); }
      else if (ev.key === 'ArrowRight') { state.focalX = clampFocal(state.focalX + step); ev.preventDefault(); updatePreviewStyles(); }
      else if (ev.key === 'ArrowUp') { state.focalY = clampFocal(state.focalY - step); ev.preventDefault(); updatePreviewStyles(); }
      else if (ev.key === 'ArrowDown') { state.focalY = clampFocal(state.focalY + step); ev.preventDefault(); updatePreviewStyles(); }
    });

    // Toolbar events
    els.toolMode.addEventListener('click', ev => {
      const btn = ev.target.closest('[data-tool]');
      if (!btn) return;
      state.tool = btn.dataset.tool;
      syncToolVisibility();
    });

    els.rotL.addEventListener('click', () => {
      if (!state.hasEditableImage) return;
      state.rotation = (state.rotation + 270) % 360;
      const dims = rotDims();
      state.crop = computeFittedCrop(dims.w, dims.h, state.aspect);
      rebuildStageCanvas();
      syncCropOverlay();
    });

    els.rotR.addEventListener('click', () => {
      if (!state.hasEditableImage) return;
      state.rotation = (state.rotation + 90) % 360;
      const dims = rotDims();
      state.crop = computeFittedCrop(dims.w, dims.h, state.aspect);
      rebuildStageCanvas();
      syncCropOverlay();
    });

    els.cropReset.addEventListener('click', () => {
      if (!state.hasEditableImage) return;
      state.rotation = 0;
      const spec = getSlotSpec(state.slot);
      state.aspect = spec.defaultAspect || 'free';
      const dims = rotDims();
      state.crop = computeFittedCrop(dims.w, dims.h, state.aspect);
      state.focalX = 50;
      state.focalY = 50;
      renderAspectButtons();
      rebuildStageCanvas();
      syncCropOverlay();
    });

    els.zoomRange.addEventListener('input', () => {
      applyZoom(parseFloat(els.zoomRange.value));
    });

    els.fitToggle.addEventListener('click', ev => {
      const btn = ev.target.closest('[data-fit]');
      if (!btn) return;
      state.fitMode = normalizeFitMode(btn.dataset.fit, state.fitMode);
      updatePreviewStyles();
    });

    els.focalCenter.addEventListener('click', () => {
      state.focalX = 50;
      state.focalY = 50;
      updatePreviewStyles();
    });

    // Replace photo inside reframe modal
    async function loadReplacementFile(file) {
      if (!file) return;
      showError('');
      try {
        const decoded = await decodeImageFile(file);
        releaseSource();
        state.source = decoded;
        state.origFile = file;
        state.hasEditableImage = true;
        state.rotation = 0;
        const spec = getSlotSpec(state.slot);
        state.aspect = spec.defaultAspect || 'free';
        const dims = rotDims();
        state.crop = computeFittedCrop(dims.w, dims.h, state.aspect);
        state.tool = 'crop';
        renderAspectButtons();
        rebuildStageCanvas();
        syncToolVisibility();
        els.replaceUndoBtn.hidden = false;
        els.replaceStatus.textContent = `New photo ready: ${file.name || 'image'} (${formatBytes(file.size)})`;
        els.replaceStatus.hidden = false;
        els.footerStatus.textContent = 'Will compress & replace image on save.';
      } catch (err) {
        showError(err && err.message ? err.message : 'Could not load replacement image.');
      }
    }

    els.replaceFileBtn.addEventListener('click', () => els.replaceFileIn.click());
    els.replaceCamBtn.addEventListener('click', () => els.replaceCamIn.click());
    els.replaceFileIn.addEventListener('change', () => {
      const f = els.replaceFileIn.files && els.replaceFileIn.files[0];
      els.replaceFileIn.value = '';
      if (f) loadReplacementFile(f);
    });
    els.replaceCamIn.addEventListener('change', () => {
      const f = els.replaceCamIn.files && els.replaceCamIn.files[0];
      els.replaceCamIn.value = '';
      if (f) loadReplacementFile(f);
    });

    els.replaceUndoBtn.addEventListener('click', async () => {
      if (!state.existingImageUrl) return;
      await loadExistingUrlIntoStage(state.existingImageUrl);
    });

    // Drag/drop & clipboard paste directly onto the open modal
    dlg.addEventListener('dragover', ev => {
      if (state.mode === 'upload' || (state.opts && state.opts.allowReplace)) {
        ev.preventDefault();
        els.replaceBar.classList.add('is-dragover');
      }
    });
    dlg.addEventListener('dragleave', () => {
      els.replaceBar.classList.remove('is-dragover');
    });
    dlg.addEventListener('drop', ev => {
      els.replaceBar.classList.remove('is-dragover');
      if (state.mode !== 'upload' && !(state.opts && state.opts.allowReplace)) return;
      const f = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
      if (!f) return;
      ev.preventDefault();
      loadReplacementFile(f);
    });
    dlg.addEventListener('paste', ev => {
      if (state.mode !== 'upload' && !(state.opts && state.opts.allowReplace)) return;
      const f = extractClipboardImage(ev);
      if (!f) return;
      ev.preventDefault();
      loadReplacementFile(f);
    });

    async function loadExistingUrlIntoStage(url) {
      showError('');
      releaseSource();
      state.origFile = null;
      state.hasEditableImage = false;
      state.rotation = 0;
      state.crop = { x: 0, y: 0, w: 1, h: 1 };
      els.replaceUndoBtn.hidden = true;
      els.replaceStatus.hidden = true;
      els.footerStatus.textContent = 'Updates framing without re-uploading.';
      try {
        const loaded = await loadImageViaElement(url);
        state.source = loaded;
        rebuildStageCanvas();
        syncToolVisibility();
      } catch (_) {
        showError('Could not load existing image preview.');
      }
    }

    function closeModal() {
      if (state.busy) return;
      releaseSource();
      if (dlg.open) dlg.close();
    }

    dlg.querySelectorAll('[data-me-close]').forEach(btn => {
      btn.addEventListener('click', closeModal);
    });
    dlg.addEventListener('cancel', ev => {
      if (state.busy) {
        ev.preventDefault();
        return;
      }
      releaseSource();
    });

    function setBusy(busy, label) {
      state.busy = busy;
      els.saveBtn.disabled = busy;
      if (label) els.saveBtn.textContent = label;
    }

    els.saveBtn.addEventListener('click', async () => {
      if (state.busy) return;
      showError('');
      const opts = state.opts || {};

      if (state.mode === 'upload') {
        if (!state.source) {
          showError('Please select a photo first.');
          return;
        }
        setBusy(true, 'Compressing…');
        els.footerStatus.textContent = 'Compressing photo for fast loading…';
        try {
          const result = await compressDecodedImage(state.source, {
            slot: state.slot,
            rotation: state.rotation,
            crop: state.crop,
            originalSize: (state.origFile && state.origFile.size) || 0,
            fileName: (state.origFile && state.origFile.name) || state.slot,
          });
          result.focal_x = state.focalX;
          result.focal_y = state.focalY;
          result.fit_mode = state.fitMode;
          result.caption = els.captionWrap.hidden ? undefined : els.captionIn.value.trim();
          result.alt_text = els.altWrap.hidden ? undefined : els.altIn.value.trim();
          setBusy(false, 'Apply photo');
          closeModal();
          if (typeof opts.onApply === 'function') {
            opts.onApply(result);
          }
        } catch (err) {
          setBusy(false, 'Apply photo');
          els.footerStatus.textContent = '';
          showError(err && err.message ? err.message : 'Compression failed.');
        }
        return;
      }

      // Reframe / in-place update mode
      const submitUrl = opts.submitUrl;
      if (!submitUrl) {
        closeModal();
        return;
      }
      setBusy(true, state.hasEditableImage ? 'Compressing & saving…' : 'Saving…');
      try {
        let compressed = null;
        if (state.hasEditableImage && state.source) {
          compressed = await compressDecodedImage(state.source, {
            slot: state.slot,
            rotation: state.rotation,
            crop: state.crop,
            originalSize: (state.origFile && state.origFile.size) || 0,
            fileName: (state.origFile && state.origFile.name) || state.slot,
          });
        }

        let fetchOpts;
        if (compressed) {
          const fd = new FormData();
          fd.append('focal_x', String(state.focalX));
          fd.append('focal_y', String(state.focalY));
          fd.append('fit_mode', state.fitMode);
          if (!els.captionWrap.hidden) fd.append('caption', els.captionIn.value.trim());
          if (!els.altWrap.hidden) fd.append('alt_text', els.altIn.value.trim());
          fd.append('photo_file', compressed.file, compressed.file.name);
          fetchOpts = {
            method: 'POST',
            headers: {
              Accept: 'application/json',
              'X-Requested-With': 'fetch',
            },
            body: fd,
          };
        } else {
          const payload = {
            focal_x: state.focalX,
            focal_y: state.focalY,
            fit_mode: state.fitMode,
          };
          if (!els.captionWrap.hidden) payload.caption = els.captionIn.value.trim();
          if (!els.altWrap.hidden) payload.alt_text = els.altIn.value.trim();
          fetchOpts = {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              Accept: 'application/json',
              'X-Requested-With': 'fetch',
            },
            body: JSON.stringify(payload),
          };
        }

        const resp = await fetch(submitUrl, fetchOpts);
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok !== true) {
          throw new Error(data.error || data.detail || 'Could not save photo framing.');
        }

        setBusy(false, 'Save framing');
        closeModal();
        if (typeof opts.onSuccess === 'function') {
          opts.onSuccess(data, {
            focal_x: state.focalX,
            focal_y: state.focalY,
            fit_mode: state.fitMode,
            caption: els.captionWrap.hidden ? undefined : els.captionIn.value.trim(),
            alt_text: els.altWrap.hidden ? undefined : els.altIn.value.trim(),
            compressed: compressed,
          });
        }
      } catch (err) {
        setBusy(false, 'Save framing');
        showError(err && err.message ? err.message : 'Could not save photo framing.');
      }
    });

    async function openUpload(opts) {
      const slotKey = String((opts && opts.slot) || 'sku').toLowerCase();
      const spec = getSlotSpec(slotKey);
      showError('');
      releaseSource();

      const decoded = await decodeImageFile(opts.file);
      state.mode = 'upload';
      state.slot = slotKey;
      state.opts = opts;
      state.source = decoded;
      state.origFile = opts.file;
      state.existingImageUrl = '';
      state.hasEditableImage = true;
      state.rotation = 0;
      state.aspect = opts.aspect || spec.defaultAspect || 'free';
      state.focalX = clampFocal(opts.focalX, 50);
      state.focalY = clampFocal(opts.focalY, 50);
      state.fitMode = normalizeFitMode(opts.fitMode, spec.defaultFit);
      state.tool = 'crop';

      const dims = rotDims();
      state.crop = computeFittedCrop(dims.w, dims.h, state.aspect);

      els.title.textContent = opts.title || ('Edit ' + spec.label);
      els.sub.textContent = `${decoded.width}×${decoded.height} · ${formatBytes(opts.file.size || 0)} · Auto-optimized to ≤ ${formatBytes(spec.targetBytes)}`;
      els.replaceBar.hidden = true;

      const showCaption = Boolean(opts.showCaption);
      const showAlt = Boolean(opts.showAltText);
      els.captionWrap.hidden = !showCaption;
      els.altWrap.hidden = !showAlt;
      els.metaFields.hidden = !(showCaption || showAlt);
      if (showCaption) els.captionIn.value = opts.caption || '';
      if (showAlt) els.altIn.value = opts.altText || '';

      els.saveBtn.textContent = opts.saveLabel || 'Apply photo';
      els.footerStatus.textContent = 'Drag box to crop, switch to Focal Point to pin subject.';

      renderAspectButtons();
      buildPreviews();
      rebuildStageCanvas();
      syncToolVisibility();

      if (!dlg.open) dlg.showModal();
    }

    async function openReframe(opts) {
      const slotKey = String((opts && opts.slot) || 'sku').toLowerCase();
      const spec = getSlotSpec(slotKey);
      showError('');
      releaseSource();

      state.mode = 'reframe';
      state.slot = slotKey;
      state.opts = opts;
      state.existingImageUrl = opts.imageUrl || '';
      state.focalX = clampFocal(opts.focalX, 50);
      state.focalY = clampFocal(opts.focalY, 50);
      state.fitMode = normalizeFitMode(opts.fitMode, spec.defaultFit);
      state.tool = 'focal';

      els.title.textContent = opts.title || ('Frame ' + spec.label);
      els.sub.textContent = 'Click or drag the crosshair to set the focal point.';
      els.replaceBar.hidden = !opts.allowReplace;
      els.replaceUndoBtn.hidden = true;
      els.replaceStatus.hidden = true;

      const showCaption = Boolean(opts.showCaption);
      const showAlt = Boolean(opts.showAltText);
      els.captionWrap.hidden = !showCaption;
      els.altWrap.hidden = !showAlt;
      els.metaFields.hidden = !(showCaption || showAlt);
      if (showCaption) els.captionIn.value = opts.caption || '';
      if (showAlt) els.altIn.value = opts.altText || '';

      els.saveBtn.textContent = opts.saveLabel || 'Save framing';

      renderAspectButtons();
      buildPreviews();
      if (!dlg.open) dlg.showModal();
      await loadExistingUrlIntoStage(state.existingImageUrl);
    }

    _modal = {
      dlg,
      openUpload,
      openReframe,
      close: closeModal,
    };
    return _modal;
  }

  // =========================================================================
  // Reusable Dropzone & Form Picker Controller
  // =========================================================================

  function setFormSubmitLocked(form, locked) {
    if (!form) return;
    form.dataset.meCompressing = locked ? '1' : '';
    const submits = form.querySelectorAll('button[type="submit"], input[type="submit"], button:not([type])');
    submits.forEach(btn => {
      if (locked) {
        if (!btn.dataset.meOrigDisabled) {
          btn.dataset.meOrigDisabled = btn.disabled ? '1' : '0';
        }
        btn.disabled = true;
        btn.setAttribute('aria-busy', 'true');
      } else {
        if (btn.dataset.meOrigDisabled !== undefined) {
          btn.disabled = btn.dataset.meOrigDisabled === '1';
          delete btn.dataset.meOrigDisabled;
        }
        btn.removeAttribute('aria-busy');
      }
    });
  }

  function attachPicker(rootEl, opts) {
    if (!rootEl) return null;
    if (rootEl._mediaPicker) return rootEl._mediaPicker;

    const cfg = opts || {};
    const slotKey = String(cfg.slot || rootEl.dataset.slot || 'sku').toLowerCase();
    const spec = getSlotSpec(slotKey);
    const form = cfg.form || rootEl.closest('form');
    const fileInput = cfg.fileInput || rootEl.querySelector('input[type="file"][name="photo_file"]') || (form && form.querySelector('input[type="file"][name="photo_file"]'));
    const focalXInput = cfg.focalXInput || (form && form.querySelector('input[name="focal_x"]'));
    const focalYInput = cfg.focalYInput || (form && form.querySelector('input[name="focal_y"]'));
    const fitModeInput = cfg.fitModeInput || (form && form.querySelector('input[name="fit_mode"]'));
    const removeCheckbox = cfg.removeCheckbox || (form && form.querySelector('input[name="remove_photo"]'));

    // Build dropzone chrome inside rootEl
    const dz = rootEl.querySelector('.me-dropzone') || document.createElement('div');
    if (!dz.parentNode) {
      dz.className = 'me-dropzone';
      dz.tabIndex = 0;
      dz.setAttribute('role', 'region');
      dz.setAttribute('aria-label', `${spec.label} dropzone`);
      dz.innerHTML = `
        <div class="me-staged">
          <img class="me-staged-img" alt="" hidden>
          <div class="me-drop-body">
            <div class="me-drop-copy">Drop photo here, paste, or pick below</div>
            <div class="me-drop-actions">
              <button type="button" class="btn sm me-btn-choose">Choose file</button>
              <button type="button" class="btn sm me-btn-cam">Camera</button>
              <button type="button" class="btn sm me-btn-edit" hidden>Crop / Frame</button>
              <button type="button" class="btn sm me-btn-clear" hidden>Clear</button>
            </div>
            <small class="me-status muted" hidden></small>
          </div>
        </div>
      `;
      rootEl.appendChild(dz);
    }

    // Hidden camera input (capture="environment")
    let camInput = rootEl.querySelector('input.me-cam-input');
    if (!camInput) {
      camInput = document.createElement('input');
      camInput.type = 'file';
      camInput.accept = 'image/*';
      camInput.setAttribute('capture', 'environment');
      camInput.className = 'me-cam-input';
      camInput.hidden = true;
      rootEl.appendChild(camInput);
    }

    if (fileInput) {
      fileInput.classList.add('me-hidden-file');
      fileInput.addEventListener('invalid', ev => {
        ev.preventDefault();
        setStatus('Please choose a photo first.', 'err');
        dz.focus();
      });
    }

    const previewImg = cfg.previewImg || dz.querySelector('.me-staged-img');
    const copyEl = dz.querySelector('.me-drop-copy');
    const chooseBtn = dz.querySelector('.me-btn-choose');
    const camBtn = dz.querySelector('.me-btn-cam');
    const editBtn = dz.querySelector('.me-btn-edit');
    const clearBtn = dz.querySelector('.me-btn-clear');
    const statusEl = cfg.statusEl || dz.querySelector('.me-status');

    let rawFile = null;
    let previewObjUrl = '';
    let existingUrl = '';
    let currentFocalX = clampFocal(focalXInput ? focalXInput.value : 50, 50);
    let currentFocalY = clampFocal(focalYInput ? focalYInput.value : 50, 50);
    let currentFitMode = normalizeFitMode(fitModeInput ? fitModeInput.value : spec.defaultFit, spec.defaultFit);

    function setStatus(text, kind) {
      if (!statusEl) return;
      if (!text) {
        statusEl.hidden = true;
        statusEl.textContent = '';
        statusEl.className = 'me-status muted';
        return;
      }
      statusEl.textContent = text;
      statusEl.className = 'me-status ' + (kind === 'err' ? 'is-err' : (kind === 'ok' ? 'is-ok' : 'muted'));
      statusEl.hidden = false;
    }

    function syncHiddenInputs() {
      if (focalXInput) focalXInput.value = String(currentFocalX);
      if (focalYInput) focalYInput.value = String(currentFocalY);
      if (fitModeInput) fitModeInput.value = currentFitMode;
    }

    function applyPreviewStyle() {
      if (!previewImg) return;
      previewImg.style.objectPosition = `${currentFocalX}% ${currentFocalY}%`;
      previewImg.style.objectFit = currentFitMode;
    }

    function revokePreviewUrl() {
      if (previewObjUrl) {
        URL.revokeObjectURL(previewObjUrl);
        previewObjUrl = '';
      }
    }

    function applyCompressedResult(res) {
      if (removeCheckbox) removeCheckbox.checked = false;
      currentFocalX = clampFocal(res.focal_x, 50);
      currentFocalY = clampFocal(res.focal_y, 50);
      currentFitMode = normalizeFitMode(res.fit_mode, spec.defaultFit);
      syncHiddenInputs();

      assignFileToInput(fileInput, res.file);

      revokePreviewUrl();
      previewObjUrl = URL.createObjectURL(res.blob);
      if (previewImg) {
        previewImg.src = previewObjUrl;
        previewImg.hidden = false;
        applyPreviewStyle();
      }
      if (editBtn) editBtn.hidden = false;
      if (clearBtn) clearBtn.hidden = false;
      if (copyEl) copyEl.textContent = res.file.name;
      setStatus(res.statusText, 'ok');
    }

    async function handleIncomingFile(file, openEditorModal) {
      if (!file) return;
      const err = isForbiddenOrNonImage(file);
      if (err) {
        if (fileInput) fileInput.value = '';
        setStatus(err, 'err');
        return;
      }

      const prevRawFile = rawFile;
      const prevStatusHidden = statusEl ? statusEl.hidden : true;
      const prevStatusText = statusEl ? statusEl.textContent : '';
      const prevStatusKind = statusEl
        ? (statusEl.classList.contains('is-err') ? 'err' : (statusEl.classList.contains('is-ok') ? 'ok' : 'muted'))
        : 'muted';

      function restorePreviousStatus() {
        if (prevStatusHidden) setStatus('', 'muted');
        else setStatus(prevStatusText, prevStatusKind);
      }

      setStatus('Preparing image…', 'muted');
      setFormSubmitLocked(form, true);

      try {
        if (openEditorModal !== false) {
          const modal = ensureModal();
          let applied = false;
          await modal.openUpload({
            slot: slotKey,
            file: file,
            focalX: currentFocalX,
            focalY: currentFocalY,
            fitMode: currentFitMode,
            title: cfg.title || ('Crop & frame ' + spec.label),
            onApply: function (res) {
              applied = true;
              rawFile = file;
              applyCompressedResult(res);
            },
          });
          setFormSubmitLocked(form, false);

          // Unconditionally clean up if the modal is closed without applying.
          const onCloseCheck = () => {
            modal.dlg.removeEventListener('close', onCloseCheck);
            if (!applied) {
              rawFile = prevRawFile;
              if (fileInput && fileInput.files && fileInput.files[0] === file) {
                fileInput.value = '';
              }
              restorePreviousStatus();
            }
          };
          modal.dlg.addEventListener('close', onCloseCheck);
        } else {
          const res = await compressFile(file, slotKey);
          res.focal_x = currentFocalX;
          res.focal_y = currentFocalY;
          res.fit_mode = currentFitMode;
          rawFile = file;
          applyCompressedResult(res);
          setFormSubmitLocked(form, false);
        }
      } catch (e) {
        setFormSubmitLocked(form, false);
        rawFile = prevRawFile;
        if (fileInput && fileInput.files && fileInput.files[0] === file) {
          fileInput.value = '';
        }
        setStatus(e && e.message ? e.message : 'Could not read image.', 'err');
      }
    }

    if (chooseBtn && fileInput) {
      chooseBtn.addEventListener('click', () => fileInput.click());
    }
    if (camBtn) {
      camBtn.addEventListener('click', () => camInput.click());
    }

    if (fileInput) {
      fileInput.addEventListener('change', () => {
        const f = fileInput.files && fileInput.files[0];
        if (!f) return;
        handleIncomingFile(f, true);
      });
    }

    camInput.addEventListener('change', () => {
      const f = camInput.files && camInput.files[0];
      camInput.value = '';
      if (!f) return;
      handleIncomingFile(f, true);
    });

    if (editBtn) {
      editBtn.addEventListener('click', async () => {
        if (rawFile) {
          await handleIncomingFile(rawFile, true);
        } else if (existingUrl && typeof cfg.onEditExisting === 'function') {
          cfg.onEditExisting();
        }
      });
    }

    if (clearBtn) {
      clearBtn.addEventListener('click', () => {
        rawFile = null;
        revokePreviewUrl();
        if (fileInput) fileInput.value = '';
        if (existingUrl && previewImg) {
          previewImg.src = existingUrl;
          previewImg.hidden = false;
          applyPreviewStyle();
          if (copyEl) copyEl.textContent = 'Drop new photo here, paste, or pick below';
          if (editBtn) editBtn.hidden = !cfg.onEditExisting;
        } else {
          if (previewImg) { previewImg.removeAttribute('src'); previewImg.hidden = true; }
          if (copyEl) copyEl.textContent = 'Drop photo here, paste, or pick below';
          if (editBtn) editBtn.hidden = true;
        }
        clearBtn.hidden = true;
        setStatus('', 'muted');
      });
    }

    // Drag & drop
    ['dragenter', 'dragover'].forEach(evt => {
      dz.addEventListener(evt, ev => {
        ev.preventDefault();
        dz.classList.add('is-dragover');
      });
    });
    ['dragleave', 'drop'].forEach(evt => {
      dz.addEventListener(evt, () => dz.classList.remove('is-dragover'));
    });
    dz.addEventListener('drop', ev => {
      ev.preventDefault();
      const f = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
      if (f) handleIncomingFile(f, true);
    });

    // Clipboard paste when dropzone is focused or active
    dz.addEventListener('paste', ev => {
      const f = extractClipboardImage(ev);
      if (!f) return;
      ev.preventDefault();
      handleIncomingFile(f, true);
    });

    // Guard parent form submit while compressing
    if (form && !form.dataset.meSubmitGuarded) {
      form.dataset.meSubmitGuarded = '1';
      form.addEventListener('submit', ev => {
        if (form.dataset.meCompressing === '1') {
          ev.preventDefault();
          setStatus('Still compressing photo — please wait a moment…', 'muted');
        }
      });
    }

    const controller = {
      handleFile: handleIncomingFile,
      reset: function (stateOpts) {
        const s = stateOpts || {};
        rawFile = null;
        revokePreviewUrl();
        if (fileInput) fileInput.value = '';
        if (removeCheckbox) removeCheckbox.checked = false;
        existingUrl = s.existingUrl || '';
        currentFocalX = clampFocal(s.focalX, 50);
        currentFocalY = clampFocal(s.focalY, 50);
        currentFitMode = normalizeFitMode(s.fitMode, spec.defaultFit);
        syncHiddenInputs();
        if (existingUrl && previewImg) {
          previewImg.src = existingUrl;
          previewImg.hidden = false;
          applyPreviewStyle();
          if (copyEl) copyEl.textContent = 'Drop new photo here, paste, or pick below';
          if (editBtn) editBtn.hidden = !cfg.onEditExisting;
        } else {
          if (previewImg) { previewImg.removeAttribute('src'); previewImg.hidden = true; }
          if (copyEl) copyEl.textContent = 'Drop photo here, paste, or pick below';
          if (editBtn) editBtn.hidden = true;
        }
        if (clearBtn) clearBtn.hidden = true;
        setStatus('', 'muted');
      },
      setFraming: function (fx, fy, fit) {
        currentFocalX = clampFocal(fx, currentFocalX);
        currentFocalY = clampFocal(fy, currentFocalY);
        currentFitMode = normalizeFitMode(fit, currentFitMode);
        syncHiddenInputs();
        applyPreviewStyle();
      },
      hasStagedFile: function () {
        return Boolean(rawFile);
      },
    };

    rootEl._mediaPicker = controller;
    return controller;
  }

  function initDeclarativePickers() {
    document.querySelectorAll('[data-media-picker]').forEach(el => {
      if (!el._mediaPicker && el.dataset.mediaAuto !== 'false') {
        attachPicker(el);
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initDeclarativePickers);
  } else {
    initDeclarativePickers();
  }

  global.MediaEditor = {
    SLOT_SPECS: SLOT_SPECS,
    attachPicker: attachPicker,
    openUploadModal: function (opts) {
      return ensureModal().openUpload(opts);
    },
    openReframeModal: function (opts) {
      return ensureModal().openReframe(opts);
    },
    compressFile: compressFile,
    extractClipboardImage: extractClipboardImage,
    formatBytes: formatBytes,
  };
})(window);
