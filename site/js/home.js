/* Home page counters and compact sector matrix. */
(function (root) {
  var MR = root.MR;
  var ARC = 2 * Math.PI * 50;
  var sectorsExpanded = false;
  var lastStats = null;

  function paintArc(id, startFrac, frac) {
    var node = document.getElementById(id);
    if (!node) return;
    var span = Math.max(0, frac) * ARC;
    node.setAttribute("stroke-dasharray", span + " " + Math.max(0, ARC - span));
    node.setAttribute("stroke-dashoffset", String(-Math.max(0, startFrac) * ARC));
  }

  function tween(node, to) {
    if (!node) return;
    var from = Number(node.dataset.n || 0);
    node.dataset.n = String(to);
    if (MR.reduceMotion() || from === to) {
      node.textContent = MR.fmt(to);
      return;
    }
    var start = root.performance.now();
    function step(now) {
      var p = Math.min(1, (now - start) / 480);
      var eased = 1 - Math.pow(1 - p, 3);
      node.textContent = MR.fmt(from + (to - from) * eased);
      if (p < 1) root.requestAnimationFrame(step);
    }
    root.requestAnimationFrame(step);
  }

  function bar(parent, cls, value, total) {
    if (!total || value <= 0) return;
    var seg = document.createElement("i");
    seg.className = cls;
    seg.style.width = (100 * value / total) + "%";
    parent.appendChild(seg);
  }

  function renderSectors(stats) {
    var host = document.getElementById("sectors");
    if (!host) return;
    host.replaceChildren();
    var summaryEl = document.getElementById("sector-summary");
    var toggleBtn = document.getElementById("sectors-toggle");

    if (!stats.sectors.length) {
      host.appendChild(MR.el("p", "empty", "No sectors in this feed yet."));
      if (summaryEl) summaryEl.hidden = true;
      if (toggleBtn) toggleBtn.hidden = true;
      return;
    }

    var complete = 0;
    var active = 0;
    var queued = 0;
    stats.sectors.forEach(function (s) {
      var total = s.total || (s.agreed + s.awaiting + s.progressing);
      var pct = total ? Math.round((100 * s.agreed) / total) : 0;
      if (total > 0 && pct >= 100) complete += 1;
      else if (s.agreed > 0 || s.awaiting > 0 || s.progressing > 0) active += 1;
      else queued += 1;
    });

    if (summaryEl) {
      summaryEl.textContent = complete + " complete · " + active + " active · " + queued + " queued";
      summaryEl.hidden = false;
    }

    var limit = 12;
    var list = sectorsExpanded || stats.sectors.length <= limit
      ? stats.sectors
      : stats.sectors.slice(0, limit);

    var grid = MR.el("div", "sectors-grid");
    var once = stats.copiesRequired === 1;

    list.forEach(function (sector) {
      var total = sector.total || (sector.agreed + sector.awaiting + sector.progressing);
      var pct = total ? Math.min(100, Math.round((100 * sector.agreed) / total)) : 0;
      var cls = "sector";
      if (total > 0 && pct >= 100) cls += " is-complete";
      else if (sector.agreed > 0 || sector.awaiting > 0 || sector.progressing > 0) cls += " is-active";

      var card = MR.el("div", cls);
      card.setAttribute(
        "aria-label",
        "Sector " + sector.sector + ": " + MR.fmt(sector.agreed) + " of " + MR.fmt(total) +
          (once ? " stars checked once" : " stars agreed")
      );

      var top = MR.el("div", "sector-top");
      top.appendChild(MR.el("b", "", "SEC " + sector.sector));
      top.appendChild(MR.el("span", "sector-pct", pct + "%"));
      card.appendChild(top);

      var stack = MR.el("div", "stack");
      stack.setAttribute("aria-hidden", "true");
      bar(stack, "verified", sector.agreed, total);
      bar(stack, "submitted", sector.awaiting, total);
      bar(stack, "wip", sector.progressing, total);
      card.appendChild(stack);

      var detail = once
        ? MR.fmt(sector.agreed) + " / " + MR.fmt(total) + (sector.progressing ? " · " + MR.fmt(sector.progressing) + " wip" : "")
        : MR.fmt(sector.agreed) + " / " + MR.fmt(total) + (sector.awaiting ? " · " + MR.fmt(sector.awaiting) + " wait" : "");
      card.appendChild(MR.el("p", "sector-note", detail));
      grid.appendChild(card);
    });

    host.appendChild(grid);

    if (toggleBtn) {
      if (stats.sectors.length > limit) {
        toggleBtn.hidden = false;
        toggleBtn.textContent = sectorsExpanded
          ? "Show fewer sectors"
          : "Show all " + stats.sectors.length + " sectors";
        toggleBtn.setAttribute("aria-expanded", sectorsExpanded ? "true" : "false");
      } else {
        toggleBtn.hidden = true;
      }
    }
  }

  function renderBoard(stats) {
    var list = document.getElementById("home-board");
    var block = document.getElementById("home-board-block");
    if (!list || !block) return;
    list.replaceChildren();
    var rows = stats.leaderboard.slice(0, 5);
    if (!rows.length) {
      block.hidden = true;
      return;
    }
    block.hidden = false;
    rows.forEach(function (row, index) {
      var item = MR.el("li", "board-row");
      item.appendChild(MR.el("span", "rank", "#" + String(index + 1)));
      var who = MR.el("span", "name");
      who.appendChild(MR.el("span", "", row.name));
      item.appendChild(who);
      var stars = MR.el("span", "metric");
      stars.appendChild(MR.el("b", "", MR.fmt(row.starsAgreed)));
      stars.appendChild(MR.el("span", "", stats.copiesRequired === 1 ? "Stars checked once" : "Stars agreed"));
      item.appendChild(stars);
      list.appendChild(item);
    });
  }

  function render(stats, meta) {
    lastStats = stats;
    if (meta.sample) MR.setFeedStatus("sample");
    else if (meta.stale) MR.setFeedStatus("stale");
    else MR.setFeedStatus("live");

    var once = stats.copiesRequired === 1;
    var ringHeading = document.getElementById("ring-heading");
    var ringSub = document.getElementById("ring-sub");
    var ringTitle = document.getElementById("ringTitle");
    var labelAgreed = document.getElementById("label-agreed");
    var noteAgreed = document.getElementById("note-agreed");
    var labelAwait = document.getElementById("label-await");
    var noteAwait = document.getElementById("note-await");
    var legendOk = document.getElementById("legend-ok");
    var legendSub = document.getElementById("legend-sub");

    if (ringHeading) ringHeading.textContent = once ? "Stars checked once" : "Agreed stars";
    if (ringSub) ringSub.textContent = once ? "checked" : "agreed";
    if (ringTitle) ringTitle.textContent = once ? "Share of stars checked once" : "Share of stars with two agreeing checks";
    if (labelAgreed) labelAgreed.textContent = once ? "Stars checked once" : "Stars agreed";
    if (noteAgreed) noteAgreed.textContent = once ? "One check" : "Two checks match";
    if (labelAwait) labelAwait.textContent = once ? "Uploaded, not checked yet" : "Awaiting a second check";
    if (noteAwait) noteAwait.textContent = once ? "Usually none" : "One check so far";
    if (legendOk) legendOk.textContent = once ? "Checked once" : "Agreed";
    if (legendSub) legendSub.textContent = once ? "Uploaded" : "Awaiting a second check";

    tween(document.getElementById("n-agreed"), stats.starsAgreed);
    tween(document.getElementById("n-await"), stats.starsAwaiting);
    tween(document.getElementById("n-cands"), stats.candidatesUnverified);
    tween(document.getElementById("n-online"), stats.online);

    var total = stats.starsTotal;
    var agreedF = total ? stats.starsAgreed / total : 0;
    var awaitF = total ? stats.starsAwaiting / total : 0;
    var progF = total ? stats.starsInProgress / total : 0;
    paintArc("arc-ok", 0, agreedF);
    paintArc("arc-sub", agreedF, awaitF);
    paintArc("arc-wip", agreedF + awaitF, progF);
    var pct = document.getElementById("ring-pct");
    if (pct) pct.textContent = Math.round(agreedF * 100) + "%";
    var line = document.getElementById("progline");
    if (line) {
      line.textContent = once
        ? MR.fmt(stats.starsAgreed) + " of " + MR.fmt(total)
          + " stars checked once. "
          + MR.fmt(stats.starsInProgress) + " in progress. "
          + MR.fmt(stats.batchesAgreed) + " of " + MR.fmt(stats.batchesTotal) + " batches checked once."
        : MR.fmt(stats.starsAgreed) + " of " + MR.fmt(total)
          + " stars have two agreeing checks. "
          + MR.fmt(stats.starsAwaiting) + " waiting for a second person. "
          + MR.fmt(stats.starsInProgress) + " in progress. "
          + MR.fmt(stats.batchesAgreed) + " of " + MR.fmt(stats.batchesTotal) + " batches agreed.";
    }
    var when = document.getElementById("feed-when");
    if (when) {
      var text = "";
      if (stats.updatedAt) {
        var parsed = Date.parse(stats.updatedAt);
        if (!isNaN(parsed)) {
          text = "Updated " + new Intl.DateTimeFormat("en", {
            dateStyle: "medium",
            timeStyle: "short"
          }).format(new Date(parsed));
        }
      }
      when.textContent = text;
    }
    renderSectors(stats);
  }

  function boot() {
    if (!document.getElementById("stat-grid")) return;
    var toggleBtn = document.getElementById("sectors-toggle");
    if (toggleBtn) {
      toggleBtn.addEventListener("click", function () {
        sectorsExpanded = !sectorsExpanded;
        if (lastStats) renderSectors(lastStats);
      });
    }
    MR.watchStats(render);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})(typeof window !== "undefined" ? window : globalThis);
