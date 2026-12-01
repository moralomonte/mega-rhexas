/* Mega Rhexas v2 — Mission Console & Interactive Candidate Workbench client */
(() => {
  const state = {
    activeTab: "mission",
    pauseVisuals: false,
    candidates: [],
    selectedId: null,
    selectSeq: 0,
    detail: null,
    periodMult: 1.0,
    showSecondary: false,
    skyPoints: [],
    skyHitSpots: [],
    activeScanTic: null,
    lastStarFrame: null,
    checksCount: 0,
    ws: null,
  };

  const $ = sel => document.querySelector(sel);
  const $$ = sel => Array.from(document.querySelectorAll(sel));

  function toast(msg) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  function fmtBytes(b) {
    let v = Number(b || 0);
    for (const u of ["B", "KB", "MB", "GB", "TB"]) {
      if (v < 1024 || u === "TB") return u === "B" ? `${Math.round(v)} B` : `${v.toFixed(1)} ${u}`;
      v /= 1024;
    }
    return "0 B";
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    return data;
  }

  // ---- Tabs ----
  function switchTab(name) {
    state.activeTab = name;
    $$(".tab").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
    $$(".tab-panel").forEach(p => p.classList.toggle("active", p.id === `tab-${name}`));
    if (name === "mission") {
      renderSky();
      if (state.lastStarFrame) renderLiveStar(state.lastStarFrame);
    } else if (name === "workbench") {
      loadCandidates().then(() => {
        if (!state.selectedId && state.candidates.length) selectCandidate(state.candidates[0].id);
        else if (state.detail) renderWorkbench(state.detail);
      });
    } else if (name === "archive") {
      loadTargets();
    } else if (name === "guide") {
      requestAnimationFrame(() => RhexasCharts.drawGuideExamples());
    }
  }
  $$(".tab").forEach(btn => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));

  // ---- Status & Job Controls ----
  function updateJobUI(job) {
    if (!job) return;
    const badge = $("#jobStatusBadge");
    badge.textContent = (job.status || "idle").toUpperCase();
    badge.className = `badge ${job.status || "idle"}`;
    $("#jobMessage").textContent = job.message || "Ready";
    const pct = job.total > 0 ? Math.min(100, Math.round((job.done / job.total) * 100)) : (job.status === "completed" ? 100 : 0);
    $("#jobProgressBar").style.width = `${pct}%`;

    const running = job.status === "running" || job.status === "stopping";
    $("#btnDiscover").disabled = running;
    $("#btnFetch").disabled = running;
    $("#btnSearch").disabled = running;
    if ($("#btnSingleTransit")) $("#btnSingleTransit").disabled = running;
    if ($("#btnAutopilot")) $("#btnAutopilot").disabled = running;
    $("#btnStop").disabled = !running;
    $("#logoSpin").classList.toggle("spinning", running);
  }

  async function refreshStatus() {
    try {
      const s = await api("/api/status");
      const st = s.stats;
      $("#diskLabel").textContent = `${s.disk_free_gb} GB free`;
      $("#kpiLc").textContent = st.lightcurves_ok.toLocaleString();
      const spocN = st.by_product?.spoc?.count || 0;
      const qlpN = st.by_product?.qlp?.count || 0;
      $("#kpiLcSub").textContent = `${spocN} SPOC · ${qlpN} QLP (${st.unique_sectors} sectors)`;

      $("#kpiMulti").textContent = `${st.multi_sector_tics} / ${st.unique_tics_archived}`;
      $("#kpiMultiSub").textContent = `${st.targets_total} catalog targets`;

      $("#kpiComp").textContent = s.compression_ratio > 0 ? `${s.compression_ratio}×` : "—";
      $("#kpiCompSub").textContent = `${fmtBytes(st.bytes_archive)} vs ${fmtBytes(st.bytes_raw_fits)} raw`;

      const detMap = st.detections_by_status || {};
      const totalHits = Object.values(detMap).reduce((a, b) => a + b, 0);
      const cleanHits = (detMap.candidate || 0) + (detMap.ambiguous || 0);
      $("#kpiHits").textContent = totalHits;
      $("#kpiHitsSub").textContent = `${cleanHits} new/ambiguous · ${detMap.known_confirmed || 0} confirmed`;
      $("#tabCandCount").textContent = totalHits;

      updateJobUI(s.job);
      if (s.telemetry?.stages) updateAllStages(s.telemetry.stages);
      if (s.telemetry?.checks?.length && state.checksCount === 0) {
        s.telemetry.checks.forEach(appendCheck);
      }
      if (s.telemetry?.logs?.length && !$("#logStream").children.length) {
        s.telemetry.logs.forEach(appendLog);
      }
      if (s.telemetry?.latest_star && !state.lastStarFrame) {
        state.lastStarFrame = s.telemetry.latest_star;
        renderLiveStar(state.lastStarFrame);
      }
    } catch (e) {
      console.error(e);
    }
  }

  function appendLog(ev) {
    const box = $("#logStream");
    const div = document.createElement("div");
    div.className = `log-line ${ev.level || "info"}`;
    const ts = (ev.ts || "").replace("T", " ").replace("Z", "");
    div.textContent = `[${ts}] ${ev.text}`;
    box.appendChild(div);
    while (box.children.length > 100) box.removeChild(box.firstChild);
    box.scrollTop = box.scrollHeight;
  }

  function updateStage(stage, stState, detail) {
    const el = document.querySelector(`.stage-step[data-stage="${stage}"]`);
    if (!el) return;
    el.className = `stage-step ${stState || "pending"}`;
    const d = el.querySelector(".st-detail");
    if (d) d.textContent = detail || (stState === "pending" ? "Waiting" : stState);
  }

  function updateAllStages(stages) {
    for (const [k, info] of Object.entries(stages || {})) {
      updateStage(k, info.state, info.detail);
    }
  }

  function appendCheck(ev) {
    const tbody = $("#checksFeedBody");
    if (!tbody) return;
    if (state.checksCount === 0) tbody.innerHTML = "";
    state.checksCount += 1;
    $("#checksCountBadge").textContent = `${state.checksCount} check${state.checksCount === 1 ? "" : "s"}`;

    const tr = document.createElement("tr");
    const outcome = String(ev.outcome || "done");
    const isHit = ["hit", "candidate", "on_target"].includes(outcome);
    tr.className = `${isHit ? "row-hit" : ""} ${ev.det_id ? "clickable" : ""}`;
    const timeStr = (ev.ts || "").slice(11, 19);
    tr.innerHTML = `
      <td class="muted">${timeStr}</td>
      <td><span class="chk-tag">${ev.kind || "CHECK"}</span></td>
      <td style="color:#f8fafc;font-weight:600;">${ev.target || ""}</td>
      <td class="muted">${ev.detail || ""}</td>
      <td><span class="out-pill ${outcome}">${outcome.replace(/_/g, " ")}</span></td>
    `;
    if (ev.det_id) {
      tr.title = "Click to inspect in Candidate Workbench";
      tr.addEventListener("click", () => {
        switchTab("workbench");
        selectCandidate(ev.det_id);
      });
    }
    tbody.insertBefore(tr, tbody.firstChild);
    while (tbody.children.length > 80) tbody.removeChild(tbody.lastChild);
  }

  $("#btnClearChecks").addEventListener("click", () => {
    state.checksCount = 0;
    $("#checksCountBadge").textContent = "0 checks";
    $("#checksFeedBody").innerHTML = `<tr><td colspan="5" class="muted" style="padding:12px;">Cleared — waiting for next check…</td></tr>`;
  });

  $("#btnOpenExamplePlanet").addEventListener("click", async () => {
    await loadCandidates();
    const toi270 = state.candidates.find(c => Number(c.tic) === 259377017) || state.candidates[0];
    switchTab("workbench");
    if (toi270) selectCandidate(toi270.id);
    else toast("No candidates in database yet — run a search first!");
  });

  function renderLiveStar(ev) {
    if (state.pauseVisuals) return;
    state.activeScanTic = ev.tic;
    const tlsTxt = ev.tls_sde != null ? ` · TLS SDE ${ev.tls_sde}` : "";
    const hitTag = ev.passed ? " [HIT]" : "";
    $("#liveStarMeta").textContent =
      `TIC ${ev.tic} (${(ev.sectors || []).length} sec, ${ev.product}) · P=${ev.period}d · ` +
      `Depth=${ev.depth_ppm}ppm · SNR=${ev.snr} · SDE=${ev.sde}${tlsTxt}${hitTag}`;

    const pv = ev.preview || {};
    RhexasCharts.drawLineSeries($("#cvLiveLc"), pv.lc_t, pv.lc_f, {
      color: ev.passed ? "#34d399" : "#38bdf8",
      xLabel: "Time (BTJD)",
      yLabel: "Flux",
    });
    RhexasCharts.drawLineSeries($("#cvLivePgram"), pv.pgram_p, pv.pgram_w, {
      mode: "line",
      logX: true,
      peakX: ev.period,
      color: "#a78bfa",
      xLabel: "Period (days, log)",
      yLabel: "BLS SNR",
      yFmt: v => v.toFixed(1),
    });
    RhexasCharts.drawLineSeries($("#cvLiveFold"), pv.fold_h, pv.fold_f, {
      color: ev.passed ? "#34d399" : "#fbbf24",
      xLabel: "Hours from Mid-Transit",
      yLabel: "Flux",
    });
    renderSky();
  }

  async function loadSky() {
    try {
      const data = await api("/api/sky");
      state.skyPoints = data.points || [];
      renderSky();
    } catch (e) {
      console.error(e);
    }
  }

  function renderSky() {
    const cv = $("#cvSkyMap");
    if (!cv) return;
    state.skyHitSpots = RhexasCharts.drawSkyMap(cv, state.skyPoints, state.activeScanTic);
  }

  $("#cvSkyMap").addEventListener("click", ev => {
    const rect = ev.target.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const y = ev.clientY - rect.top;
    let best = null, bestD = 16;
    for (const s of state.skyHitSpots) {
      const d = Math.hypot(s.x - x, s.y - y);
      if (d < bestD) { bestD = d; best = s.pt; }
    }
    if (best && best.latest_det_id) {
      switchTab("workbench");
      selectCandidate(best.latest_det_id);
    }
  });

  $("#btnPauseVisual").addEventListener("click", () => {
    state.pauseVisuals = !state.pauseVisuals;
    $("#btnPauseVisual").textContent = state.pauseVisuals ? "Resume Visuals" : "Pause Visuals";
    $("#btnPauseVisual").classList.toggle("active-toggle", state.pauseVisuals);
  });

  // Job buttons
  $("#btnDiscover").addEventListener("click", async () => {
    try {
      await api("/api/jobs/discover", {
        method: "POST",
        body: JSON.stringify({
          sector: Number($("#inpDiscSector").value) || 107,
          product: $("#inpDiscProduct").value,
          scan_limit: Number($("#inpDiscLimit").value) || 500,
        }),
      });
      toast("Started M/K-dwarf discovery job");
    } catch (e) { toast(e.message); }
  });

  $("#btnFetch").addEventListener("click", async () => {
    try {
      await api("/api/jobs/fetch", {
        method: "POST",
        body: JSON.stringify({
          cohort: $("#inpFetchCohort").value || null,
          limit: Number($("#inpFetchLimit").value) || 20,
          products: ["spoc", "qlp"],
        }),
      });
      toast("Started AWS S3 archival fetch");
    } catch (e) { toast(e.message); }
  });

  $("#btnSearch").addEventListener("click", async () => {
    try {
      await api("/api/jobs/search", {
        method: "POST",
        body: JSON.stringify({
          cohort: $("#inpSearchCohort").value || null,
          auto_vet: $("#chkAutoVet").checked,
          enable_tls: $("#chkTls").checked,
          with_gaia: true,
        }),
      });
      toast("Started multi-sector BLS → TLS search");
    } catch (e) { toast(e.message); }
  });

  $("#btnSingleTransit").addEventListener("click", async () => {
    try {
      await api("/api/jobs/single-transit", {
        method: "POST",
        body: JSON.stringify({
          cohort: $("#inpSearchCohort").value || null,
          auto_vet: $("#chkAutoVet").checked,
          with_gaia: true,
        }),
      });
      toast("Started long-period Single/Duo-Transit hunter");
    } catch (e) { toast(e.message); }
  });

  $("#btnAutopilot").addEventListener("click", async () => {
    try {
      await api("/api/jobs/autopilot", {
        method: "POST",
        body: JSON.stringify({
          cohort: $("#inpApCohort").value || null,
          batch_size: Number($("#inpApBatch").value) || 20,
          run_single_transit: $("#chkApSingle").checked,
          auto_tpf: $("#chkApTpf").checked,
          with_gaia: true,
          enable_tls: true,
        }),
      });
      toast("Autopilot engaged — observatory running continuously");
    } catch (e) { toast(e.message); }
  });

  $("#btnStop").addEventListener("click", async () => {
    try {
      await api("/api/jobs/stop", { method: "POST" });
      toast("Stop requested");
    } catch (e) { toast(e.message); }
  });

  // ---- Candidate Workbench ----
  async function loadCandidates() {
    const v = $("#fltVerdict").value;
    const uv = $("#fltUserVerdict").value;
    const qs = new URLSearchParams();
    if (v) qs.set("verdict", v);
    if (uv) qs.set("user_verdict", uv);
    const data = await api(`/api/candidates?${qs.toString()}`);
    state.candidates = data.candidates || [];
    $("#tabCandCount").textContent = state.candidates.length;
    renderCandidateList();
  }

  function renderCandidateList() {
    const box = $("#candList");
    box.innerHTML = "";
    if (!state.candidates.length) {
      box.innerHTML = `<div class="muted mono-xs" style="padding:14px;">No candidates match current filter.</div>`;
      return;
    }
    for (const c of state.candidates) {
      const div = document.createElement("div");
      div.className = `cand-item ${c.id === state.selectedId ? "selected" : ""}`;
      div.innerHTML = `
        <div class="cand-top">
          <span class="cand-tic">TIC ${c.tic}</span>
          <span class="badge ${c.vet_status}">${c.vet_status.replace("_", " ")}</span>
        </div>
        <div class="cand-meta">
          <span>P=${c.period}d</span>
          <span>${Math.round(c.depth_ppm)}ppm</span>
          <span>SNR ${c.snr}</span>
          ${c.tls_sde != null ? `<span>TLS ${c.tls_sde}</span>` : ""}
          ${c.rp_earth != null ? `<span>${c.rp_earth} R⊕</span>` : ""}
          ${c.user_verdict !== "unreviewed" ? `<span style="color:var(--cyan)">[${c.user_verdict}]</span>` : ""}
        </div>
      `;
      div.addEventListener("click", () => selectCandidate(c.id));
      box.appendChild(div);
    }
  }

  function showWorkbenchLoading(label) {
    const detailEl = $("#wbDetail");
    if (!detailEl) return;
    let bar = detailEl.querySelector(".wb-loading-bar");
    if (!bar) {
      bar = document.createElement("div");
      bar.className = "wb-loading-bar";
      bar.innerHTML = `
        <div class="wb-loading-row">
          <img class="wb-spinner" src="/assets/triskelion.svg" alt="" />
          <span class="wb-loading-text"></span>
        </div>
        <div class="wb-indet-track"><div class="wb-indet-fill"></div></div>
      `;
      detailEl.prepend(bar);
    }
    bar.querySelector(".wb-loading-text").textContent = label;
    Array.from(detailEl.children).forEach(ch => {
      if (ch !== bar) ch.classList.add("wb-dimmed");
    });
  }

  function hideWorkbenchLoading() {
    const detailEl = $("#wbDetail");
    if (!detailEl) return;
    const bar = detailEl.querySelector(".wb-loading-bar");
    if (bar) bar.remove();
    Array.from(detailEl.children).forEach(ch => ch.classList.remove("wb-dimmed"));
  }

  async function selectCandidate(id, periodMult = 1.0) {
    state.selectedId = id;
    state.periodMult = periodMult;
    const seq = ++state.selectSeq;
    renderCandidateList();
    const cand = state.candidates.find(c => c.id === id);
    const ticLabel = cand ? `TIC ${cand.tic}` : `#${id}`;
    const multTxt = periodMult !== 1.0 ? ` (${periodMult}×P fold)` : "";
    showWorkbenchLoading(`Loading & detrending multi-sector light curves for ${ticLabel}${multTxt}…`);
    try {
      const data = await api(`/api/candidates/${id}?period_mult=${periodMult}`);
      if (seq !== state.selectSeq) return; // User clicked another star while loading
      state.detail = data;
      renderWorkbench(data);
    } catch (e) {
      if (seq === state.selectSeq) hideWorkbenchLoading();
      toast(e.message);
    }
  }

  function renderWorkbench(data) {
    const d = data.detection;
    const t = data.target;
    const v = data.vetting || {};
    const tpf = data.tpf || null;
    const fpp = data.fpp || null;
    const stInfo = data.single_transit || null;
    const hard = v.hard_flags || [];
    const soft = v.soft_flags || [];
    const cat = v.catalog_match || {};
    const catLinks = [
      ...(cat.confirmed_names || []).map(x => `Confirmed: ${x}`),
      ...(cat.tois || []).map(x => `TOI ${x}`),
      ...(cat.ctois || []).map(x => `CTOI ${x}`),
    ];
    const periodLabel = d.period > 0 ? `${d.period_display.toFixed(5)} d` : "Single Transit";
    const aliasHint = (stInfo && stInfo.allowed_periods && stInfo.allowed_periods.length)
      ? `<div class="mono-xs" style="color:var(--amber);margin-top:4px;">Allowed duo-transit periods (d): ${stInfo.allowed_periods.slice(0, 6).join(", ")}</div>`
      : "";

    const detailEl = $("#wbDetail");
    detailEl.innerHTML = `
      <div class="card">
        <div class="wb-header-grid">
          <div>
            <div class="ctrl-inline" style="margin-bottom:6px;">
              <span style="font-family:var(--mono);font-size:20px;font-weight:700;">TIC ${d.tic}</span>
              <span class="badge ${d.vet_status}">${d.vet_status.replace("_", " ")}</span>
              ${catLinks.length ? `<span class="mono-xs" style="color:var(--violet)">${catLinks.join(" · ")}</span>` : `<span class="mono-xs" style="color:var(--emerald)">Unlisted in TOI/CTOI/Confirmed</span>`}
            </div>
            <div class="mono-xs muted">
              Sectors [${(d.sectors || []).join(", ")}] (${d.product}) · Baseline ${d.baseline_days || "?"} d ·
              Tmag ${t.tmag != null ? Number(t.tmag).toFixed(2) : "?"} ·
              Teff ${t.teff != null ? Math.round(t.teff) : "?"} K ·
              R★ ${t.rad != null ? Number(t.rad).toFixed(2) : "?"} R☉ ·
              Dist ${t.dist != null ? Number(t.dist).toFixed(1) : "?"} pc
            </div>
            <div class="metric-grid">
              <div class="metric-pill"><div class="k">Period</div><div class="v">${periodLabel}</div></div>
              <div class="metric-pill"><div class="k">Depth / Rp</div><div class="v">${Math.round(d.depth_ppm)} ppm · ${v.rp_earth != null ? v.rp_earth + "&nbsp;R⊕" : "?"}</div></div>
              <div class="metric-pill"><div class="k">SNR / BLS SDE</div><div class="v">${d.snr} / ${d.sde}</div></div>
              <div class="metric-pill"><div class="k">TLS SDE / Ntr</div><div class="v">${d.tls_sde != null ? d.tls_sde : "—"} / ${d.n_transits}</div></div>
            </div>
            ${aliasHint}
          </div>

          <div>
            <div class="card-title" style="margin-bottom:4px;">Your Triage Verdict</div>
            <div class="verdict-bar">
              <button class="btn btn-sm btn-amber ${d.user_verdict === "interesting" ? "active-toggle" : ""}" data-v="interesting">1 · Interesting</button>
              <button class="btn btn-sm btn-emerald ${d.user_verdict === "candidate" ? "active-toggle" : ""}" data-v="candidate">2 · Candidate</button>
              <button class="btn btn-sm btn-rose ${d.user_verdict === "false_positive" ? "active-toggle" : ""}" data-v="false_positive">3 · False Pos</button>
              <button class="btn btn-sm btn-ghost ${d.user_verdict === "known" ? "active-toggle" : ""}" data-v="known">Known</button>
            </div>
            <textarea id="inpNotes" rows="2" placeholder="Personal vetting notes…">${d.user_notes || ""}</textarea>
            <div class="ctrl-inline" style="margin-top:6px;">
              <button id="btnSaveNotes" class="btn btn-sm btn-cyan">Save Notes</button>
              <button id="btnRevet" class="btn btn-sm btn-ghost">Re-Vet + Gaia</button>
              <button id="btnRunTpf" class="btn btn-sm btn-amber">TPF Pixel Diff</button>
              <button id="btnRunFpp" class="btn btn-sm btn-ghost">Compute FPP</button>
              <button id="btnExport" class="btn btn-sm btn-emerald">Export Packet</button>
              <a class="btn btn-sm btn-ghost" href="https://exofop.ipac.caltech.edu/tess/target.php?id=${d.tic}" target="_blank" rel="noopener">ExoFOP ↗</a>
            </div>
          </div>
        </div>
      </div>

      <div class="wb-plots-row">
        <div class="card" style="margin-bottom:0;">
          <div class="card-head">
            <div class="card-title">Phase-Folded Transit (Odd Cyan vs Even Amber)</div>
            <div class="ctrl-inline">
              <button class="btn btn-sm btn-ghost ${state.periodMult === 0.5 ? "active-toggle" : ""}" data-mult="0.5">0.5×P</button>
              <button class="btn btn-sm btn-ghost ${state.periodMult === 1.0 ? "active-toggle" : ""}" data-mult="1">1×P</button>
              <button class="btn btn-sm btn-ghost ${state.periodMult === 2.0 ? "active-toggle" : ""}" data-mult="2">2×P</button>
              <button id="btnToggleSec" class="btn btn-sm btn-ghost ${state.showSecondary ? "active-toggle" : ""}">Phase 0.5</button>
            </div>
          </div>
          <canvas id="cvWbFold" height="250"></canvas>
        </div>

        <div class="card" style="margin-bottom:0;">
          <div class="card-head">
            <div class="card-title">Individual Transit Stack (${data.plots.transits.length} shown)</div>
            <span class="mono-xs muted">Duration ${d.duration_hr} h</span>
          </div>
          <canvas id="cvWbStack" height="250"></canvas>
        </div>
      </div>

      <div class="card" style="margin-top:12px;">
        <div class="card-head">
          <div class="card-title">Multi-Sector Stitched Light Curve</div>
          <span class="mono-xs muted">Red ticks = predicted transits at ${d.period_display.toFixed(5)} d</span>
        </div>
        <canvas id="cvWbTimeline" height="165"></canvas>
      </div>

      <div class="wb-diag-row">
        <div class="card" style="margin-bottom:0;">
          <div class="card-head">
            <div class="card-title">SPOC Pixel Aperture</div>
            <span class="mono-xs muted">${data.plots.aperture.sector ? "Sector " + data.plots.aperture.sector : "QLP only"} · CROWDSAP ${d.crowdsap != null ? Number(d.crowdsap).toFixed(2) : "—"}</span>
          </div>
          <canvas id="cvWbAperture" height="190"></canvas>
        </div>

        <div class="card" style="margin-bottom:0;">
          <div class="card-head">
            <div class="card-title">Gaia DR3 42″ Neighbor Radar</div>
            <span class="mono-xs muted">RUWE ${v.gaia_ruwe != null ? v.gaia_ruwe : "—"} · ${v.gaia_neighbors_42arcsec || 0} stars</span>
          </div>
          <canvas id="cvWbGaia" height="190"></canvas>
        </div>

        <div class="card" style="margin-bottom:0;">
          <div class="card-head">
            <div class="card-title">Automated Vetting Checklist</div>
            <span class="mono-xs muted">Score ${v.score != null ? v.score : "—"}</span>
          </div>
          <div class="mono-xs muted">
            Odd/Even: <b>${d.odd_even_sigma}σ</b> · Secondary: <b>${d.secondary_sigma}σ</b> ·
            V-shape: <b>${d.v_shape_ratio}</b> · Centroid: <b>${d.centroid_shift_px != null ? d.centroid_shift_px + "px (" + d.centroid_sigma + "σ)" : "—"}</b>
          </div>
          <div class="flag-list">
            ${!hard.length && !soft.length ? `<div class="flag-chip clean">✓ Clean — passed all automated astrophysical vetting checks</div>` : ""}
            ${hard.map(f => `<div class="flag-chip hard">✕ ${f}</div>`).join("")}
            ${soft.map(f => `<div class="flag-chip soft">! ${f}</div>`).join("")}
          </div>
        </div>
      </div>

      <div class="wb-deep-row">
        <div class="card" style="margin-bottom:0;">
          <div class="card-head">
            <div class="card-title">TPF Pixel-Level Difference Image</div>
            <span class="mono-xs ${tpf ? (tpf.verdict === "on_target" ? "" : "muted") : "muted"}" style="${tpf && tpf.verdict === "on_target" ? "color:var(--emerald)" : tpf && tpf.verdict === "off_target_blend" ? "color:var(--rose)" : ""}">
              ${tpf ? `${tpf.verdict.toUpperCase()} · S${tpf.sector} · Offset ${tpf.offset_px} px (${tpf.offset_arcsec}") · SNR ${tpf.peak_snr}` : "On-demand SPOC pixel check"}
            </span>
          </div>
          <canvas id="cvWbTpf" height="205"></canvas>
        </div>

        <div class="card" style="margin-bottom:0;">
          <div class="card-head">
            <div class="card-title">Bayesian False-Positive Probability (FPP / NFPP)</div>
            <span class="mono-xs muted">${fpp ? fpp.engine : "Not computed yet"}</span>
          </div>
          ${fpp ? `
            <div class="ctrl-inline" style="margin-bottom:6px;">
              <span class="badge ${fpp.disposition === "validated_planet_like" || fpp.disposition === "promising_candidate" ? "candidate" : fpp.disposition === "likely_false_positive" ? "likely_fp" : "ambiguous"}">${fpp.disposition.replace(/_/g, " ")}</span>
              <span class="mono-sm">P(Planet) <b>${(fpp.p_tp * 100).toFixed(2)}%</b> · FPP <b>${(fpp.fpp * 100).toFixed(2)}%</b> · NFPP <b>${(fpp.nfpp * 100).toFixed(2)}%</b></span>
            </div>
            <div class="fpp-bar">
              <div class="fpp-seg-tp" style="width:${(fpp.p_tp * 100).toFixed(1)}%"></div>
              <div class="fpp-seg-eb" style="width:${(fpp.p_eb * 100).toFixed(1)}%"></div>
              <div class="fpp-seg-beb" style="width:${(fpp.p_beb * 100).toFixed(1)}%"></div>
              <div class="fpp-seg-neb" style="width:${(fpp.p_neb * 100).toFixed(1)}%"></div>
            </div>
            <div class="fpp-legend">
              <span style="color:var(--emerald)">TP ${(fpp.p_tp*100).toFixed(1)}%</span>
              <span style="color:var(--amber)">EB ${(fpp.p_eb*100).toFixed(1)}%</span>
              <span style="color:var(--violet)">BEB ${(fpp.p_beb*100).toFixed(1)}%</span>
              <span style="color:var(--rose)">NEB ${(fpp.p_neb*100).toFixed(1)}%</span>
            </div>
            <div class="flag-list">
              ${(fpp.evidence_notes || []).slice(0, 5).map(n => `<div class="mono-xs muted">• ${n}</div>`).join("")}
            </div>
          ` : `<div class="muted mono-xs" style="padding:20px 0;">Click <b>Compute FPP</b> (or <b>TPF Pixel Diff</b>) above to score Planet vs. EB / BEB / NEB probabilities.</div>`}
        </div>
      </div>
    `;

    // Wire buttons inside detail view
    detailEl.querySelectorAll("[data-mult]").forEach(b => {
      b.addEventListener("click", () => selectCandidate(d.id, Number(b.dataset.mult)));
    });
    detailEl.querySelector("#btnToggleSec").addEventListener("click", () => {
      state.showSecondary = !state.showSecondary;
      renderWorkbench(state.detail);
    });
    detailEl.querySelectorAll("[data-v]").forEach(b => {
      b.addEventListener("click", () => saveVerdict(d.id, b.dataset.v));
    });
    detailEl.querySelector("#btnSaveNotes").addEventListener("click", () => {
      saveVerdict(d.id, d.user_verdict || "unreviewed");
    });
    detailEl.querySelector("#btnRevet").addEventListener("click", async () => {
      showWorkbenchLoading(`Running ExoFOP/NASA catalog + Gaia DR3 vetting for TIC ${d.tic}…`);
      try {
        const fresh = await api(`/api/candidates/${d.id}/vet`, { method: "POST" });
        state.detail = fresh;
        renderWorkbench(fresh);
        loadCandidates();
        toast("Vetting updated");
      } catch (e) { hideWorkbenchLoading(); toast(e.message); }
    });
    detailEl.querySelector("#btnExport").addEventListener("click", async () => {
      showWorkbenchLoading(`Rendering diagnostic PNG & exporting discovery packet for TIC ${d.tic}…`);
      try {
        const res = await api(`/api/candidates/${d.id}/export`, { method: "POST" });
        hideWorkbenchLoading();
        toast(`Exported to ${res.export_dir}`);
      } catch (e) { hideWorkbenchLoading(); toast(e.message); }
    });
    detailEl.querySelector("#btnRunTpf").addEventListener("click", async () => {
      showWorkbenchLoading(`Downloading SPOC Target Pixel File from AWS S3 & computing pixel diff for TIC ${d.tic}…`);
      try {
        const fresh = await api(`/api/candidates/${d.id}/tpf`, { method: "POST" });
        state.detail = fresh;
        renderWorkbench(fresh);
        loadCandidates();
        toast(`TPF pixel diff: ${fresh.tpf?.verdict} (${fresh.tpf?.offset_px} px)`);
      } catch (e) { hideWorkbenchLoading(); toast(e.message); }
    });
    detailEl.querySelector("#btnRunFpp").addEventListener("click", async () => {
      showWorkbenchLoading(`Computing Bayesian FPP / NFPP probabilities for TIC ${d.tic}…`);
      try {
        const fresh = await api(`/api/candidates/${d.id}/fpp`, { method: "POST" });
        state.detail = fresh;
        renderWorkbench(fresh);
        toast(`FPP: ${(fresh.fpp.fpp * 100).toFixed(2)}% (${fresh.fpp.disposition})`);
      } catch (e) { hideWorkbenchLoading(); toast(e.message); }
    });

    // Draw all diagnostic canvases
    RhexasCharts.drawPhaseFold($("#cvWbFold"), data.plots.fold, {
      winHours: data.plots.win_hours,
      durationHours: data.plots.duration_hours,
      showSecondary: state.showSecondary,
    });
    RhexasCharts.drawTransitStack($("#cvWbStack"), data.plots.transits, d.depth_ppm);
    RhexasCharts.drawTimeline($("#cvWbTimeline"), data.plots.timeline);
    RhexasCharts.drawAperture($("#cvWbAperture"), data.plots.aperture.grid);
    RhexasCharts.drawGaiaRadar($("#cvWbGaia"), v.blend_contaminants || []);
    RhexasCharts.drawTpfDiff($("#cvWbTpf"), tpf);
  }

  async function saveVerdict(id, verdict) {
    const notes = ($("#inpNotes") || {}).value || "";
    try {
      await api(`/api/candidates/${id}/verdict`, {
        method: "POST",
        body: JSON.stringify({ verdict, notes }),
      });
      if (state.detail && state.detail.detection.id === id) {
        state.detail.detection.user_verdict = verdict;
        state.detail.detection.user_notes = notes;
        renderWorkbench(state.detail);
      }
      await loadCandidates();
      toast(`Saved verdict: ${verdict}`);
    } catch (e) { toast(e.message); }
  }

  $("#fltVerdict").addEventListener("change", loadCandidates);
  $("#fltUserVerdict").addEventListener("change", loadCandidates);
  $("#btnRefreshCands").addEventListener("click", loadCandidates);

  // Keyboard shortcuts inside Candidate Workbench
  window.addEventListener("keydown", ev => {
    if (state.activeTab !== "workbench") return;
    if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
    const k = ev.key.toLowerCase();
    const idx = state.candidates.findIndex(c => c.id === state.selectedId);
    if (k === "j" && state.candidates.length) {
      const next = state.candidates[Math.min(state.candidates.length - 1, idx + 1)];
      selectCandidate(next.id);
    } else if (k === "k" && state.candidates.length) {
      const prev = state.candidates[Math.max(0, idx - 1)];
      selectCandidate(prev.id);
    } else if (k === "f" && state.selectedId) {
      const order = [1.0, 2.0, 0.5];
      const nextMult = order[(order.indexOf(state.periodMult) + 1) % order.length];
      selectCandidate(state.selectedId, nextMult);
    } else if (k === "1" && state.selectedId) {
      saveVerdict(state.selectedId, "interesting");
    } else if (k === "2" && state.selectedId) {
      saveVerdict(state.selectedId, "candidate");
    } else if (k === "3" && state.selectedId) {
      saveVerdict(state.selectedId, "false_positive");
    }
  });

  // ---- Archive & Targets Tab ----
  async function loadTargets() {
    const cohort = $("#fltTargetCohort").value;
    const data = await api(`/api/targets?limit=200${cohort ? "&cohort=" + encodeURIComponent(cohort) : ""}`);
    const body = $("#targetsTableBody");
    body.innerHTML = "";
    for (const r of data.targets || []) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${r.tic}</td>
        <td><span class="badge ${r.cohort === "mdwarf" ? "candidate" : "idle"}">${r.cohort}</span></td>
        <td>${Number(r.priority || 0).toFixed(1)}</td>
        <td>${r.tmag != null ? Number(r.tmag).toFixed(2) : "—"}</td>
        <td>${r.teff != null ? Math.round(r.teff) : "—"}</td>
        <td>${r.rad != null ? Number(r.rad).toFixed(2) : "—"}</td>
        <td>${r.dist != null ? Number(r.dist).toFixed(1) : "—"}</td>
        <td>${r.archived_sectors > 0 ? `<span style="color:var(--cyan)">${r.archived_sectors} sec</span>` : "0"}</td>
        <td><button class="btn btn-sm btn-cyan">Fetch S3</button></td>
      `;
      tr.querySelector("button").addEventListener("click", async () => {
        try {
          await api("/api/jobs/fetch", {
            method: "POST",
            body: JSON.stringify({ tics_text: String(r.tic), products: ["spoc", "qlp"], limit: 1 }),
          });
          toast(`Fetching all S3 sectors for TIC ${r.tic}`);
          switchTab("mission");
        } catch (e) { toast(e.message); }
      });
      body.appendChild(tr);
    }
  }
  $("#fltTargetCohort").addEventListener("change", loadTargets);
  $("#btnRefreshTargets").addEventListener("click", loadTargets);

  // ---- WebSocket Live Stream ----
  function connectWS() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/live`);
    state.ws = ws;
    ws.onopen = () => {
      $("#wsDot").className = "dot online";
      $("#wsLabel").textContent = "Live Telemetry";
    };
    ws.onclose = () => {
      $("#wsDot").className = "dot offline";
      $("#wsLabel").textContent = "Reconnecting…";
      setTimeout(connectWS, 2000);
    };
    ws.onmessage = ev => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "hello") {
        updateJobUI(msg.job);
        if (msg.stages) updateAllStages(msg.stages);
        if (msg.checks?.length && state.checksCount === 0) msg.checks.forEach(appendCheck);
        if (msg.latest_star) {
          state.lastStarFrame = msg.latest_star;
          renderLiveStar(msg.latest_star);
        }
      } else if (msg.type === "job_state") {
        updateJobUI(msg.job);
        if (["completed", "stopped", "error"].includes(msg.job?.status)) {
          refreshStatus();
          loadSky();
          loadCandidates();
        }
      } else if (msg.type === "stage") {
        updateStage(msg.stage, msg.state, msg.detail);
      } else if (msg.type === "check") {
        appendCheck(msg);
      } else if (msg.type === "log") {
        appendLog(msg);
      } else if (msg.type === "star_scanned") {
        state.lastStarFrame = msg;
        renderLiveStar(msg);
      }
    };
  }

  window.addEventListener("resize", () => {
    if (state.activeTab === "mission") {
      renderSky();
      if (state.lastStarFrame) renderLiveStar(state.lastStarFrame);
    } else if (state.activeTab === "workbench" && state.detail) {
      renderWorkbench(state.detail);
    } else if (state.activeTab === "guide") {
      RhexasCharts.drawGuideExamples();
    }
  });

  // Boot
  refreshStatus();
  loadSky();
  loadCandidates();
  connectWS();
})();
