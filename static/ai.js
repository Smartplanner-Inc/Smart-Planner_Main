// ==========================================
// TERRA AI ASSISTANT FRONTEND CONTROLLER
// Server-backed conversation history (follows the user across devices),
// Server-Sent Events streaming, and graceful "not configured" / refusal states.
// ==========================================

function getCsrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || "";
}

/** Legacy per-user localStorage key (pre-v2 history lived only in the browser). */
function getStorageKey() {
    const usernameEl = document.querySelector('.account-username') || document.querySelector('.username');
    const username = usernameEl ? usernameEl.textContent.trim().toLowerCase() : "default";
    return `terra_chat_history_${username}`;
}

let pendingTaskProposal = null;
let pendingSchedule = [];
let currentThreadId = null;
let aiConfigured = document.body?.dataset.aiConfigured !== "false";

/** Helper to make JSON requests with CSRF headers. */
function postJson(url, payload, method = "POST") {
    return fetch(url, {
        method,
        headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": getCsrfToken(),
            "X-Requested-With": "XMLHttpRequest"
        },
        body: payload === undefined ? undefined : JSON.stringify(payload)
    }).then(async response => {
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            const err = new Error(data.error || data.message || "Request failed.");
            err.code = data.code;
            err.status = response.status;
            err.data = data;
            throw err;
        }
        return data;
    });
}

function getJson(url) {
    return fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } }).then(async r => {
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.error || "Request failed.");
        return data;
    });
}

function escapeHtml(str) {
    return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

// ------------------------------------------------------------------
// Status
// ------------------------------------------------------------------

function setAiConfigured(configured) {
    aiConfigured = configured;
    const banner = document.getElementById("aiNotConfigured");
    if (banner) banner.hidden = configured;
    const statusText = document.getElementById("terraStatusText");
    const status = document.getElementById("terraStatus");
    if (statusText) statusText.textContent = configured ? "Ready to assist" : "AI not configured";
    if (status) status.classList.toggle("offline", !configured);
}

function setStreaming(active) {
    const statusText = document.getElementById("terraStatusText");
    if (statusText && aiConfigured) statusText.textContent = active ? "Thinking…" : "Ready to assist";
}

// ------------------------------------------------------------------
// Threads + history
// ------------------------------------------------------------------

async function loadThreads(selectId = null) {
    const select = document.getElementById("threadSelect");
    let threads = [];
    try {
        threads = (await getJson("/api/ai/threads")).threads || [];
    } catch (e) {
        console.error("Could not load conversations", e);
    }
    if (select) {
        select.replaceChildren();
        const fresh = document.createElement("option");
        fresh.value = "";
        fresh.textContent = "New conversation";
        select.appendChild(fresh);
        threads.forEach(t => {
            const opt = document.createElement("option");
            opt.value = t.id;
            opt.textContent = `${t.title}${t.message_count ? ` (${t.message_count})` : ""}`;
            select.appendChild(opt);
        });
    }
    const target = selectId ?? (threads[0] ? threads[0].id : null);
    currentThreadId = target;
    if (select) select.value = target ?? "";
    return threads;
}

async function loadThreadMessages(threadId) {
    const chat = document.getElementById("chatMessages");
    if (!chat) return;
    if (!threadId) {
        resetChatUI();
        return;
    }
    try {
        const data = await getJson(`/api/ai/threads/${threadId}/messages`);
        chat.replaceChildren();
        data.messages.forEach(m => {
            if (m.role === "user") appendUserBubbleUI(m.content);
            else appendTerraBubbleUI(m.payload && m.payload.message ? { ...m.payload, status: m.status }
                : { message: m.content, suggested_actions: [], status: m.status });
        });
        if (!data.messages.length) resetChatUI();
        const lastAssistant = [...data.messages].reverse().find(m => m.role === "assistant" && m.payload);
        renderProposals(lastAssistant ? lastAssistant.payload : {});
        chat.scrollTop = chat.scrollHeight;
    } catch (e) {
        console.error("Could not load messages", e);
    }
    if (window.lucide) lucide.createIcons();
}

/** One-time migration of legacy browser-only history into the server. */
async function importLegacyHistory() {
    const key = getStorageKey();
    let legacy = [];
    try { legacy = JSON.parse(localStorage.getItem(key) || "[]"); } catch (e) { legacy = []; }
    if (!Array.isArray(legacy) || !legacy.length) return null;
    try {
        const res = await postJson("/api/ai/threads/import", { messages: legacy });
        localStorage.removeItem(key);
        return res.thread_id;
    } catch (e) {
        console.warn("Legacy chat import skipped:", e.message);
        return null;
    }
}

function resetChatUI() {
    const chat = document.getElementById("chatMessages");
    if (!chat) return;
    chat.innerHTML = `
        <div class="message terra-message">
            <div class="msg-avatar"><i data-lucide="sparkles"></i></div>
            <div class="msg-bubble">
                <p>Hello! I'm <strong>Terra</strong>, your AI scheduling assistant.</p>
                <p>What are we planning today?</p>
                <div class="suggestion-chips" id="defaultChips"></div>
            </div>
        </div>`;
    const chips = chat.querySelector("#defaultChips");
    [
        { label: "📚 Plan exam schedule", query: "Help me plan my study schedule for final exams next week." },
        { label: "📝 Break down assignment", query: "Break down my term paper into subtasks with deadlines." },
        { label: "⚡ Optimize today's schedule", query: "Organize my tasks for today by priority." }
    ].forEach(p => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "chip";
        btn.textContent = p.label;
        btn.addEventListener("click", () => usePrompt(p.query));
        chips.appendChild(btn);
    });
    renderProposals({});
    if (window.lucide) lucide.createIcons();
}

async function newChatThread() {
    currentThreadId = null;
    const select = document.getElementById("threadSelect");
    if (select) select.value = "";
    resetChatUI();
    document.getElementById("userInput")?.focus();
}

async function clearChatHistory() {
    if (!currentThreadId) {
        resetChatUI();
        return;
    }
    if (!confirm("Delete this conversation with Terra on all your devices?")) return;
    try {
        await postJson(`/api/ai/threads/${currentThreadId}/delete`, {});
    } catch (e) {
        alert(e.message);
        return;
    }
    await loadThreads();
    await loadThreadMessages(currentThreadId);
}

// ------------------------------------------------------------------
// Bubbles
// ------------------------------------------------------------------

function appendUserBubbleUI(text) {
    const chat = document.getElementById("chatMessages");
    if (!chat) return;
    const msgDiv = document.createElement("div");
    msgDiv.className = "message user-message";
    msgDiv.innerHTML = `
        <div class="msg-avatar"><i data-lucide="user"></i></div>
        <div class="msg-bubble"><p>${escapeHtml(text)}</p></div>`;
    chat.appendChild(msgDiv);
    chat.scrollTop = chat.scrollHeight;
    if (window.lucide) lucide.createIcons();
}

/** Appends a Terra bubble; returns handles so streaming can update it in place. */
function appendTerraBubbleUI(data) {
    const chat = document.getElementById("chatMessages");
    if (!chat) return null;

    const msgDiv = document.createElement("div");
    msgDiv.className = "message terra-message";
    if (data.status === "error") msgDiv.classList.add("is-error");
    if (data.status === "refused" || data.refused) msgDiv.classList.add("is-refusal");
    if (data.status === "partial") msgDiv.classList.add("is-partial");

    const avatar = document.createElement("div");
    avatar.className = "msg-avatar";
    avatar.innerHTML = `<i data-lucide="sparkles"></i>`;

    const bubble = document.createElement("div");
    bubble.className = "msg-bubble";
    const p = document.createElement("p");
    p.textContent = data.message || "";
    bubble.appendChild(p);

    msgDiv.appendChild(avatar);
    msgDiv.appendChild(bubble);
    chat.appendChild(msgDiv);
    renderActions(bubble, data.suggested_actions);
    chat.scrollTop = chat.scrollHeight;
    if (window.lucide) lucide.createIcons();
    return { msgDiv, bubble, p };
}

function renderActions(bubble, actions) {
    if (!Array.isArray(actions) || !actions.length) return;
    const chipsDiv = document.createElement("div");
    chipsDiv.className = "suggestion-chips";
    actions.forEach(act => {
        const label = typeof act === "object" ? (act.label || act.action || "Action") : act;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "chip";
        btn.textContent = label;
        btn.addEventListener("click", () => usePrompt(label));
        chipsDiv.appendChild(btn);
    });
    bubble.appendChild(chipsDiv);
}

// ------------------------------------------------------------------
// Proposals
// ------------------------------------------------------------------

function renderProposals(data) {
    const container = document.getElementById("proposalContainer");
    const actions = document.getElementById("proposalActions");
    if (!container || !actions) return;

    container.replaceChildren();
    pendingTaskProposal = data.proposed_task || null;
    pendingSchedule = data.proposed_schedule || [];

    if (!pendingTaskProposal && !pendingSchedule.length) {
        const empty = document.createElement("div");
        empty.className = "empty-proposal-state";
        empty.textContent = "No active proposals.";
        container.appendChild(empty);
        actions.style.display = "none";
        return;
    }

    if (pendingTaskProposal) {
        const card = document.createElement("div");
        card.className = "proposal-item";
        const title = document.createElement("strong");
        title.textContent = pendingTaskProposal.title || "Untitled task";
        card.appendChild(title);
        const details = document.createElement("p");
        details.textContent =
            `Due ${pendingTaskProposal.due_date || "unscheduled"} · ` +
            `Priority ${pendingTaskProposal.priority ?? 2} · ` +
            `${pendingTaskProposal.estimated_minutes ?? 30} minutes`;
        card.appendChild(details);
        container.appendChild(card);
    }

    if (pendingSchedule.length) {
        const heading = document.createElement("h4");
        heading.textContent = `Proposed schedule (${pendingSchedule.length} block${pendingSchedule.length === 1 ? "" : "s"})`;
        container.appendChild(heading);
        pendingSchedule.forEach(block => {
            const item = document.createElement("p");
            item.textContent = `${block.title || "Study block"} — ${block.date} ${block.start_time}-${block.end_time}`;
            container.appendChild(item);
        });
    }
    actions.style.display = "block";
}

async function applyAllProposals() {
    if (!pendingTaskProposal && !pendingSchedule.length) return;
    const applyBtn = document.querySelector('[onclick="applyAllProposals()"]');
    if (applyBtn) applyBtn.disabled = true;

    const confirmations = [];
    try {
        if (pendingTaskProposal) {
            await postJson("/planner/accept-proposal", pendingTaskProposal);
            confirmations.push("the proposed task was added to Planner");
        }
        if (pendingSchedule.length) {
            const result = await postJson("/api/calendar/apply-schedule", { blocks: pendingSchedule });
            confirmations.push(result.message || `${pendingSchedule.length} schedule block(s) were added to Calendar`);
        }
        appendTerraBubbleUI({ message: `Done — ${confirmations.join(" and ")}. You can undo this from the History tab.`, suggested_actions: [] });
        renderProposals({});
        if (window.refreshRevisions) window.refreshRevisions();
    } catch (error) {
        appendTerraBubbleUI({ message: error.message, suggested_actions: [], status: "error" });
    } finally {
        if (applyBtn) applyBtn.disabled = false;
    }
}

// ------------------------------------------------------------------
// Streaming chat (SSE over fetch so CSRF headers can be sent)
// ------------------------------------------------------------------

function parseSseBlock(block) {
    let event = "message";
    const dataLines = [];
    block.split("\n").forEach(line => {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
    });
    if (!dataLines.length) return null;
    try {
        return { event, data: JSON.parse(dataLines.join("\n")) };
    } catch (e) {
        return null;
    }
}

async function streamChat(query) {
    const response = await fetch("/api/ai/chat/stream", {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "X-CSRF-Token": getCsrfToken(),
            "X-Requested-With": "XMLHttpRequest"
        },
        body: JSON.stringify({ query, thread_id: currentThreadId })
    });

    if (!response.ok || !response.body) {
        const data = await response.json().catch(() => ({}));
        const err = new Error(data.error || "Could not reach Terra.");
        err.code = data.code;
        throw err;
    }

    const handles = appendTerraBubbleUI({ message: "", suggested_actions: [] });
    handles.msgDiv.classList.add("is-streaming");
    let text = "";
    let refusal = "";
    let final = null;

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    const chat = document.getElementById("chatMessages");

    while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buffer.indexOf("\n\n")) >= 0) {
            const parsed = parseSseBlock(buffer.slice(0, idx));
            buffer = buffer.slice(idx + 2);
            if (!parsed) continue;
            const { event, data } = parsed;
            if (event === "meta" && data.thread_id && data.thread_id !== currentThreadId) {
                currentThreadId = data.thread_id;
            } else if (event === "delta" && data.text) {
                text += data.text;
                handles.p.textContent = text;
            } else if (event === "refusal" && data.text) {
                refusal += data.text;
                handles.msgDiv.classList.add("is-refusal");
                handles.p.textContent = refusal;
            } else if (event === "final") {
                final = data;
            } else if (event === "error") {
                handles.msgDiv.classList.add(data.partial_text ? "is-partial" : "is-error");
                handles.p.textContent = data.partial_text
                    ? `${data.partial_text}\n\n⚠️ ${data.error}`
                    : data.error;
                if (data.code === "AI_NOT_CONFIGURED") setAiConfigured(false);
            }
            if (chat) chat.scrollTop = chat.scrollHeight;
        }
    }

    handles.msgDiv.classList.remove("is-streaming");
    if (final) {
        handles.p.textContent = final.message || text;
        if (final.refused) handles.msgDiv.classList.add("is-refusal");
        renderActions(handles.bubble, final.suggested_actions);
        renderProposals(final);
    } else if (!text && !refusal && !handles.msgDiv.classList.contains("is-error")) {
        handles.msgDiv.classList.add("is-error");
        handles.p.textContent = "The connection to Terra closed unexpectedly. Please try again.";
    }
    if (window.lucide) lucide.createIcons();
}

async function handleChatSubmit(event) {
    if (event) event.preventDefault();
    const inputArea = document.getElementById("userInput");
    const sendBtn = document.getElementById("sendBtn");
    if (!inputArea) return;
    const query = inputArea.value.trim();
    if (!query) return;

    if (!aiConfigured) {
        appendTerraBubbleUI({
            message: "Terra AI isn't configured on this server yet, so I can't chat. You can still use Rebalance and History on the right.",
            suggested_actions: [], status: "error"
        });
        return;
    }

    appendUserBubbleUI(query);
    inputArea.value = "";
    inputArea.disabled = true;
    if (sendBtn) sendBtn.disabled = true;
    setStreaming(true);

    const hadThread = Boolean(currentThreadId);
    try {
        await streamChat(query);
    } catch (err) {
        console.error("Chat request failed:", err);
        if (err.code === "AI_NOT_CONFIGURED") setAiConfigured(false);
        appendTerraBubbleUI({
            message: err.message || "Could not connect to Terra AI. Please check your connection.",
            suggested_actions: [], status: "error"
        });
    } finally {
        setStreaming(false);
        inputArea.disabled = false;
        if (sendBtn) sendBtn.disabled = false;
        inputArea.focus();
        if (!hadThread && currentThreadId) loadThreads(currentThreadId);
    }
}

function usePrompt(promptText) {
    const inputArea = document.getElementById("userInput");
    if (inputArea) {
        inputArea.value = promptText;
        handleChatSubmit();
    }
}

function handleKeyDown(event) {
    if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        handleChatSubmit(event);
    }
}

document.addEventListener("DOMContentLoaded", async () => {
    setAiConfigured(aiConfigured);
    getJson("/api/ai/status").then(s => setAiConfigured(Boolean(s.configured))).catch(() => {});

    const select = document.getElementById("threadSelect");
    if (select) {
        select.addEventListener("change", () => {
            currentThreadId = select.value ? Number(select.value) : null;
            loadThreadMessages(currentThreadId);
        });
    }

    const imported = await importLegacyHistory();
    await loadThreads(imported);
    if (currentThreadId) await loadThreadMessages(currentThreadId);
});
