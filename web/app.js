(() => {
  const state = {
    staticMode: false,
    summary: null,
    captures: [],
    upsertPlan: null,
    filter: "ALL",
    selectedId: null,
    showOcrBoxes: true,
  };

  const els = {
    modePill: document.getElementById("mode-pill"),
    kpiStrip: document.getElementById("kpi-strip"),
    queueCount: document.getElementById("queue-count"),
    queueList: document.getElementById("queue-list"),
    inspector: document.getElementById("inspector-pane"),
    filterBar: document.getElementById("filter-bar"),
    toast: document.getElementById("toast-banner"),
    btnExport: document.getElementById("btn-export-json"),
    btnReset: document.getElementById("btn-reset"),
    btnCommitAll: document.getElementById("btn-commit-all"),
  };

  function showToast(message, tone = "ok") {
    els.toast.textContent = message;
    els.toast.className = `toast ${tone}`;
    window.clearTimeout(showToast._timer);
    showToast._timer = window.setTimeout(() => {
      els.toast.className = "toast hidden";
    }, 4500);
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function statusCategory(reviewStatus) {
    if (reviewStatus === "APPROVED_DRY_RUN" || reviewStatus === "APPROVED_HUMAN") return "APPROVED";
    if (reviewStatus === "NEEDS_HUMAN_REVIEW") return "NEEDS_REVIEW";
    return "REJECTED";
  }

  function statusPill(reviewStatus) {
    const cat = statusCategory(reviewStatus);
    if (cat === "APPROVED") return `<span class="pill pill-ok">${escapeHtml(reviewStatus)}</span>`;
    if (cat === "NEEDS_REVIEW") return `<span class="pill pill-warn">${escapeHtml(reviewStatus)}</span>`;
    return `<span class="pill pill-bad">${escapeHtml(reviewStatus)}</span>`;
  }

  function commitPill(commitStatus, recordId) {
    if (commitStatus === "COMMITTED") {
      return `<span class="pill pill-brand">COMMITTED ${escapeHtml(recordId || "")}</span>`;
    }
    return `<span class="pill pill-neutral">DRY_RUN_ONLY</span>`;
  }

  function dotClass(reviewStatus) {
    const cat = statusCategory(reviewStatus);
    if (cat === "APPROVED") return "dot-ok";
    if (cat === "NEEDS_REVIEW") return "dot-warn";
    return "dot-bad";
  }

  function renderTopMode() {
    if (state.staticMode) {
      els.modePill.textContent = "Interactive Demo Snapshot";
      els.modePill.className = "pill pill-neutral";
      els.btnReset.disabled = true;
      els.btnCommitAll.disabled = true;
    } else {
      els.modePill.textContent = "Live Local Console";
      els.modePill.className = "pill pill-brand";
      els.btnReset.disabled = false;
      els.btnCommitAll.disabled = false;
    }
  }

  function renderKpis() {
    if (!state.summary) return;
    const c = state.summary.counts;
    const items = [
      { label: "Total Captures", value: c.total, cls: "" },
      { label: "Approved Ready", value: c.approved, cls: "ok" },
      { label: "Needs Review", value: c.needs_review, cls: "warn" },
      { label: "Rejected", value: c.rejected, cls: "bad" },
      { label: "Duplicates Prevented", value: c.duplicates_prevented, cls: "brand" },
      { label: "Committed to CRM", value: c.committed, cls: "ok" },
    ];
    els.kpiStrip.innerHTML = items
      .map(
        (item) => `
          <div class="kpi-cell">
            <div class="kpi-label">${escapeHtml(item.label)}</div>
            <div class="kpi-value ${item.cls}">${escapeHtml(item.value)}</div>
          </div>
        `
      )
      .join("");
  }

  function filteredCaptures() {
    if (state.filter === "ALL") return state.captures;
    return state.captures.filter((cap) => statusCategory(cap.review_status) === state.filter);
  }

  function renderQueue() {
    const list = filteredCaptures();
    els.queueCount.textContent = `${list.length} of ${state.captures.length}`;

    if (!list.length) {
      els.queueList.innerHTML = `<div class="empty-state">No captures match this filter.</div>`;
      return;
    }

    if (!list.some((c) => c.capture_id === state.selectedId)) {
      state.selectedId = list[0].capture_id;
    }

    els.queueList.innerHTML = list
      .map((cap) => {
        const n = cap.normalized;
        const plan = cap.routing_plan;
        const selected = cap.capture_id === state.selectedId ? "selected" : "";
        const displayName = n.full_name || "(No attendee name detected)";
        const displayCompany = n.company || "(No company)";
        return `
          <button type="button" class="queue-item ${selected}" data-id="${escapeHtml(cap.capture_id)}">
            <div class="queue-row-top">
              <span class="queue-name">${escapeHtml(displayName)}</span>
              <span class="mono muted" style="font-size:11.5px">${escapeHtml(cap.capture_id)}</span>
            </div>
            <div class="queue-meta">${escapeHtml(displayCompany)}${n.title ? " | " + escapeHtml(n.title) : ""}</div>
            <div class="queue-row-bottom">
              <span class="mono" style="font-size:11.5px;color:var(--ink-muted)">
                <span class="status-dot ${dotClass(cap.review_status)}"></span>${escapeHtml(plan.action)}
              </span>
              <span class="mono" style="font-size:11.5px;color:var(--ink-muted)">
                OCR ${Number(cap.quality_metrics.avg_ocr_confidence || 0).toFixed(2)}
              </span>
            </div>
          </button>
        `;
      })
      .join("");

    els.queueList.querySelectorAll(".queue-item").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedId = btn.getAttribute("data-id");
        renderQueue();
        renderInspector();
      });
    });
  }

  function badgeImageSrc(cap) {
    if (cap.image_data_uri) return cap.image_data_uri;
    const filename = String(cap.image_file || "").split("/").pop();
    return `/badges/${encodeURIComponent(filename)}`;
  }

  function renderOcrBoxesSvg(predictions) {
    return (predictions || [])
      .map((p) => {
        const x = Number(p.x) - Number(p.width) / 2;
        const y = Number(p.y) - Number(p.height) / 2;
        const w = Number(p.width);
        const h = Number(p.height);
        const conf = Number(p.confidence || 0);
        const color = conf >= 0.8 ? "#157F53" : conf >= 0.7 ? "#B45309" : "#B91C1C";
        return `
          <g>
            <rect x="${x}" y="${y}" width="${w}" height="${h}" fill="${color}" fill-opacity="0.10" stroke="${color}" stroke-width="2" rx="3" />
            <rect x="${x}" y="${Math.max(0, y - 16)}" width="42" height="16" fill="${color}" rx="3" />
            <text x="${x + 21}" y="${Math.max(12, y - 4)}" text-anchor="middle" fill="#FFFFFF" font-family="IBM Plex Mono, monospace" font-size="10" font-weight="600">${conf.toFixed(2)}</text>
          </g>
        `;
      })
      .join("");
  }

  function renderDiffTable(diffs) {
    const keys = Object.keys(diffs || {});
    if (!keys.length) return "";
    const rows = keys
      .map(
        (field) => `
          <tr>
            <td class="mono">${escapeHtml(field)}</td>
            <td class="muted">${escapeHtml(diffs[field].existing)}</td>
            <td><strong>${escapeHtml(diffs[field].captured)}</strong></td>
          </tr>
        `
      )
      .join("");
    return `
      <table class="diff-table">
        <thead>
          <tr><th>Field</th><th>Existing CRM Value</th><th>New Capture Value</th></tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    `;
  }

  function renderInspector() {
    const cap = state.captures.find((c) => c.capture_id === state.selectedId);
    if (!cap) {
      els.inspector.innerHTML = `<div class="empty-state">Select a capture from the queue to inspect.</div>`;
      return;
    }

    const n = cap.normalized;
    const plan = cap.routing_plan;
    const gov = cap.governance;
    const suggested = gov.suggested_fixes || {};
    const hasSuggestedEmail = Boolean(suggested.email);
    const disabledAttr = state.staticMode ? "disabled" : "";

    const checksHtml = (gov.checks || [])
      .map((chk) => {
        const pillCls = chk.status === "PASS" ? "pill-ok" : chk.status === "WARN" ? "pill-warn" : "pill-bad";
        return `
          <div class="check-row">
            <div class="check-main">
              <span class="pill ${pillCls}">${escapeHtml(chk.status)}</span>
              <div>
                <div class="check-code">${escapeHtml(chk.code)}</div>
                <div class="check-detail">${escapeHtml(chk.detail)}</div>
              </div>
            </div>
          </div>
        `;
      })
      .join("");

    els.inspector.innerHTML = `
      <div class="inspector-head">
        <div>
          <h2>${escapeHtml(n.full_name || "Unreadable / Non-Lead Capture")}</h2>
          <p class="inspector-sub">
            <span class="mono">${escapeHtml(cap.capture_id)}</span>
            | Hash <span class="mono">${escapeHtml(cap.capture_hash)}</span>
            | Captured by ${escapeHtml(cap.captured_by)}
          </p>
        </div>
        <div class="head-badges">
          ${statusPill(cap.review_status)}
          ${commitPill(cap.commit_status, cap.committed_record_id)}
        </div>
      </div>

      <div class="evidence-grid">
        <div class="panel">
          <div class="panel-head">
            <h3>Vision Evidence &amp; OCR Boxes</h3>
            <label class="toggle-label">
              <input id="toggle-ocr" type="checkbox" ${state.showOcrBoxes ? "checked" : ""}>
              Show OCR Boxes
            </label>
          </div>
          <div class="badge-stage">
            <img src="${badgeImageSrc(cap)}" alt="Badge capture ${escapeHtml(cap.capture_id)}">
            <svg class="ocr-overlay ${state.showOcrBoxes ? "" : "hidden"}" viewBox="0 0 640 400" preserveAspectRatio="xMidYMid meet">
              ${renderOcrBoxesSvg(cap.ocr_predictions)}
            </svg>
          </div>
          <div class="booth-note">
            <strong>Booth note:</strong> ${escapeHtml(cap.booth_notes || "None")}
            <br><strong>Extraction note:</strong> ${escapeHtml(cap.extraction_notes || "None")}
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">
            <h3>Salesforce Deduplication &amp; Routing Plan</h3>
            <span class="pill pill-brand">${escapeHtml(plan.action)}</span>
          </div>
          <div class="kv-grid">
            <div class="kv-item">
              <div class="kv-label">Dedup Path</div>
              <div class="kv-val mono">${escapeHtml(plan.dedup_path)}</div>
            </div>
            <div class="kv-item">
              <div class="kv-label">Target Object</div>
              <div class="kv-val mono">${escapeHtml(plan.target_object)}</div>
            </div>
            <div class="kv-item">
              <div class="kv-label">Assigned Owner</div>
              <div class="kv-val">${escapeHtml(plan.owner_name || "Unassigned")}</div>
            </div>
            <div class="kv-item">
              <div class="kv-label">Segment / Territory / SLA</div>
              <div class="kv-val">${escapeHtml(plan.segment)} | ${escapeHtml(plan.territory)}${plan.sla_minutes ? " | " + plan.sla_minutes + "m SLA" : ""}</div>
            </div>
            <div class="kv-item">
              <div class="kv-label">Matched CRM Record</div>
              <div class="kv-val mono">${escapeHtml(plan.matched_record_id || "Net-New")}</div>
            </div>
            <div class="kv-item">
              <div class="kv-label">Matched Account</div>
              <div class="kv-val">${escapeHtml(plan.matched_account_name || "None")}</div>
            </div>
          </div>
          <div class="routing-note">${escapeHtml(plan.routing_reason)}</div>
          ${renderDiffTable(plan.field_diffs)}
        </div>
      </div>

      <div class="panel" style="margin-bottom:16px">
        <div class="panel-head">
          <h3>AI Governance Checks</h3>
          ${
            hasSuggestedEmail && !state.staticMode
              ? `<button id="btn-apply-fix" type="button" class="btn btn-secondary btn-xs">Apply Suggested Email Fix (${escapeHtml(suggested.email)})</button>`
              : `<span class="mono muted" style="font-size:12px">Min OCR: ${Number(cap.quality_metrics.min_ocr_confidence || 0).toFixed(2)} | Avg: ${Number(cap.quality_metrics.avg_ocr_confidence || 0).toFixed(2)}</span>`
          }
        </div>
        <div class="checks-list">${checksHtml}</div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h3>Human-in-the-Loop Review &amp; Field Corrections</h3>
          <span class="mono muted" style="font-size:12px">Dry-run by default</span>
        </div>
        <form id="review-form">
          <div class="form-grid">
            <div class="field-group">
              <label for="f-first">First Name</label>
              <input id="f-first" name="first_name" value="${escapeHtml(n.first_name)}" ${disabledAttr}>
            </div>
            <div class="field-group">
              <label for="f-last">Last Name</label>
              <input id="f-last" name="last_name" value="${escapeHtml(n.last_name)}" ${disabledAttr}>
            </div>
            <div class="field-group">
              <label for="f-title">Job Title</label>
              <input id="f-title" name="title" value="${escapeHtml(n.title)}" ${disabledAttr}>
            </div>
            <div class="field-group">
              <label for="f-company">Company</label>
              <input id="f-company" name="company" value="${escapeHtml(n.company)}" ${disabledAttr}>
            </div>
            <div class="field-group">
              <label for="f-email">Email</label>
              <input id="f-email" name="email" value="${escapeHtml(n.email)}" ${disabledAttr}>
            </div>
            <div class="field-group">
              <label for="f-phone">Phone (E.164)</label>
              <input id="f-phone" name="phone_e164" value="${escapeHtml(n.phone_e164 || n.phone_raw)}" ${disabledAttr}>
            </div>
          </div>
          <div class="field-group" style="margin-bottom:12px">
            <label for="f-notes">Reviewer Audit Note</label>
            <input id="f-notes" name="reviewer_notes" value="${escapeHtml(cap.reviewer_notes || "")}" placeholder="Optional note explaining approval, correction, or rejection" ${disabledAttr}>
          </div>
          <div class="decision-bar">
            ${
              state.staticMode
                ? `<span class="static-note">Read-only HTML snapshot. Run <span class="mono">python3 -m src.server</span> to edit, approve, and commit interactively.</span>`
                : `
                  <div class="decision-buttons">
                    <button type="button" id="btn-approve" class="btn btn-ok">Approve &amp; Re-Route</button>
                    <button type="button" id="btn-reject" class="btn btn-danger">Reject Capture</button>
                    <button type="button" id="btn-commit-one" class="btn btn-primary" ${cap.commit_status === "COMMITTED" ? "disabled" : ""}>Commit This Record</button>
                  </div>
                  <span class="mono muted" style="font-size:12px">${cap.reviewer_actor ? "Last reviewed by " + escapeHtml(cap.reviewer_actor) : "Awaiting reviewer action"}</span>
                `
            }
          </div>
        </form>
      </div>
    `;

    const toggle = document.getElementById("toggle-ocr");
    if (toggle) {
      toggle.addEventListener("change", () => {
        state.showOcrBoxes = toggle.checked;
        const overlay = els.inspector.querySelector(".ocr-overlay");
        if (overlay) overlay.classList.toggle("hidden", !state.showOcrBoxes);
      });
    }

    const fixBtn = document.getElementById("btn-apply-fix");
    if (fixBtn) {
      fixBtn.addEventListener("click", () => {
        const emailInput = document.getElementById("f-email");
        if (emailInput) emailInput.value = suggested.email;
        showToast(`Applied suggested email fix (${suggested.email}). Click Approve & Re-Route to save.`, "ok");
      });
    }

    if (!state.staticMode) {
      document.getElementById("btn-approve").addEventListener("click", () => submitDecision(cap.capture_id, "APPROVE"));
      document.getElementById("btn-reject").addEventListener("click", () => submitDecision(cap.capture_id, "REJECT"));
      document.getElementById("btn-commit-one").addEventListener("click", () => commitRecords(cap.capture_id));
    }
  }

  async function submitDecision(captureId, decision) {
    const form = document.getElementById("review-form");
    const overrides = {
      first_name: form.querySelector("#f-first").value,
      last_name: form.querySelector("#f-last").value,
      title: form.querySelector("#f-title").value,
      company: form.querySelector("#f-company").value,
      email: form.querySelector("#f-email").value,
      phone_e164: form.querySelector("#f-phone").value,
    };
    const notes = form.querySelector("#f-notes").value;

    const resp = await fetch("/api/decision", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        capture_id: captureId,
        decision,
        actor: "RevOps Console",
        notes,
        field_overrides: overrides,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) {
      showToast(data.error || "Failed to save decision.", "warn");
      return;
    }
    state.summary = data.summary;
    state.captures = data.captures;
    await refreshUpsertPlan();
    renderAll();
    showToast(`${captureId} marked ${decision} and routing recalculated.`, "ok");
  }

  async function commitRecords(captureId = null) {
    const resp = await fetch("/api/commit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ capture_id: captureId, actor: "RevOps Console" }),
    });
    const data = await resp.json();
    if (!resp.ok) {
      showToast(data.error || "Commit failed.", "warn");
      return;
    }
    state.summary = data.summary;
    state.captures = data.captures;
    state.upsertPlan = data.upsert_plan;
    renderAll();
    const committed = (data.results || []).filter((r) => r.result === "COMMITTED").length;
    const already = (data.results || []).filter((r) => r.result === "ALREADY_COMMITTED").length;
    showToast(`Commit finished: ${committed} newly written, ${already} already committed (idempotent).`, "ok");
  }

  async function resetDemo() {
    const resp = await fetch("/api/reset", { method: "POST" });
    const data = await resp.json();
    state.summary = data.summary;
    state.captures = data.captures;
    state.upsertPlan = data.upsert_plan;
    state.selectedId = state.captures[0]?.capture_id || null;
    renderAll();
    showToast("Demo CRM sandbox reset to clean dry-run staging state.", "ok");
  }

  async function refreshUpsertPlan() {
    if (state.staticMode) return;
    const resp = await fetch("/api/export/upsert-plan");
    if (resp.ok) state.upsertPlan = await resp.json();
  }

  function downloadUpsertJson() {
    if (!state.upsertPlan) return;
    const blob = new Blob([JSON.stringify(state.upsertPlan, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "salesforce_upsert_plan.json";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  function renderAll() {
    renderTopMode();
    renderKpis();
    renderQueue();
    renderInspector();
  }

  async function boot() {
    els.filterBar.querySelectorAll(".filter-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.filter = chip.getAttribute("data-filter");
        els.filterBar.querySelectorAll(".filter-chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        renderQueue();
        renderInspector();
      });
    });

    els.btnExport.addEventListener("click", downloadUpsertJson);
    els.btnReset.addEventListener("click", resetDemo);
    els.btnCommitAll.addEventListener("click", () => commitRecords(null));

    if (window.__STATIC_SNAPSHOT__) {
      const snap = window.__STATIC_SNAPSHOT__;
      state.staticMode = true;
      state.summary = snap.summary;
      state.captures = snap.captures;
      state.upsertPlan = snap.upsert_plan;
      state.selectedId = state.captures[0]?.capture_id || null;
      renderAll();
      return;
    }

    const resp = await fetch("/api/state");
    const data = await resp.json();
    state.staticMode = false;
    state.summary = data.summary;
    state.captures = data.captures;
    state.upsertPlan = data.upsert_plan;
    state.selectedId = state.captures[0]?.capture_id || null;
    renderAll();
  }

  boot();
})();
