// ==========================================
// SYLLABIX INTELLIGENCE v2 PANELS
// Rebalance (MCTS), syllabus ingest, and conflict-safe undo/restore.
// Depends on postJson/getJson from ai.js. All dynamic text uses textContent.
// ==========================================

(function () {
    const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
    let lastPlan = null;
    let lastIngest = null;

    function el(tag, attrs = {}, ...children) {
        const node = document.createElement(tag);
        Object.entries(attrs).forEach(([k, v]) => {
            if (k === "class") node.className = v;
            else if (k === "text") node.textContent = v;
            else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
            else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v === true ? "" : v);
        });
        children.flat().forEach(c => {
            if (c === null || c === undefined || c === false) return;
            node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
        });
        return node;
    }

    function notice(container, message, kind = "info") {
        container.replaceChildren(el("div", { class: `intel-notice ${kind}`, text: message }));
    }

    function fmtTime(iso) {
        const d = new Date(iso);
        return d.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
    }

    function pct(x) { return `${Math.round((x || 0) * 100)}%`; }

    // --------------------------------------------------------------
    // Tabs
    // --------------------------------------------------------------
    function initTabs() {
        document.querySelectorAll(".intel-tab").forEach(tab => {
            tab.addEventListener("click", () => {
                document.querySelectorAll(".intel-tab").forEach(t => {
                    t.classList.toggle("active", t === tab);
                    t.setAttribute("aria-selected", t === tab ? "true" : "false");
                });
                document.querySelectorAll(".intel-panel").forEach(p => {
                    p.hidden = p.dataset.panel !== tab.dataset.tab;
                });
                if (tab.dataset.tab === "history") refreshRevisions();
                if (tab.dataset.tab === "rebalance") loadPreferences();
            });
        });
    }

    // --------------------------------------------------------------
    // Preferences + calendars
    // --------------------------------------------------------------
    let prefsLoaded = false;

    async function loadPreferences(force = false) {
        if (prefsLoaded && !force) return;
        const form = document.getElementById("prefsForm");
        if (!form) return;
        try {
            const data = await getJson("/api/intelligence/preferences");
            const p = data.preferences;
            ["work_start", "work_end", "peak_start", "peak_end", "buffer_minutes", "block_minutes",
             "max_daily_minutes", "horizon_days"].forEach(k => { form.elements[k].value = p[k]; });
            form.elements.semester_start_date.value = p.semester_start_date || "";
            const ingestStart = document.getElementById("ingestSemesterStart");
            if (ingestStart && !ingestStart.value) ingestStart.value = p.semester_start_date || "";

            const days = new Set(String(p.work_days).split(",").map(Number));
            const fs = document.getElementById("workDays");
            fs.querySelectorAll("label").forEach(n => n.remove());
            WEEKDAYS.forEach((name, i) => {
                fs.appendChild(el("label", { class: "weekday" },
                    el("input", { type: "checkbox", name: "work_days", value: String(i), checked: days.has(i) }), name));
            });

            const v = data.velocity;
            document.getElementById("velocityNote").textContent = v.samples
                ? `Focus velocity: tasks take you ${v.ratio}× your estimates (from ${v.samples} completed task${v.samples === 1 ? "" : "s"}). Durations are scaled automatically.`
                : "Focus velocity: link focus sessions to tasks to calibrate time estimates automatically.";
            prefsLoaded = true;
        } catch (e) {
            notice(document.getElementById("rebalanceResult"), e.message, "error");
        }
        loadCalendars();
    }

    async function loadCalendars() {
        const box = document.getElementById("calendarList");
        if (!box) return;
        try {
            const { calendars } = await getJson("/api/intelligence/calendars");
            box.replaceChildren();
            if (!calendars.length) return;
            box.appendChild(el("p", { class: "intel-note", text: "Hidden calendars are ignored when finding busy time:" }));
            calendars.forEach(c => {
                const cb = el("input", { type: "checkbox", checked: !c.is_hidden });
                cb.addEventListener("change", async () => {
                    try {
                        await postJson(`/api/intelligence/calendars/${c.id}`, { is_hidden: !cb.checked });
                    } catch (e) {
                        cb.checked = !cb.checked;
                        alert(e.message);
                    }
                });
                box.appendChild(el("label", { class: "calendar-toggle" }, cb, `${c.name} (${c.provider})`));
            });
        } catch (e) { /* non-critical */ }
    }

    window.savePreferences = async function (event) {
        event.preventDefault();
        const form = event.target;
        const payload = {};
        ["work_start", "work_end", "peak_start", "peak_end", "buffer_minutes", "block_minutes",
         "max_daily_minutes", "horizon_days", "semester_start_date"].forEach(k => { payload[k] = form.elements[k].value; });
        payload.work_days = [...form.querySelectorAll('input[name="work_days"]:checked')].map(i => Number(i.value));
        try {
            await postJson("/api/intelligence/preferences", payload);
            notice(document.getElementById("rebalanceResult"), "Preferences saved.", "success");
        } catch (e) {
            notice(document.getElementById("rebalanceResult"), e.message, "error");
        }
    };

    // --------------------------------------------------------------
    // Rebalance
    // --------------------------------------------------------------
    window.runRebalance = async function () {
        const btn = document.getElementById("rebalanceBtn");
        const out = document.getElementById("rebalanceResult");
        btn.disabled = true;
        notice(out, "Searching thousands of schedule variations…");
        try {
            const plan = await postJson("/api/intelligence/rebalance", {});
            lastPlan = plan;
            renderPlan(plan);
        } catch (e) {
            notice(out, e.message, "error");
        } finally {
            btn.disabled = false;
        }
    };

    function renderPlan(plan) {
        const out = document.getElementById("rebalanceResult");
        out.replaceChildren();
        if (plan.empty) {
            notice(out, plan.message || "Nothing to schedule.");
            return;
        }
        out.appendChild(el("p", { class: "intel-note",
            text: `${plan.iterations.toLocaleString()} MCTS iterations in ${plan.elapsed_ms} ms · ${plan.task_count} task(s)` }));
        (plan.warnings || []).forEach(w => out.appendChild(el("div", { class: "intel-notice warn", text: w })));

        plan.options.forEach((opt, idx) => {
            const card = el("div", { class: `plan-option${idx === 0 ? " best" : ""}` });
            card.appendChild(el("div", { class: "plan-head" },
                el("strong", { text: opt.label }),
                el("span", { class: "score", text: `Score ${opt.reward.toFixed(2)}` })));
            card.appendChild(el("p", { class: "intel-note", text: opt.description }));
            if (opt.equivalent_to && opt.equivalent_to.length) {
                card.appendChild(el("p", { class: "intel-note",
                    text: `${opt.equivalent_to.join(" and ")} produced this same plan, so only one option is shown.` }));
            }

            const comps = el("div", { class: "components" });
            [["deadline", "Deadlines"], ["prereq", "Order"], ["peak", "Energy"], ["balance", "Balance"],
             ["churn", "Stability"], ["earliness", "Slack"]].forEach(([k, label]) => {
                comps.appendChild(el("span", { class: "component", title: label },
                    el("span", { text: label }), el("b", { text: pct(opt.components[k]) })));
            });
            card.appendChild(comps);

            const lateNote = opt.late_blocks ? ` · ${opt.late_blocks} late` : "";
            const moved = opt.moved_near_blocks ? ` · moves ${opt.moved_near_blocks} block(s) in the next 48h` : "";
            card.appendChild(el("p", { class: "intel-note",
                text: `${opt.blocks.length} block(s)${lateNote}${moved}${opt.unscheduled.length ? ` · ${opt.unscheduled.length} unscheduled` : ""}` }));

            card.appendChild(renderDayMetrics(opt.day_metrics));

            const list = el("ol", { class: "plan-blocks" });
            opt.blocks.slice(0, 12).forEach(b => list.appendChild(el("li", { class: b.late ? "late" : "" },
                el("span", { text: fmtTime(b.start) }),
                ` ${b.title}${b.chunk_count > 1 ? ` (${b.chunk_index}/${b.chunk_count})` : ""}`)));
            if (opt.blocks.length > 12) list.appendChild(el("li", { class: "more", text: `+${opt.blocks.length - 12} more` }));
            card.appendChild(list);

            card.appendChild(el("button", {
                type: "button", class: `glass-btn ${idx === 0 ? "primary" : ""} full-width`,
                text: `Apply ${opt.label}`, onclick: () => applyPlan(opt.key),
            }));
            out.appendChild(card);
        });
    }

    function renderDayMetrics(days) {
        const wrap = el("div", { class: "day-metrics", role: "img", "aria-label": "Daily load and risk" });
        days.forEach(d => {
            const date = new Date(`${d.date}T12:00:00`);
            const height = Math.min(100, Math.round((d.load_ratio || 0) * 100));
            wrap.appendChild(el("div", {
                class: `day risk-${d.risk_level}`,
                title: `${d.date}: ${d.scheduled_minutes} min planned of ${d.capacity_minutes} free · risk ${d.risk_level}`,
            },
                el("div", { class: "bar" }, el("span", { style: `height:${height}%` })),
                el("small", { text: date.toLocaleDateString(undefined, { weekday: "narrow" }) })));
        });
        return wrap;
    }

    async function applyPlan(optionKey) {
        const out = document.getElementById("rebalanceResult");
        if (!lastPlan) return;
        try {
            const res = await postJson("/api/intelligence/rebalance/apply", { proposal_id: lastPlan.proposal_id, option: optionKey });
            lastPlan = null;
            notice(out, `${res.summary}. You can undo this from History.`, "success");
            refreshRevisions();
        } catch (e) {
            notice(out, e.message, e.code === "PLAN_STALE" ? "warn" : "error");
        }
    }

    // --------------------------------------------------------------
    // Syllabus ingest
    // --------------------------------------------------------------
    window.runIngest = async function (event) {
        event.preventDefault();
        const form = event.target;
        const out = document.getElementById("ingestResult");
        const btn = document.getElementById("ingestBtn");
        const body = new FormData(form);
        const file = form.elements.file.files[0];
        if (!file) body.delete("file");
        if (!file && !String(body.get("text") || "").trim()) {
            notice(out, "Choose a PDF or paste the syllabus text.", "warn");
            return;
        }
        btn.disabled = true;
        notice(out, file ? "Reading your PDF and extracting tasks…" : "Extracting tasks…");
        try {
            const res = await fetch("/api/intelligence/ingest", {
                method: "POST",
                headers: { "X-CSRF-Token": getCsrfToken(), "X-Requested-With": "XMLHttpRequest" },
                body,
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                if (data.code === "AI_NOT_CONFIGURED" && window.setAiConfigured) setAiConfigured(false);
                throw new Error(data.error || "Import failed.");
            }
            lastIngest = data;
            renderIngest(data);
        } catch (e) {
            notice(out, e.message, "error");
        } finally {
            btn.disabled = false;
        }
    };

    function renderIngest(data) {
        const out = document.getElementById("ingestResult");
        out.replaceChildren();
        out.appendChild(el("h4", { text: data.course_name || "Extracted items" }));
        (data.warnings || []).forEach(w => out.appendChild(el("div", { class: "intel-notice warn", text: w })));

        const byRef = Object.fromEntries(data.items.map(i => [i.ref, i]));
        const list = el("div", { class: "ingest-items" });
        data.items.forEach(item => {
            const deps = item.depends_on.map(r => byRef[r]?.title || r).join(", ");
            list.appendChild(el("label", { class: "ingest-item" },
                el("input", { type: "checkbox", value: item.ref, checked: true }),
                el("div", {},
                    el("strong", { text: item.title }),
                    el("p", { class: "intel-note", text:
                        `${item.kind} · ${item.due_date ? `due ${item.due_date}${item.due_time ? " " + item.due_time : ""}` : "no date"}`
                        + (item.due_expression ? ` (“${item.due_expression}”)` : "")
                        + ` · ~${item.estimated_minutes} min`
                        + (item.subtasks.length ? ` · ${item.subtasks.length} step(s)` : "") }),
                    deps ? el("p", { class: "intel-note deps", text: `After: ${deps}` }) : null)));
        });
        out.appendChild(list);
        out.appendChild(el("button", {
            type: "button", class: "glass-btn primary full-width", text: "Add selected to Planner",
            onclick: applyIngest,
        }));
    }

    async function applyIngest() {
        const out = document.getElementById("ingestResult");
        if (!lastIngest) return;
        const refs = [...out.querySelectorAll(".ingest-item input:checked")].map(i => i.value);
        if (!refs.length) {
            notice(out, "Select at least one item.", "warn");
            return;
        }
        try {
            const res = await postJson("/api/intelligence/ingest/apply", { proposal_id: lastIngest.proposal_id, refs });
            lastIngest = null;
            notice(out, `${res.summary}. Prerequisites were added automatically. Open Rebalance to schedule study time.`, "success");
            refreshRevisions();
        } catch (e) {
            notice(out, e.message, "error");
        }
    }

    // --------------------------------------------------------------
    // Revisions / undo with conflict resolution
    // --------------------------------------------------------------
    async function refreshRevisions() {
        const box = document.getElementById("revisionList");
        if (!box) return;
        try {
            const { revisions } = await getJson("/api/intelligence/revisions");
            box.replaceChildren();
            if (!revisions.length) {
                notice(box, "No AI changes yet.");
                return;
            }
            revisions.forEach(rev => {
                const changes = rev.changes.map(c => `${c.n} ${c.entity_type} ${c.action}`).join(", ") || "no changes";
                const row = el("div", { class: `revision status-${rev.status}` },
                    el("div", { class: "plan-head" },
                        el("strong", { text: rev.summary || rev.kind }),
                        el("span", { class: "badge", text: rev.status.replace("_", " ") })),
                    el("p", { class: "intel-note", text: `${rev.created_at} · ${changes}` }));
                const actions = el("div", { class: "revision-actions" });
                if (rev.status !== "undone") {
                    actions.appendChild(el("button", { type: "button", class: "glass-btn", text: "Undo",
                        onclick: () => revert(rev.id, "undo", row) }));
                }
                if (rev.status !== "applied") {
                    actions.appendChild(el("button", { type: "button", class: "glass-btn", text: "Restore AI version",
                        onclick: () => revert(rev.id, "restore", row) }));
                }
                row.appendChild(actions);
                box.appendChild(row);
            });
        } catch (e) {
            notice(box, e.message, "error");
        }
    }
    window.refreshRevisions = refreshRevisions;

    async function revert(revisionId, direction, row, resolutions = {}) {
        try {
            const res = await postJson(`/api/intelligence/revisions/${revisionId}/${direction}`, { resolutions });
            const sync = res.pending_calendar_sync
                ? ` ${res.pending_calendar_sync} synced calendar event(s) will be updated on your next calendar sync.` : "";
            const kept = res.kept_manual ? ` Kept ${res.kept_manual} manual edit(s).` : "";
            await refreshRevisions();
            const box = document.getElementById("revisionList");
            box.prepend(el("div", { class: "intel-notice success",
                text: `${direction === "undo" ? "Undone" : "Restored"}: ${res.changed} change(s).${kept}${sync}` }));
        } catch (e) {
            if (e.code === "REVISION_CONFLICT") {
                showConflicts(revisionId, direction, row, e.data.conflicts);
            } else {
                alert(e.message);
            }
        }
    }

    function showConflicts(revisionId, direction, row, conflicts) {
        row.querySelector(".conflict-box")?.remove();
        const box = el("div", { class: "conflict-box", role: "group", "aria-label": "Resolve conflicts" },
            el("p", { text: `${conflicts.length} item(s) were edited after this AI change. Choose what to keep:` }));
        const choices = {};
        conflicts.forEach(c => {
            choices[c.item_id] = "keep_manual";
            const name = `conflict-${revisionId}-${c.item_id}`;
            const fields = c.changed_fields.length ? `Changed: ${c.changed_fields.join(", ")}` : "";
            const keep = el("input", { type: "radio", name, value: "keep_manual", checked: true });
            const over = el("input", { type: "radio", name, value: "overwrite" });
            [keep, over].forEach(r => r.addEventListener("change", () => { choices[c.item_id] = r.value; }));
            box.appendChild(el("div", { class: "conflict" },
                el("strong", { text: `${c.entity_type === "task" ? "Task" : "Event"}: ${c.title || "#" + c.entity_id}` }),
                fields ? el("p", { class: "intel-note", text: fields }) : null,
                el("label", {}, keep, " Keep my manual edit"),
                el("label", {}, over, direction === "undo" ? " Restore the pre-AI version" : " Restore the AI version")));
        });
        box.appendChild(el("button", { type: "button", class: "glass-btn primary", text: "Apply choices",
            onclick: () => revert(revisionId, direction, row, choices) }));
        row.appendChild(box);
    }

    // --------------------------------------------------------------
    document.addEventListener("DOMContentLoaded", () => {
        initTabs();
        const file = document.getElementById("syllabusFile");
        if (file) file.addEventListener("change", () => {
            const label = document.getElementById("syllabusFileLabel");
            label.textContent = file.files[0] ? `📄 ${file.files[0].name}` : "Choose a PDF (max 10 MB)";
        });
    });
})();
