/* High-DPI astronomical Canvas chart engine for Mega Rhexas v2 */
window.RhexasCharts = (() => {
  function prepCanvas(canvas) {
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(240, Math.floor(rect.width || canvas.clientWidth || 400));
    const h = Math.max(120, Math.floor(Number(canvas.getAttribute("height")) || rect.height || 180));
    if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#060b16";
    ctx.fillRect(0, 0, w, h);
    return { ctx, w, h };
  }

  function drawAxes(ctx, pad, w, h, xLabel, yLabel) {
    ctx.strokeStyle = "#1c2b47";
    ctx.lineWidth = 1;
    ctx.strokeRect(pad.l, pad.t, w - pad.l - pad.r, h - pad.t - pad.b);
    ctx.fillStyle = "#64748b";
    ctx.font = "10px ui-monospace, Consolas, monospace";
    if (xLabel) {
      ctx.textAlign = "center";
      ctx.fillText(xLabel, pad.l + (w - pad.l - pad.r) / 2, h - 4);
    }
    if (yLabel) {
      ctx.save();
      ctx.translate(11, pad.t + (h - pad.t - pad.b) / 2);
      ctx.rotate(-Math.PI / 2);
      ctx.textAlign = "center";
      ctx.fillText(yLabel, 0, 0);
      ctx.restore();
    }
  }

  function bounds(arr, fallbackMin, fallbackMax) {
    let mn = Infinity, mx = -Infinity;
    for (let i = 0; i < arr.length; i++) {
      const v = arr[i];
      if (Number.isFinite(v)) {
        if (v < mn) mn = v;
        if (v > mx) mx = v;
      }
    }
    if (!Number.isFinite(mn) || !Number.isFinite(mx)) return [fallbackMin, fallbackMax];
    if (mx - mn < 1e-9) return [mn - 0.001, mx + 0.001];
    const span = mx - mn;
    return [mn - span * 0.08, mx + span * 0.08];
  }

  function drawEmpty(canvas, msg) {
    const { ctx, w, h } = prepCanvas(canvas);
    ctx.fillStyle = "#64748b";
    ctx.font = "12px ui-monospace, Consolas, monospace";
    ctx.textAlign = "center";
    ctx.fillText(msg || "No data", w / 2, h / 2);
  }

  function drawLineSeries(canvas, xs, ys, opts = {}) {
    if (!xs || !ys || xs.length < 2) return drawEmpty(canvas, opts.emptyMsg || "Waiting for data…");
    const { ctx, w, h } = prepCanvas(canvas);
    const pad = { l: 46, r: 10, t: 10, b: 22 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;

    const useLogX = Boolean(opts.logX);
    const xVals = useLogX ? xs.map(v => Math.log10(Math.max(v, 1e-4))) : xs;
    const [xmin, xmax] = bounds(xVals, 0, 1);
    const [ymin, ymax] = opts.yRange || bounds(ys, 0.99, 1.01);
    const sx = v => pad.l + ((v - xmin) / (xmax - xmin)) * pw;
    const sy = v => pad.t + ph - ((v - ymin) / (ymax - ymin)) * ph;

    // Horizontal guide lines
    ctx.strokeStyle = "rgba(30,45,74,0.55)";
    ctx.fillStyle = "#64748b";
    ctx.font = "9.5px ui-monospace, Consolas, monospace";
    ctx.textAlign = "right";
    for (let i = 0; i <= 3; i++) {
      const val = ymin + (ymax - ymin) * (i / 3);
      const y = sy(val);
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(w - pad.r, y);
      ctx.stroke();
      ctx.fillText(opts.yFmt ? opts.yFmt(val) : val.toFixed(4), pad.l - 4, y + 3);
    }

    if (opts.peakX != null) {
      const px = sx(useLogX ? Math.log10(Math.max(opts.peakX, 1e-4)) : opts.peakX);
      ctx.strokeStyle = "rgba(244, 63, 94, 0.7)";
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(px, pad.t);
      ctx.lineTo(px, h - pad.b);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    if (opts.mode === "line") {
      ctx.strokeStyle = opts.color || "#38bdf8";
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      for (let i = 0; i < xVals.length; i++) {
        const x = sx(xVals[i]), y = sy(ys[i]);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.stroke();
    } else {
      ctx.fillStyle = opts.color || "#38bdf8";
      for (let i = 0; i < xVals.length; i++) {
        ctx.fillRect(sx(xVals[i]) - 1, sy(ys[i]) - 1, 2.2, 2.2);
      }
    }

    drawAxes(ctx, pad, w, h, opts.xLabel || "", opts.yLabel || "");
  }

  function drawPhaseFold(canvas, fold, opts = {}) {
    if (!fold || (!fold.odd_h.length && !fold.even_h.length && !fold.bin_h.length)) {
      return drawEmpty(canvas, "No phase-folded points");
    }
    const { ctx, w, h } = prepCanvas(canvas);
    const pad = { l: 50, r: 14, t: 14, b: 26 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;

    const winH = opts.winHours || 4.0;
    const allY = [...fold.odd_f, ...fold.even_f, ...fold.bin_f];
    const [ymin, ymax] = bounds(allY, 0.995, 1.005);
    const sx = x => pad.l + ((x + winH) / (2 * winH)) * pw;
    const sy = y => pad.t + ph - ((y - ymin) / (ymax - ymin)) * ph;

    // Transit duration shading
    if (opts.durationHours > 0) {
      const x1 = sx(-0.5 * opts.durationHours);
      const x2 = sx(0.5 * opts.durationHours);
      ctx.fillStyle = "rgba(56, 189, 248, 0.10)";
      ctx.fillRect(x1, pad.t, Math.max(2, x2 - x1), ph);
    }

    // Gridlines
    ctx.strokeStyle = "rgba(30,45,74,0.55)";
    ctx.fillStyle = "#64748b";
    ctx.font = "10px ui-monospace, Consolas, monospace";
    ctx.textAlign = "right";
    for (let i = 0; i <= 4; i++) {
      const val = ymin + (ymax - ymin) * (i / 4);
      const y = sy(val);
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(w - pad.r, y);
      ctx.stroke();
      ctx.fillText(val.toFixed(4), pad.l - 5, y + 3);
    }

    // Baseline 1.0 line
    if (1.0 >= ymin && 1.0 <= ymax) {
      ctx.strokeStyle = "rgba(148,163,184,0.35)";
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(pad.l, sy(1.0));
      ctx.lineTo(w - pad.r, sy(1.0));
      ctx.stroke();
      ctx.setLineDash([]);
    }

    // Optional secondary eclipse binned overlay
    if (opts.showSecondary && fold.sec_h && fold.sec_h.length > 2) {
      ctx.strokeStyle = "rgba(244, 63, 94, 0.7)";
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      for (let i = 0; i < fold.sec_h.length; i++) {
        const x = sx(fold.sec_h[i]), y = sy(fold.sec_f[i]);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }

    // Odd transits (cyan) & Even transits (amber)
    ctx.fillStyle = "rgba(56, 189, 248, 0.55)";
    for (let i = 0; i < fold.odd_h.length; i++) {
      ctx.beginPath();
      ctx.arc(sx(fold.odd_h[i]), sy(fold.odd_f[i]), 1.7, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.fillStyle = "rgba(251, 191, 36, 0.55)";
    for (let i = 0; i < fold.even_h.length; i++) {
      ctx.beginPath();
      ctx.arc(sx(fold.even_h[i]), sy(fold.even_f[i]), 1.7, 0, Math.PI * 2);
      ctx.fill();
    }

    // Binned median curve (emerald)
    if (fold.bin_h.length > 1) {
      ctx.strokeStyle = "#34d399";
      ctx.lineWidth = 2.0;
      ctx.beginPath();
      for (let i = 0; i < fold.bin_h.length; i++) {
        const x = sx(fold.bin_h[i]), y = sy(fold.bin_f[i]);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.stroke();
      ctx.fillStyle = "#34d399";
      for (let i = 0; i < fold.bin_h.length; i++) {
        ctx.beginPath();
        ctx.arc(sx(fold.bin_h[i]), sy(fold.bin_f[i]), 2.6, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    // X-axis ticks
    ctx.fillStyle = "#64748b";
    ctx.textAlign = "center";
    for (let i = -2; i <= 2; i++) {
      const hVal = (winH * i) / 2;
      ctx.fillText(`${hVal.toFixed(1)}h`, sx(hVal), h - 12);
    }

    drawAxes(ctx, pad, w, h, "Hours from Mid-Transit", "Rel. Flux");
  }

  function drawTimeline(canvas, timeline) {
    if (!timeline || !timeline.sectors || !timeline.sectors.length) {
      return drawEmpty(canvas, "No timeline data");
    }
    const { ctx, w, h } = prepCanvas(canvas);
    const pad = { l: 48, r: 10, t: 12, b: 22 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;

    // Stitch sectors side-by-side in visual slots so multi-year gaps don't squash sectors to 1px!
    const secs = timeline.sectors;
    const gapPx = 6;
    const slotW = (pw - gapPx * (secs.length - 1)) / secs.length;
    const allF = secs.flatMap(s => s.f);
    const [ymin, ymax] = bounds(allF, 0.99, 1.01);
    const sy = v => pad.t + ph - ((v - ymin) / (ymax - ymin)) * ph;

    secs.forEach((sec, idx) => {
      const x0 = pad.l + idx * (slotW + gapPx);
      const tmin = sec.t_min, tmax = Math.max(sec.t_max, tmin + 0.1);
      const sx = t => x0 + ((t - tmin) / (tmax - tmin)) * slotW;

      ctx.fillStyle = "rgba(17, 27, 48, 0.55)";
      ctx.fillRect(x0, pad.t, slotW, ph);

      // Transit vertical ticks falling in this sector
      ctx.strokeStyle = "rgba(244, 63, 94, 0.35)";
      ctx.lineWidth = 1;
      for (const tm of timeline.transit_times || []) {
        if (tm >= tmin && tm <= tmax) {
          const tx = sx(tm);
          ctx.beginPath();
          ctx.moveTo(tx, pad.t);
          ctx.lineTo(tx, pad.t + ph);
          ctx.stroke();
        }
      }

      // Flux points
      ctx.fillStyle = "#38bdf8";
      for (let i = 0; i < sec.t.length; i++) {
        ctx.fillRect(sx(sec.t[i]) - 0.8, sy(sec.f[i]) - 0.8, 1.8, 1.8);
      }

      // Sector label
      ctx.fillStyle = "#94a3b8";
      ctx.font = "9.5px ui-monospace, Consolas, monospace";
      ctx.textAlign = "center";
      ctx.fillText(`S${sec.sector}`, x0 + slotW / 2, h - 8);
    });

    ctx.fillStyle = "#64748b";
    ctx.font = "9.5px ui-monospace, Consolas, monospace";
    ctx.textAlign = "right";
    ctx.fillText(ymax.toFixed(4), pad.l - 4, pad.t + 8);
    ctx.fillText(ymin.toFixed(4), pad.l - 4, pad.t + ph);
    drawAxes(ctx, pad, w, h, "", "Rel. Flux");
  }

  function drawTransitStack(canvas, transits, depthPpm) {
    if (!transits || !transits.length) return drawEmpty(canvas, "No individual transits available");
    const { ctx, w, h } = prepCanvas(canvas);
    const pad = { l: 58, r: 10, t: 10, b: 22 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;

    const n = transits.length;
    const rowH = ph / n;
    const maxH = Math.max(2.5, ...transits.flatMap(tr => tr.hours.map(Math.abs)));
    const sx = hr => pad.l + ((hr + maxH) / (2 * maxH)) * pw;
    const depth = Math.max((depthPpm || 1000) * 1e-6, 0.0015);
    const halfSpan = depth * 1.4;

    // Mid-transit vertical guide
    ctx.strokeStyle = "rgba(244, 63, 94, 0.45)";
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(sx(0), pad.t);
    ctx.lineTo(sx(0), pad.t + ph);
    ctx.stroke();
    ctx.setLineDash([]);

    transits.forEach((tr, i) => {
      const cy = pad.t + rowH * (i + 0.5);
      const sy = f => cy - ((f - 1.0) / halfSpan) * (rowH * 0.42);
      ctx.strokeStyle = "rgba(30,45,74,0.6)";
      ctx.beginPath();
      ctx.moveTo(pad.l, cy);
      ctx.lineTo(w - pad.r, cy);
      ctx.stroke();

      ctx.fillStyle = tr.is_odd ? "#38bdf8" : "#fbbf24";
      for (let k = 0; k < tr.hours.length; k++) {
        ctx.beginPath();
        ctx.arc(sx(tr.hours[k]), sy(tr.flux[k]), 1.7, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.fillStyle = "#94a3b8";
      ctx.font = "9.5px ui-monospace, Consolas, monospace";
      ctx.textAlign = "right";
      ctx.fillText(`S${tr.sector} #${tr.epoch}`, pad.l - 5, cy + 3);
    });

    drawAxes(ctx, pad, w, h, "Hours from Mid-Transit", "");
  }

  function drawAperture(canvas, grid) {
    if (!grid || !grid.length) return drawEmpty(canvas, "No SPOC pixel aperture mask");
    const { ctx, w, h } = prepCanvas(canvas);
    const rows = grid.length;
    const cols = grid[0].length;
    const size = Math.min((w - 24) / cols, (h - 24) / rows);
    const ox = (w - size * cols) / 2;
    const oy = (h - size * rows) / 2;

    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        const val = grid[rows - 1 - r][c]; // flip Y so north/row increases upward
        const inAp = (val & 2) !== 0;
        const hasPix = val > 0;
        ctx.fillStyle = inAp ? "rgba(56, 189, 248, 0.80)" : hasPix ? "rgba(30, 58, 108, 0.55)" : "#0b1222";
        ctx.fillRect(ox + c * size + 1, oy + r * size + 1, size - 2, size - 2);
        ctx.strokeStyle = inAp ? "#7dd3fc" : "#1e2d4a";
        ctx.strokeRect(ox + c * size + 1, oy + r * size + 1, size - 2, size - 2);
      }
    }
  }

  function drawGaiaRadar(canvas, contaminants, maxArcsec = 42) {
    const { ctx, w, h } = prepCanvas(canvas);
    const cx = w / 2, cy = h / 2;
    const radius = Math.min(w, h) / 2 - 18;
    const scale = radius / maxArcsec;

    // 42" outer ring & 21" TESS pixel ring
    [42, 21].forEach((arc, idx) => {
      ctx.strokeStyle = idx === 1 ? "rgba(56, 189, 248, 0.45)" : "rgba(100, 116, 139, 0.35)";
      ctx.setLineDash(idx === 1 ? [4, 3] : []);
      ctx.beginPath();
      ctx.arc(cx, cy, arc * scale, 0, Math.PI * 2);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "#64748b";
      ctx.font = "9.5px ui-monospace, Consolas, monospace";
      ctx.textAlign = "left";
      ctx.fillText(`${arc}"`, cx + arc * scale * 0.72, cy - arc * scale * 0.72);
    });

    // Crosshair
    ctx.strokeStyle = "rgba(30, 45, 74, 0.7)";
    ctx.beginPath();
    ctx.moveTo(cx - radius, cy); ctx.lineTo(cx + radius, cy);
    ctx.moveTo(cx, cy - radius); ctx.lineTo(cx, cy + radius);
    ctx.stroke();

    // Target star at center
    ctx.fillStyle = "#34d399";
    ctx.beginPath();
    ctx.arc(cx, cy, 4.5, 0, Math.PI * 2);
    ctx.fill();

    // Blend-risk neighbors (deterministic angle from source_id hash since cone summary stores sep)
    const list = contaminants || [];
    list.forEach((nb, i) => {
      const ang = ((i * 2.39996) + 0.5) % (Math.PI * 2);
      const rPx = Math.min(radius - 4, nb.sep_arcsec * scale);
      const nx = cx + Math.cos(ang) * rPx;
      const ny = cy + Math.sin(ang) * rPx;
      ctx.fillStyle = "#f43f5e";
      ctx.beginPath();
      ctx.arc(nx, ny, 4, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = "#fecdd3";
      ctx.font = "9.5px ui-monospace, Consolas, monospace";
      ctx.textAlign = "center";
      ctx.fillText(`${nb.sep_arcsec}" (${nb.delta_mag >= 0 ? "+" : ""}${nb.delta_mag})`, nx, ny - 7);
    });

    if (!list.length) {
      ctx.fillStyle = "#34d399";
      ctx.font = "10.5px ui-monospace, Consolas, monospace";
      ctx.textAlign = "center";
      ctx.fillText("No bright blend neighbors within 42\"", cx, h - 7);
    }
  }

  function drawSkyMap(canvas, points, activeTic) {
    const { ctx, w, h } = prepCanvas(canvas);
    const pad = { l: 34, r: 12, t: 14, b: 22 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;

    // RA 0..360 -> left..right, Dec -90..+90 -> bottom..top
    const sx = ra => pad.l + (ra / 360.0) * pw;
    const sy = dec => pad.t + ph - ((dec + 90.0) / 180.0) * ph;

    // Celestial graticule
    ctx.strokeStyle = "rgba(30, 45, 74, 0.55)";
    ctx.fillStyle = "#64748b";
    ctx.font = "9.5px ui-monospace, Consolas, monospace";
    for (let dec = -60; dec <= 60; dec += 30) {
      const y = sy(dec);
      ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
      ctx.textAlign = "right";
      ctx.fillText(`${dec > 0 ? "+" : ""}${dec}°`, pad.l - 4, y + 3);
    }
    for (let ra = 0; ra <= 360; ra += 60) {
      const x = sx(ra);
      ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, h - pad.b); ctx.stroke();
      ctx.textAlign = "center";
      ctx.fillText(`${ra}°`, x, h - 7);
    }

    const hitSpots = [];
    for (const pt of points || []) {
      const x = sx(pt.ra), y = sy(pt.dec);
      const hasDet = pt.latest_det_id != null;
      const isArch = (pt.n_sectors || 0) > 0;

      if (hasDet) {
        const isClean = pt.best_verdict === "candidate" || pt.best_verdict === "known_confirmed";
        ctx.fillStyle = isClean ? "#34d399" : "#fbbf24";
        ctx.beginPath();
        ctx.moveTo(x, y - 5); ctx.lineTo(x + 5, y); ctx.lineTo(x, y + 5); ctx.lineTo(x - 5, y);
        ctx.closePath();
        ctx.fill();
        hitSpots.push({ x, y, pt });
      } else if (isArch) {
        ctx.fillStyle = "#38bdf8";
        ctx.beginPath();
        ctx.arc(x, y, 2.8, 0, Math.PI * 2);
        ctx.fill();
      } else {
        ctx.fillStyle = "rgba(100, 116, 139, 0.65)";
        ctx.fillRect(x - 1.2, y - 1.2, 2.4, 2.4);
      }

      if (activeTic && Number(pt.tic) === Number(activeTic)) {
        ctx.strokeStyle = "#f43f5e";
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.arc(x, y, 9, 0, Math.PI * 2);
        ctx.stroke();
      }
    }

    drawAxes(ctx, pad, w, h, "Right Ascension (deg)", "Dec");
    return hitSpots;
  }

  function drawTpfDiff(canvas, tpf) {
    if (!tpf || !tpf.oob_image || !tpf.diff_image) {
      return drawEmpty(canvas, "Click 'Run TPF Pixel Diff' to fetch SPOC pixel cube & check on-target location");
    }
    const { ctx, w, h } = prepCanvas(canvas);
    const pad = 16;
    const panelW = Math.floor((w - pad * 3) / 2);
    const panelH = h - 34;

    function drawHeatmap(img, ap, ox, oy, pw, ph, title, cmap) {
      const rows = img.length, cols = img[0].length;
      const cell = Math.min(pw / cols, ph / rows);
      const gx = ox + (pw - cell * cols) / 2;
      const gy = oy + (ph - cell * rows) / 2;

      const flat = img.flat().filter(Number.isFinite);
      const mn = Math.min(...flat), mx = Math.max(...flat);
      const span = Math.max(mx - mn, 1e-6);

      for (let r = 0; r < rows; r++) {
        for (let c = 0; c < cols; c++) {
          const v = img[rows - 1 - r][c];
          const t = Math.max(0, Math.min(1, (v - mn) / span));
          if (cmap === "diff") {
            const rr = Math.round(15 + 235 * Math.pow(t, 0.75));
            const gg = Math.round(25 + 165 * Math.pow(t, 1.2));
            const bb = Math.round(55 + 190 * (1 - t) * 0.45);
            ctx.fillStyle = `rgb(${rr},${gg},${bb})`;
          } else {
            const rr = Math.round(10 + 70 * t);
            const gg = Math.round(24 + 170 * Math.pow(t, 0.8));
            const bb = Math.round(50 + 205 * Math.pow(t, 0.7));
            ctx.fillStyle = `rgb(${rr},${gg},${bb})`;
          }
          ctx.fillRect(gx + c * cell, gy + r * cell, cell - 0.5, cell - 0.5);

          if (ap && ap[rows - 1 - r] && (ap[rows - 1 - r][c] & 2)) {
            ctx.strokeStyle = "rgba(255,255,255,0.45)";
            ctx.lineWidth = 1;
            ctx.strokeRect(gx + c * cell + 0.5, gy + r * cell + 0.5, cell - 1.5, cell - 1.5);
          }
        }
      }

      // Crosshairs: target PSF (emerald) vs difference peak (rose)
      const toPx = (row, col) => [gx + (col + 0.5) * cell, gy + (rows - 1 - row + 0.5) * cell];
      const [tx, ty] = toPx(tpf.target_row, tpf.target_col);
      const [dx, dy] = toPx(tpf.diff_row, tpf.diff_col);

      ctx.strokeStyle = "#34d399";
      ctx.lineWidth = 1.8;
      ctx.beginPath(); ctx.moveTo(tx - 6, ty); ctx.lineTo(tx + 6, ty); ctx.moveTo(tx, ty - 6); ctx.lineTo(tx, ty + 6); ctx.stroke();

      ctx.strokeStyle = "#f43f5e";
      ctx.lineWidth = 1.8;
      ctx.beginPath(); ctx.arc(dx, dy, 5.5, 0, Math.PI * 2); ctx.stroke();

      ctx.fillStyle = "#cbd5e1";
      ctx.font = "10.5px ui-monospace, Consolas, monospace";
      ctx.textAlign = "center";
      ctx.fillText(title, ox + pw / 2, oy + ph + 14);
    }

    drawHeatmap(tpf.oob_image, tpf.aperture_grid, pad, 10, panelW, panelH, "Out-of-Transit Star Image (+ Target)", "oob");
    drawHeatmap(tpf.snr_image || tpf.diff_image, tpf.aperture_grid, pad * 2 + panelW, 10, panelW, panelH, "Transit Diff SNR (○ Dip Origin)", "diff");
  }

  function drawGuideExamples() {
    // Deterministic seeded noise so reference plots look realistic and never jitter
    function mkRng(seed) {
      let s = seed >>> 0;
      return () => {
        s = (s * 1664525 + 1013904223) >>> 0;
        return (s / 4294967296) - 0.5;
      };
    }

    function synthFold(shapeFn, opts = {}) {
      const rng = mkRng(opts.seed || 42);
      const winH = opts.winH || 4.0;
      const odd_h = [], odd_f = [], even_h = [], even_f = [], bin_h = [], bin_f = [], sec_h = [], sec_f = [];
      for (let i = 0; i < 140; i++) {
        const h = -winH + (2 * winH * i) / 139;
        const n1 = (rng() + rng()) * (opts.noise || 0.0007);
        const n2 = (rng() + rng()) * (opts.noise || 0.0007);
        const yOdd = shapeFn(h, true) + n1;
        const yEven = shapeFn(h, false) + n2;
        odd_h.push(h); odd_f.push(yOdd);
        even_h.push(h + 0.02); even_f.push(yEven);
      }
      for (let i = 0; i < 41; i++) {
        const h = -winH + (2 * winH * i) / 40;
        bin_h.push(h);
        bin_f.push(0.5 * (shapeFn(h, true) + shapeFn(h, false)));
        if (opts.secFn) {
          sec_h.push(h);
          sec_f.push(opts.secFn(h));
        }
      }
      return { odd_h, odd_f, even_h, even_f, bin_h, bin_f, sec_h, sec_f };
    }

    // 1. U-shaped planet vs V-shaped grazing EB
    const uShape = (h) => {
      const a = Math.abs(h);
      if (a <= 0.75) return 0.9965;
      if (a <= 1.1) return 1.0 - 0.0035 * Math.cos(((a - 0.75) / 0.35) * (Math.PI / 2));
      return 1.0;
    };
    const vShape = (h) => {
      const a = Math.abs(h);
      if (a >= 1.2) return 1.0;
      return 1.0 - 0.018 * (1.0 - a / 1.2);
    };
    const elU = document.getElementById("cvExUShape");
    if (elU) drawPhaseFold(elU, synthFold(uShape, { seed: 11 }), { winHours: 4.0, durationHours: 2.1 });
    const elV = document.getElementById("cvExVShape");
    if (elV) drawPhaseFold(elV, synthFold(vShape, { seed: 22, noise: 0.0014 }), { winHours: 4.0, durationHours: 2.1 });

    // 2. Odd/Even match vs mismatch
    const elOeGood = document.getElementById("cvExOddEvenGood");
    if (elOeGood) drawPhaseFold(elOeGood, synthFold(uShape, { seed: 33 }), { winHours: 4.0, durationHours: 2.1 });
    const oeBad = (h, isOdd) => {
      const base = 1.0 - uShape(h);
      return 1.0 - base * (isOdd ? 1.85 : 0.75);
    };
    const elOeBad = document.getElementById("cvExOddEvenBad");
    if (elOeBad) drawPhaseFold(elOeBad, synthFold(oeBad, { seed: 44 }), { winHours: 4.0, durationHours: 2.1 });

    // 3. Secondary eclipse & starspot modulation
    const secDip = (h) => {
      const a = Math.abs(h);
      return a < 1.0 ? 1.0 - 0.0024 * (1.0 - a / 1.0) : 1.0;
    };
    const elSec = document.getElementById("cvExSecondary");
    if (elSec) drawPhaseFold(elSec, synthFold(uShape, { seed: 55, secFn: secDip }), { winHours: 4.0, durationHours: 2.1, showSecondary: true });

    const spotWave = (h) => 1.0 - 0.0042 * Math.cos((h / 4.0) * Math.PI * 0.9);
    const spotSec = (h) => 1.0 + 0.0042 * Math.cos((h / 4.0) * Math.PI * 0.9);
    const elSpot = document.getElementById("cvExStarspot");
    if (elSpot) drawPhaseFold(elSpot, synthFold(spotWave, { seed: 66, noise: 0.0009, secFn: spotSec }), { winHours: 4.0, durationHours: 2.2, showSecondary: true });

    // 4. TPF Pixel Difference Image (On-Target vs Off-Target Blend)
    function synthTpf(offTarget) {
      const oob = [], snr = [], ap = [];
      const dr = offTarget ? 2.2 : 5.1;
      const dc = offTarget ? 8.1 : 5.2;
      for (let r = 0; r < 11; r++) {
        const ro = [], rs = [], ra = [];
        for (let c = 0; c < 11; c++) {
          const star = 1000 * Math.exp(-0.5 * ((r - 5) ** 2 + (c - 5) ** 2) / 1.25);
          const bg = 280 * Math.exp(-0.5 * ((r - 2) ** 2 + (c - 8) ** 2) / 1.25);
          ro.push(star + bg);
          rs.push(14 * Math.exp(-0.5 * ((r - dr) ** 2 + (c - dc) ** 2) / 1.1));
          ra.push(r >= 4 && r <= 6 && c >= 4 && c <= 6 ? 3 : 1);
        }
        oob.push(ro); snr.push(rs); ap.push(ra);
      }
      return {
        oob_image: oob, diff_image: snr, snr_image: snr, aperture_grid: ap,
        target_row: 5.0, target_col: 5.0, diff_row: dr, diff_col: dc,
      };
    }
    const elTpfG = document.getElementById("cvExTpfGood");
    if (elTpfG) drawTpfDiff(elTpfG, synthTpf(false));
    const elTpfB = document.getElementById("cvExTpfBad");
    if (elTpfB) drawTpfDiff(elTpfB, synthTpf(true));

    // 5. Gaia DR3 42" Neighbor Radar (Clean vs Blend Risk)
    const elGaiaG = document.getElementById("cvExGaiaGood");
    if (elGaiaG) drawGaiaRadar(elGaiaG, []);
    const elGaiaB = document.getElementById("cvExGaiaBad");
    if (elGaiaB) drawGaiaRadar(elGaiaB, [
      { sep_arcsec: 14.2, delta_mag: 1.8 },
      { sep_arcsec: 29.5, delta_mag: 3.1 },
    ]);
  }

  return {
    drawLineSeries,
    drawPhaseFold,
    drawTimeline,
    drawTransitStack,
    drawAperture,
    drawGaiaRadar,
    drawSkyMap,
    drawTpfDiff,
    drawGuideExamples,
  };
})();
