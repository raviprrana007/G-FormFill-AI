(() => {
  const $ = (id) => document.getElementById(id);

  let setupMode = "scan";
  let dryRunMode = false;
  let setupReady = false;
  let eventSource = null;
  let lastResumeIndex = 1;

  // Helpers
  function showAlert(el, message, kind = "ok") {
    el.textContent = message;
    el.className = `alert ${kind}`;
    el.classList.remove("hidden");
  }

  function hideAlert(el) {
    el.classList.add("hidden");
  }

  function setRunBadge(status, completed, total) {
    const badge = $("top-run-badge");
    badge.className = `status-pill status-${status}`;
    if (status === "running") {
      badge.textContent = `Running ${completed}/${total}`;
    } else if (status === "completed") {
      badge.textContent = "Completed";
    } else if (status === "failed") {
      badge.textContent = "Stopped (Error)";
    } else if (status === "stopped") {
      badge.textContent = "Stopped";
    } else {
      badge.textContent = "Idle";
    }
  }

  function updateStepper(stage) {
    const s1 = $("nav-step-1");
    const s2 = $("nav-step-2");
    const s3 = $("nav-step-3");
    const l12 = $("line-1-2");
    const l23 = $("line-2-3");

    [s1, s2, s3].forEach((s) => s.classList.remove("active", "done", "locked"));
    [l12, l23].forEach((l) => l.classList.remove("done"));

    if (stage === 1) {
      s1.classList.add("active");
      s2.classList.add("locked");
      s3.classList.add("locked");
    } else if (stage === 2) {
      s1.classList.add("done");
      l12.classList.add("done");
      s2.classList.add("active");
      s3.classList.add("locked");
    } else {
      s1.classList.add("done");
      s2.classList.add("done");
      l12.classList.add("done");
      l23.classList.add("done");
      s3.classList.add("active");
    }
  }

  function unlockStep2(ready) {
    setupReady = ready;
    $("card-step-2").classList.toggle("card-locked", !ready);
    $("start-run-btn").disabled = !ready;
    $("step2-lock-badge").textContent = ready ? "Ready to generate" : "Complete Step 1 first";
    $("step2-lock-badge").className = ready ? "mini-badge ok" : "mini-badge muted";
  }

  function renderSchemaSummary(summary, warnings = [], pageCount = 0) {
    if (!summary) {
      $("schema-summary-box").classList.add("hidden");
      $("setup-saved-badges").classList.add("hidden");
      return;
    }

    $("setup-saved-badges").classList.remove("hidden");
    $("schema-summary-box").classList.remove("hidden");
    $("schema-form-title").textContent = summary.form_title;
    const pageText = pageCount > 0 ? ` · ${pageCount} page(s)` : "";
    $("schema-meta").textContent =
      `${summary.schema_path} · ${summary.question_count} question(s) (${summary.entry_count} entries)${pageText}`;

    const pills = $("schema-types-row");
    pills.innerHTML = "";
    Object.entries(summary.type_counts || {}).forEach(([t, n]) => {
      const span = document.createElement("span");
      span.className = "type-pill";
      span.textContent = `${t}: ${n}`;
      pills.appendChild(span);
    });

    const warnBox = $("schema-warnings");
    if (warnings && warnings.length) {
      warnBox.innerHTML = warnings.map((w) => `• ${escapeHtml(w)}`).join("<br>");
      warnBox.classList.remove("hidden");
    } else {
      warnBox.classList.add("hidden");
    }
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text ?? "";
    return div.innerHTML;
  }

  function formatShortTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function appendLogs(entries, clearFirst = false) {
    const term = $("log-terminal");
    if (clearFirst) term.innerHTML = "";
    if (!entries || !entries.length) return;
    const empty = term.querySelector(".log-empty");
    if (empty) empty.remove();

    entries.forEach((entry) => {
      const row = document.createElement("div");
      row.className = "log-line";
      row.innerHTML = `
        <span class="log-time">[${escapeHtml(formatShortTime(entry.timestamp))}]</span>
        <span class="log-${escapeHtml(entry.level)}">${escapeHtml(entry.message)}</span>
      `;
      term.appendChild(row);
    });
    term.scrollTop = term.scrollHeight;
  }

  function renderRunState(state) {
    const total = state.total_runs || 0;
    const done = state.completed_runs || 0;
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;

    $("progress-counter").textContent = `${done} / ${total}`;
    $("progress-bar").style.width = `${pct}%`;
    $("phase-percent").textContent = `${pct}%`;
    $("phase-text").textContent = state.current_phase || "Waiting to start a batch.";
    setRunBadge(state.status || "idle", done, total);

    const running = state.status === "running";
    $("start-run-btn").classList.toggle("hidden", running);
    $("stop-run-btn").classList.toggle("hidden", !running);
    $("setup-submit-btn").disabled = running;

    if (state.last_persona) {
      $("active-persona-card").classList.remove("hidden");
      $("spotlight-archetype").textContent = state.last_persona.archetype || "—";
      $("spotlight-meta").textContent =
        `${state.last_persona.id} · ${state.last_persona.tone_hint} · "${state.last_persona.sample_phrase}"`;
    }

    const errPanel = $("error-panel");
    if (state.status === "failed" && state.error_message) {
      errPanel.classList.remove("hidden");
      $("error-detail-text").textContent = state.error_message;
      lastResumeIndex = state.resume_index || state.start_index || 1;
      $("resume-btn").textContent = `Resume from #${lastResumeIndex}`;
      const shot = $("error-screenshot-img");
      if (state.error_screenshot) {
        shot.src = `${state.error_screenshot}?t=${Date.now()}`;
        shot.classList.remove("hidden");
      } else {
        shot.classList.add("hidden");
      }
    } else {
      errPanel.classList.add("hidden");
    }

    if (running) {
      updateStepper(3);
    } else if (setupReady && (state.status === "completed" || state.status === "failed" || state.status === "stopped")) {
      updateStepper(3);
    } else if (setupReady) {
      updateStepper(2);
    } else {
      updateStepper(1);
    }
  }

  function renderHistory(rows, memory) {
    $("top-total-completed").textContent = String(memory?.total_completed ?? 0);

    const tbody = $("history-tbody");
    if (!rows || !rows.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">No runs logged yet.</td></tr>`;
    } else {
      tbody.innerHTML = rows.map((r) => {
        const st = (r.status || "").toLowerCase();
        const tagClass = st === "success" ? "tag-success" : st === "dryrun" ? "tag-dryrun" : "tag-failed";
        const details = r.error_message || r.sentiment_bias || "—";
        return `
          <tr>
            <td class="mono">${escapeHtml(r.run_index)}</td>
            <td><span class="tag ${tagClass}">${escapeHtml(r.status)}</span></td>
            <td>${escapeHtml(r.archetype || "—")}</td>
            <td>${escapeHtml(r.tone_hint || "—")}</td>
            <td class="mono">${escapeHtml((r.timestamp || "").replace("T", " ").slice(0, 19))}</td>
            <td title="${escapeHtml(details)}">${escapeHtml(details.slice(0, 72))}${details.length > 72 ? "…" : ""}</td>
          </tr>
        `;
      }).join("");
    }

    const memGrid = $("panel-memory");
    const list = memory?.recent_personas || [];
    if (!list.length) {
      memGrid.innerHTML = `<div class="empty-cell">No completed personas stored yet.</div>`;
    } else {
      memGrid.innerHTML = list.map((p) => `
        <div class="memory-card">
          <div class="memory-card-id">${escapeHtml(p.id)} · ${escapeHtml(p.sentiment_bias)}</div>
          <div class="memory-card-arch">${escapeHtml(p.archetype)}</div>
          <div class="memory-card-phrase">"${escapeHtml(p.sample_phrase)}"</div>
        </div>
      `).join("");
    }
  }

  async function refreshHistory() {
    const res = await fetch("/api/history?limit=40");
    if (!res.ok) return;
    const data = await res.json();
    renderHistory(data.rows, data.memory);
    if (data.suggested_start_index) {
      $("start-index").value = data.suggested_start_index;
    }
  }

  function startSSE() {
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    eventSource = new EventSource("/api/run/stream");
    eventSource.onmessage = (evt) => {
      try {
        const snap = JSON.parse(evt.data);
        renderRunState(snap.state);
        appendLogs(snap.logs);
        if (snap.state.status !== "running") {
          eventSource.close();
          eventSource = null;
          refreshHistory();
        }
      } catch (err) {
        console.error("SSE parse error", err);
      }
    };
    eventSource.onerror = () => {
      if (eventSource) {
        eventSource.close();
        eventSource = null;
      }
    };
  }

  async function loadInitialStatus() {
    const res = await fetch("/api/status");
    if (!res.ok) return;
    const data = await res.json();

    $("top-env-status").textContent = data.has_api_key ? `Saved (${data.masked_key})` : "Missing";
    $("api-key-saved-note").textContent = data.has_api_key
      ? `Saved in .env (${data.masked_key}) — leave blank to keep`
      : "";

    if (data.active_form_url) {
      $("form-url").value = data.active_form_url;
    }

    const select = $("existing-schema-select");
    select.innerHTML = "";
    (data.available_schemas || []).forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s;
      opt.textContent = s;
      if (s === data.active_schema_path) opt.selected = true;
      select.appendChild(opt);
    });

    if (data.schema_summary) {
      renderSchemaSummary(data.schema_summary);
    }

    const ready = Boolean(data.has_api_key && data.active_form_url && data.schema_summary);
    unlockStep2(ready);
    $("start-index").value = data.suggested_start_index || 1;

    renderRunState(data.run.state);
    if (data.run.logs && data.run.logs.length) {
      appendLogs(data.run.logs, true);
    }
    if (data.run.state.status === "running") {
      startSSE();
    }

    await refreshHistory();
  }

  // Event bindings
  $("toggle-key-btn").addEventListener("click", () => {
    const input = $("api-key");
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    $("toggle-key-btn").textContent = show ? "Hide" : "Show";
  });

  $("mode-scan-btn").addEventListener("click", () => {
    setupMode = "scan";
    $("mode-scan-btn").classList.add("active");
    $("mode-existing-btn").classList.remove("active");
    $("existing-schema-wrap").classList.add("hidden");
    $("setup-btn-label").textContent = "Save .env & Generate JSON Schema";
  });

  $("mode-existing-btn").addEventListener("click", () => {
    setupMode = "existing";
    $("mode-existing-btn").classList.add("active");
    $("mode-scan-btn").classList.remove("active");
    $("existing-schema-wrap").classList.remove("hidden");
    $("setup-btn-label").textContent = "Save .env & Load Existing JSON";
  });

  $("run-mode-live").addEventListener("click", () => {
    dryRunMode = false;
    $("run-mode-live").classList.add("active");
    $("run-mode-dry").classList.remove("active");
    $("start-run-btn").textContent = "Start Generating Responses";
  });

  $("run-mode-dry").addEventListener("click", () => {
    dryRunMode = true;
    $("run-mode-dry").classList.add("active");
    $("run-mode-live").classList.remove("active");
    $("start-run-btn").textContent = "Run Dry Preview (No Submit)";
  });

  document.querySelectorAll(".pill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".pill-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      $("total-runs").value = btn.dataset.count;
    });
  });

  $("total-runs").addEventListener("input", () => {
    const val = $("total-runs").value;
    document.querySelectorAll(".pill-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.count === val);
    });
  });

  $("temperature-input").addEventListener("input", () => {
    $("temp-display").textContent = Number($("temperature-input").value).toFixed(1);
  });

  // Setup submit (writes .env + JSON)
  $("setup-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const alert = $("setup-alert");
    hideAlert(alert);

    const formUrl = $("form-url").value.trim();
    const apiKey = $("api-key").value.trim();
    const existingPath = $("existing-schema-select").value;

    $("setup-submit-btn").disabled = true;
    $("setup-spinner").classList.remove("hidden");
    $("setup-btn-label").textContent =
      setupMode === "scan" ? "Scanning Google Form pages…" : "Validating & saving…";

    try {
      const res = await fetch("/api/setup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          form_url: formUrl,
          api_key: apiKey,
          mode: setupMode,
          existing_schema_path: existingPath,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || "Setup failed.");
      }

      $("api-key").value = "";
      $("top-env-status").textContent = `Saved (${data.masked_key})`;
      $("api-key-saved-note").textContent = `Saved in .env (${data.masked_key}) — leave blank to keep`;
      renderSchemaSummary(data.schema_summary, data.warnings, data.page_count);
      $("schema-editor").value = JSON.stringify(data.schema_data, null, 2);
      $("start-index").value = data.suggested_start_index || 1;
      unlockStep2(true);
      updateStepper(2);
      showAlert(
        alert,
        `Saved .env and ${data.schema_summary.schema_path} (${data.schema_summary.question_count} questions). Now pick how many responses to generate in Step 2!`,
        "ok"
      );
      $("card-step-2").scrollIntoView({ behavior: "smooth", block: "start" });
      $("total-runs").focus();
      $("total-runs").select();
    } catch (err) {
      showAlert(alert, err.message, "err");
    } finally {
      $("setup-submit-btn").disabled = false;
      $("setup-spinner").classList.add("hidden");
      $("setup-btn-label").textContent =
        setupMode === "scan" ? "Save .env & Generate JSON Schema" : "Save .env & Load Existing JSON";
    }
  });

  // Schema preview/editor
  $("toggle-editor-btn").addEventListener("click", async () => {
    const wrap = $("schema-editor-wrap");
    const opening = wrap.classList.contains("hidden");
    wrap.classList.toggle("hidden");
    if (opening) {
      const res = await fetch("/api/schema");
      if (res.ok) {
        const data = await res.json();
        $("schema-editor").value = JSON.stringify(data.schema_data, null, 2);
      }
    }
  });

  $("save-schema-btn").addEventListener("click", async () => {
    const status = $("editor-status");
    try {
      const parsed = JSON.parse($("schema-editor").value);
      const res = await fetch("/api/schema", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ schema_data: parsed }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Save failed.");
      renderSchemaSummary(data.summary);
      status.textContent = "Validated & saved successfully.";
      status.style.color = "#6ee7b7";
    } catch (err) {
      status.textContent = err.message;
      status.style.color = "#fda4af";
    }
  });

  // Start run
  $("run-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const alert = $("run-alert");
    hideAlert(alert);

    const payload = {
      total_runs: Number($("total-runs").value),
      start_index: Number($("start-index").value),
      min_delay: Number($("min-delay").value),
      max_delay: Number($("max-delay").value),
      headless: $("headless-toggle").checked,
      dry_run: dryRunMode,
      model: $("model-input").value.trim() || "gemini-3.5-flash-lite",
      temperature: Number($("temperature-input").value),
      browser_reset_every: 50,
    };

    try {
      const res = await fetch("/api/run/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Could not start batch.");

      $("log-terminal").innerHTML = "";
      renderRunState(data.snapshot.state);
      appendLogs(data.snapshot.logs);
      startSSE();
      $("card-step-3").scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (err) {
      showAlert(alert, err.message, "err");
    }
  });

  $("stop-run-btn").addEventListener("click", async () => {
    await fetch("/api/run/stop", { method: "POST" });
  });

  $("resume-btn").addEventListener("click", () => {
    $("start-index").value = lastResumeIndex;
    $("card-step-2").scrollIntoView({ behavior: "smooth", block: "start" });
  });

  // Tabs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.dataset.tab;
      $("panel-history").classList.toggle("hidden", tab !== "history");
      $("panel-memory").classList.toggle("hidden", tab !== "memory");
    });
  });

  $("refresh-history-btn").addEventListener("click", refreshHistory);

  loadInitialStatus();
})();
