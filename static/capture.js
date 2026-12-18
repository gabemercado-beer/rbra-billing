// Meter photo capture: downscale, OCR (Tesseract.js, runs in the browser, offline), suggest, confirm.
(function () {
  const C = window.READ_CTX;
  const $ = (id) => document.getElementById(id);
  const photoIn = $('photoin'), canvas = $('preview'), ctx = canvas.getContext('2d');
  const valueIn = $('value'), prevIn = $('prev'), usage = $('usage'), status = $('ocrstatus'), chips = $('chips');
  let img = null, sel = null, drag = null, blob = null, worker = null;

  function num(v) { v = (v || '').toString().replace(/,/g, '').trim(); return v === '' ? null : parseFloat(v); }

  function checkUsage() {
    const c = num(valueIn.value), p = num(prevIn ? prevIn.value : C.prev);
    const wrap = $('confirmwrap'), chk = $('confirmchk');
    if (c === null || p === null) { usage.textContent = ''; wrap.style.display = 'none'; return; }
    const d = Math.round((c - p) * 1000) / 1000;
    let msg = 'Used this month: ' + d.toLocaleString() + ' ' + C.unit;
    let odd = false;
    if (d < 0) { msg += ' (lower than last month)'; odd = true; }
    else if (C.avg > 0 && d > C.spike * C.avg) { msg += ' (much higher than usual ≈ ' + Math.round(C.avg) + ')'; odd = true; }
    usage.textContent = msg; usage.className = 'small ' + (odd ? 'warn' : 'ok');
    wrap.style.display = odd ? 'block' : 'none';
    if (!odd) chk.checked = false;
  }
  valueIn.addEventListener('input', () => { checkUsage(); });
  if (prevIn) prevIn.addEventListener('input', checkUsage);

  $('capform').addEventListener('submit', (e) => {
    if ($('confirmwrap').style.display !== 'none' && !$('confirmchk').checked) {
      e.preventDefault(); $('confirmwrap').scrollIntoView({ block: 'center' });
    }
  });

  function draw() {
    if (!img) return;
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    if (sel && sel.w > 4 && sel.h > 4) {
      ctx.strokeStyle = '#ff2d55'; ctx.lineWidth = Math.max(3, canvas.width / 300);
      ctx.strokeRect(sel.x, sel.y, sel.w, sel.h);
    }
  }

  photoIn.addEventListener('change', async () => {
    const f = photoIn.files[0]; if (!f) return;
    const url = URL.createObjectURL(f);
    img = new Image();
    img.onload = async () => {
      const max = 1600, s = Math.min(1, max / Math.max(img.width, img.height));
      canvas.width = Math.round(img.width * s); canvas.height = Math.round(img.height * s);
      canvas.style.display = 'block'; sel = null; draw();
      // keep a downscaled JPEG to upload (saves storage and mobile data)
      blob = await new Promise((r) => canvas.toBlob(r, 'image/jpeg', 0.82));
      const dt = new DataTransfer(); dt.items.add(new File([blob], 'meter.jpg', { type: 'image/jpeg' }));
      $('photoupload').files = dt.files;
      $('ocrtools').style.display = 'flex';
      runOCR();
    };
    img.src = url;
  });

  // drag to select the digit window
  function pos(e) {
    const r = canvas.getBoundingClientRect();
    return { x: (e.clientX - r.left) * canvas.width / r.width, y: (e.clientY - r.top) * canvas.height / r.height };
  }
  canvas.addEventListener('pointerdown', (e) => { drag = pos(e); sel = { x: drag.x, y: drag.y, w: 0, h: 0 }; canvas.setPointerCapture(e.pointerId); });
  canvas.addEventListener('pointermove', (e) => {
    if (!drag) return; const p = pos(e);
    sel = { x: Math.min(drag.x, p.x), y: Math.min(drag.y, p.y), w: Math.abs(p.x - drag.x), h: Math.abs(p.y - drag.y) }; draw();
  });
  canvas.addEventListener('pointerup', () => { drag = null; if (sel && sel.w > 20 && sel.h > 10) runOCR(); });
  $('rerun').addEventListener('click', runOCR);

  // Build OCR-friendly images from the photo (or the selected box):
  //  - 'plain': grayscale + contrast stretch
  //  - 'bright' / 'dark': local threshold that keeps strokes brighter / darker than their surroundings
  //    (handles white digits on black drums and black digits on white faces), then drops blobs that are
  //    not digit-shaped (frames, borders, big labels) so Tesseract sees only the digits.
  function prepared(mode) {
    const src = (sel && sel.w > 20 && sel.h > 10) ? sel : { x: 0, y: 0, w: canvas.width, h: canvas.height };
    const scale = Math.max(0.5, Math.min(4, 1000 / src.w));
    const c = document.createElement('canvas'); c.width = Math.round(src.w * scale); c.height = Math.round(src.h * scale);
    const x = c.getContext('2d');
    x.drawImage(img, src.x * img.width / canvas.width, src.y * img.height / canvas.height,
      src.w * img.width / canvas.width, src.h * img.height / canvas.height, 0, 0, c.width, c.height);
    const W = c.width, H = c.height, d = x.getImageData(0, 0, W, H), a = d.data;
    const g = new Float32Array(W * H); let lo = 255, hi = 0;
    for (let i = 0, j = 0; i < a.length; i += 4, j++) { const v = 0.299 * a[i] + 0.587 * a[i + 1] + 0.114 * a[i + 2]; g[j] = v; if (v < lo) lo = v; if (v > hi) hi = v; }
    const rng = Math.max(1, hi - lo);
    for (let j = 0; j < g.length; j++) g[j] = (g[j] - lo) * 255 / rng;
    const ink = new Uint8Array(W * H);
    if (mode === 'plain') {
      for (let j = 0; j < g.length; j++) ink[j] = g[j] < 128 ? 1 : 0;
      for (let i = 0, j = 0; i < a.length; i += 4, j++) a[i] = a[i + 1] = a[i + 2] = g[j];
      x.putImageData(d, 0, 0); return c;
    }
    // integral image for local mean
    const I = new Float64Array((W + 1) * (H + 1));
    for (let y = 1; y <= H; y++) { let row = 0; for (let xx = 1; xx <= W; xx++) { row += g[(y - 1) * W + xx - 1]; I[y * (W + 1) + xx] = I[(y - 1) * (W + 1) + xx] + row; } }
    const r = Math.max(8, Math.round(Math.min(W, H) / 8)), k = 25;
    for (let y = 0; y < H; y++) for (let xx = 0; xx < W; xx++) {
      const x0 = Math.max(0, xx - r), x1 = Math.min(W, xx + r + 1), y0 = Math.max(0, y - r), y1 = Math.min(H, y + r + 1);
      const m = (I[y1 * (W + 1) + x1] - I[y0 * (W + 1) + x1] - I[y1 * (W + 1) + x0] + I[y0 * (W + 1) + x0]) / ((x1 - x0) * (y1 - y0));
      const v = g[y * W + xx];
      ink[y * W + xx] = mode === 'bright' ? (v > m + k ? 1 : 0) : (v < m - k ? 1 : 0);
    }
    // connected components: keep digit-like blobs only
    const keep = new Uint8Array(W * H), seen = new Uint8Array(W * H), stack = new Int32Array(W * H);
    const cropped = !!(sel && sel.w > 20 && sel.h > 10);
    for (let s0 = 0; s0 < W * H; s0++) {
      if (!ink[s0] || seen[s0]) continue;
      let sp = 0, n = 0, minx = W, maxx = 0, miny = H, maxy = 0; stack[sp++] = s0; seen[s0] = 1;
      const pts = [];
      while (sp) {
        const p = stack[--sp], px = p % W, py = (p / W) | 0; pts.push(p); n++;
        if (px < minx) minx = px; if (px > maxx) maxx = px; if (py < miny) miny = py; if (py > maxy) maxy = py;
        const nb = [p - 1, p + 1, p - W, p + W];
        for (let t = 0; t < 4; t++) { const q = nb[t]; if (q < 0 || q >= W * H) continue; if ((t === 0 && px === 0) || (t === 1 && px === W - 1)) continue; if (ink[q] && !seen[q]) { seen[q] = 1; stack[sp++] = q; } }
      }
      const bw = maxx - minx + 1, bh = maxy - miny + 1;
      const touches = minx === 0 || miny === 0 || maxx === W - 1 || maxy === H - 1;
      const okH = cropped ? (bh >= 0.2 * H && bh <= 0.95 * H) : (bh >= 0.02 * H && bh <= 0.3 * H);
      if (okH && !touches && bw <= 0.35 * W && bw <= 1.5 * bh && n > 30) for (const p of pts) keep[p] = 1;
    }
    for (let i = 0, j = 0; i < a.length; i += 4, j++) { const v = keep[j] ? 0 : 255; a[i] = a[i + 1] = a[i + 2] = v; }
    x.putImageData(d, 0, 0);
    return c;
  }

  function candidates(text) {
    const out = new Set();
    const add = (t) => { if (/^\d+(\.\d{1,3})?$/.test(t) && t.replace('.', '').length >= 3) out.add(t); };
    text.replace(/[oO]/g, '0').replace(/[lI|]/g, '1').split(/\n/).forEach((line) => {
      const toks = line.trim().split(/\s+/).filter(Boolean);
      toks.forEach(add);
      // odometer drums are often read as separate digits: join runs of short numeric tokens
      let run = '';
      toks.forEach((t) => {
        if (/^\d{1,2}$/.test(t)) run += t; else { if (run.length >= 3) add(run); run = ''; }
      });
      if (run.length >= 3) add(run);
    });
    return [...out];
  }

  function rank(list) {
    const p = num(prevIn ? prevIn.value : C.prev) || 0;
    // a misread extra leading digit is common: also try the number trimmed to the previous reading's length
    const dp = String(Math.floor(p)).length, extra = [];
    list.forEach((t) => { const ip = t.split('.')[0]; if (p > 0 && ip.length > dp) for (let L = dp; L <= dp + 1 && L < ip.length; L++) extra.push({ t: ip.slice(-L), penalty: 0.5 }); });
    list = list.map((t) => ({ t, penalty: 0 })).concat(extra);
    const expected = C.avg > 0 ? C.avg : null;
    const seenT = new Set();
    return list.filter((o) => { const k = o.t.replace(/^0+(?=\d)/, ''); if (seenT.has(k)) return false; seenT.add(k); return true; }).map((o) => {
      const t = o.t; let v = parseFloat(t), score;
      if (v >= p) {
        const d = v - p;
        score = expected ? Math.abs(d - expected) / Math.max(1, expected) : d / Math.max(1, p);
        if (expected && d > 10 * expected) score += 5;
      } else {
        score = 100 + (p - v);   // below previous: unlikely
      }
      const digitsPrev = String(Math.floor(p)).length, digitsV = String(Math.floor(v)).length;
      if (p > 0 && Math.abs(digitsV - digitsPrev) > 1) score += 50;
      return { t: t.replace(/^0+(?=\d)/, ''), v, score: score + o.penalty };
    }).sort((a, b) => a.score - b.score);
  }

  function showChips(ranked, source) {
    chips.innerHTML = '';
    ranked.slice(0, 6).forEach((c, i) => {
      const b = document.createElement('button'); b.type = 'button'; b.className = 'chip' + (i === 0 ? ' best' : '');
      b.textContent = c.t; b.onclick = () => { valueIn.value = c.t; checkUsage(); [...chips.children].forEach(x => x.classList.remove('best')); b.classList.add('best'); };
      chips.appendChild(b);
    });
    if (ranked.length) {
      const doubtful = ranked[0].score >= 50;
      $('ocr_value').value = ranked[0].t; $('ocr_source').value = source;
      if (!doubtful) { valueIn.value = ranked[0].t; } else { valueIn.value = ''; chips.firstChild && chips.firstChild.classList.remove('best'); }
      checkUsage();
      status.textContent = (source === 'ai' ? 'AI' : 'OCR') + (doubtful
        ? ' could not find a likely reading. Drag a box around the counter digits, tap a number below, or type the value.'
        : ' suggestion filled in. Check it against the photo, tap another number, or type the correct value.');
      status.className = 'small ' + (doubtful ? 'warn' : 'muted');
    }
  }

  async function runOCR() {
    if (!img) return;
    status.textContent = 'Reading digits… (first time can take ~10 s while the reader loads)';
    try {
      if (!worker) {
        worker = await Tesseract.createWorker('eng', 1, {
          workerPath: '/static/ocr/worker.min.js', corePath: '/static/ocr/core', langPath: '/static/ocr/lang',
        });
        await worker.setParameters({ tessedit_char_whitelist: '0123456789. ', tessedit_pageseg_mode: '6' });
      }
      const texts = [];
      const cropped = !!(sel && sel.w > 20 && sel.h > 10);
      await worker.setParameters({ tessedit_pageseg_mode: cropped ? '7' : '11' });
      for (const mode of ['bright', 'dark', 'plain']) {
        const { data } = await worker.recognize(prepared(mode));
        texts.push(data.text || '');
      }
      const list = [...new Set(texts.flatMap(candidates))];
      if (!list.length) { status.textContent = 'No number found. Drag a box around the digits, or type the reading.'; chips.innerHTML = ''; return; }
      showChips(rank(list), 'ocr');
    } catch (err) {
      console.error(err); status.textContent = 'Photo reader unavailable on this device. Please type the reading.';
    }
  }

  const aiBtn = $('aibtn');
  if (aiBtn) aiBtn.addEventListener('click', async () => {
    if (!blob) return;
    status.textContent = 'Asking AI…';
    const fd = new FormData(); fd.append('photo', blob, 'meter.jpg'); fd.append('utility', C.utility); fd.append('prev', prevIn ? prevIn.value : C.prev);
    try {
      const r = await fetch('/api/ai-read', { method: 'POST', body: fd, headers: { 'X-CSRF': C.csrf } }); const j = await r.json();
      if (j.ok) showChips([{ t: j.value, v: parseFloat(j.value), score: 0 }], 'ai');
      else status.textContent = 'AI could not read it: ' + j.error;
    } catch (e) { status.textContent = 'AI request failed.'; }
  });
})();
