let activeTab = "today";

const taskListEl = document.getElementById("task-list");
const nlForm = document.getElementById("nl-form");
const nlInput = document.getElementById("nl-input");
const nlFeedback = document.getElementById("nl-feedback");
const chatForm = document.getElementById("chat-form");
const chatInput = document.getElementById("chat-input");
const chatLog = document.getElementById("chat-log");
const reportTitle = document.getElementById("report-title");
const reportOutput = document.getElementById("report-output");
const modal = document.getElementById("task-modal");
const taskForm = document.getElementById("task-form");

function updateClock() {
  const now = new Date().toLocaleTimeString("en-IN", {
    timeZone: "Asia/Kolkata",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  document.getElementById("ist-clock").textContent = `IST ${now}`;
}
setInterval(updateClock, 1000);
updateClock();

function formatIst(iso) {
  if (!iso) return "No deadline";
  return new Date(iso).toLocaleString("en-IN", {
    timeZone: "Asia/Kolkata",
    dateStyle: "medium",
    timeStyle: "short",
  });
}

async function loadTasks() {
  const resp = await fetch(`/api/tasks?tab=${activeTab}`);
  const tasks = await resp.json();
  if (!tasks.length) {
    taskListEl.innerHTML = `<p class="empty">No tasks in "${activeTab}".</p>`;
    return;
  }

  taskListEl.innerHTML = tasks
    .map(
      (t) => `
      <div class="task-item">
        <div>
          <div class="task-title">${escapeHtml(t.title)} <span class="prio prio-${t.priority}">${t.priority}</span></div>
          ${t.description ? `<div class="task-meta">${escapeHtml(t.description)}</div>` : ""}
          <div class="task-meta">Due: ${formatIst(t.due_date)}</div>
        </div>
        <div class="task-actions">
          <select class="status-select" onchange="changeStatus(${t.id}, this.value)">
            <option value="pending" ${t.status === "pending" ? "selected" : ""}>Pending</option>
            <option value="in-progress" ${t.status === "in-progress" ? "selected" : ""}>In Progress</option>
            <option value="done" ${t.status === "done" ? "selected" : ""}>Done</option>
          </select>
          <button class="btn btn-outline btn-sm" onclick='openEditModal(${JSON.stringify(t)})'>Edit</button>
          <button class="btn btn-outline btn-sm" onclick="removeTask(${t.id})">Del</button>
        </div>
      </div>`
    )
    .join("");
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

async function changeStatus(id, status) {
  await fetch(`/api/tasks/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status }),
  });
  await loadTasks();
}

async function removeTask(id) {
  await fetch(`/api/tasks/${id}`, { method: "DELETE" });
  await loadTasks();
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", async () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    activeTab = btn.dataset.tab;
    await loadTasks();
  });
});

nlForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = nlInput.value.trim();
  if (!text) return;
  nlFeedback.textContent = "Parsing task...";
  const resp = await fetch("/api/tasks/natural", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
  const data = await resp.json();
  if (resp.ok) {
    nlFeedback.textContent = `Added "${data.task.title}" (${data.source})`;
    nlInput.value = "";
    await loadTasks();
  } else {
    nlFeedback.textContent = data.detail || "Failed to add task.";
  }
});

function appendChat(text, who) {
  const div = document.createElement("div");
  div.className = `msg ${who}`;
  div.textContent = text;
  chatLog.appendChild(div);
  chatLog.scrollTop = chatLog.scrollHeight;
}

chatForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const message = chatInput.value.trim();
  if (!message) return;
  appendChat(message, "user");
  chatInput.value = "";

  const resp = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message }),
  });
  const data = await resp.json();
  appendChat(data.reply || "Done.", "bot");
  await loadTasks();
});

document.getElementById("btn-daily").addEventListener("click", async () => {
  reportTitle.textContent = "8 AM Daily Summary";
  reportOutput.textContent = "Generating...";
  const data = await (await fetch("/api/reports/daily")).json();
  reportOutput.textContent = data.summary;
});

document.getElementById("btn-weekly").addEventListener("click", async () => {
  reportTitle.textContent = "Weekly Report";
  reportOutput.textContent = "Generating...";
  const data = await (await fetch("/api/reports/weekly")).json();
  reportOutput.textContent = data.report;
});

document.getElementById("btn-monitor").addEventListener("click", async () => {
  reportTitle.textContent = "Monitoring Check";
  const data = await (await fetch("/api/monitor/run", { method: "POST" })).json();
  reportOutput.textContent =
    `Due soon (24h): ${data.due_soon_count}\n` +
    `Overdue: ${data.overdue_count}\n` +
    `Stale (3+ days): ${data.stale_count}`;
});

document.getElementById("btn-open-modal").addEventListener("click", () => {
  document.getElementById("modal-title").textContent = "New Task";
  document.getElementById("task-id").value = "";
  taskForm.reset();
  modal.classList.remove("hidden");
});

document.getElementById("btn-close-modal").addEventListener("click", () => {
  modal.classList.add("hidden");
});

window.openEditModal = (task) => {
  document.getElementById("modal-title").textContent = "Edit Task";
  document.getElementById("task-id").value = task.id;
  document.getElementById("field-title").value = task.title;
  document.getElementById("field-desc").value = task.description || "";
  document.getElementById("field-priority").value = task.priority;
  document.getElementById("field-status").value = task.status;
  document.getElementById("field-due").value = task.due_date ? task.due_date.slice(0, 16) : "";
  modal.classList.remove("hidden");
};

taskForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("task-id").value;
  const dueVal = document.getElementById("field-due").value;
  const payload = {
    title: document.getElementById("field-title").value,
    description: document.getElementById("field-desc").value,
    priority: document.getElementById("field-priority").value,
    status: document.getElementById("field-status").value,
    due_date: dueVal ? `${dueVal}:00+05:30` : null,
  };
  await fetch(id ? `/api/tasks/${id}` : "/api/tasks", {
    method: id ? "PATCH" : "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  modal.classList.add("hidden");
  await loadTasks();
});

loadTasks();
