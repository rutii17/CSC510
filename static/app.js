const $ = (id) => document.getElementById(id);

let mode = "login";  // "login" (regular user) or "admin"
let unsaved = null;  // the recipe on screen that has not been saved yet: {source, text, json}

async function api(path, options = {}) {
  const method = options.method || (options.body ? "POST" : "GET");
  const response = await fetch(path, {
    method,
    headers: options.body ? { "Content-Type": "application/json" } : {},
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  let data = {};
  try { data = await response.json(); } catch (e) { /* no JSON body */ }
  if (!response.ok) {
    // FastAPI sends {detail: "message"}; validation errors send a list.
    const message = typeof data.detail === "string" ? data.detail : "Something went wrong. Check your input.";
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return data;
}

function showError(id, message) {
  $(id).textContent = message;
  $(id).hidden = false;
}

// ---------- Signed in / signed out ----------

function showSignedIn(user) {
  $("username").textContent = user.username; // textContent, never innerHTML: safe against injected markup
  $("admin-badge").hidden = !user.is_admin;
  $("admin-view").hidden = !user.is_admin;
  $("user-bar").hidden = false;
  $("auth-view").hidden = true;
  $("tool-view").hidden = false;
  loadSaved();
  if (user.is_admin) loadUsers();
}

function showSignedOut() {
  unsaved = null;
  for (const id of ["result", "admin-view", "user-bar", "tool-view"]) $(id).hidden = true;
  for (const id of ["saved-list", "user-rows"]) $(id).replaceChildren();
  for (const id of ["admin-ok", "admin-error", "extract-error"]) $(id).hidden = true;
  $("source").value = "";
  $("auth-view").hidden = false;
  setMode(mode);
}

function setMode(next) {
  mode = next;
  const admin = mode === "admin";
  $("tab-login").setAttribute("aria-selected", String(!admin));
  $("tab-admin").setAttribute("aria-selected", String(admin));
  $("user-note").hidden = admin;
  $("admin-note").hidden = !admin;
  $("auth-submit").textContent = admin ? "Sign in as administrator" : "Sign in";
  $("auth-error").hidden = true;
}

$("tab-login").addEventListener("click", () => setMode("login"));
$("tab-admin").addEventListener("click", () => setMode("admin"));

$("auth-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("auth-error").hidden = true;
  const username = $("auth-username").value.trim();
  const password = $("auth-password").value;
  if (!username || !password) return showError("auth-error", "Enter a username and password.");
  $("auth-submit").disabled = true;
  try {
    const user = await api("/api/login", { body: { username, password, role: mode === "admin" ? "admin" : "user" } });
    $("auth-form").reset();
    showSignedIn(user);
  } catch (error) {
    showError("auth-error", error.message);
  } finally {
    $("auth-submit").disabled = false;
  }
});

$("logout").addEventListener("click", async () => {
  try { await api("/api/logout", { body: {} }); } catch (e) { /* sign out locally anyway */ }
  showSignedOut();
});

// ---------- Administrator: create and delete regular accounts ----------

async function loadUsers() {
  try {
    const users = await api("/api/admin/users");
    const rows = $("user-rows");
    rows.replaceChildren();
    for (const user of users) {
      const tr = document.createElement("tr");
      for (const value of [user.username, user.is_admin ? "admin" : "regular", String(user.saved)]) {
        const td = document.createElement("td");
        td.textContent = value;
        tr.append(td);
      }
      const action = document.createElement("td");
      if (!user.is_admin) {  // the administrator account can't be deleted
        const del = document.createElement("button");
        del.type = "button";
        del.className = "link danger";
        del.textContent = "Delete";
        del.setAttribute("aria-label", `Delete account ${user.username}`);
        del.addEventListener("click", () => deleteUser(user));
        action.append(del);
      }
      tr.append(action);
      rows.append(tr);
    }
  } catch (error) {
    if (error.status === 401) showSignedOut();
  }
}

async function deleteUser(user) {
  if (!confirm(`Delete the account "${user.username}"? Their ${user.saved} saved recipe(s) will be deleted too.`)) return;
  $("admin-ok").hidden = true;
  $("admin-error").hidden = true;
  try {
    await api(`/api/admin/users/${encodeURIComponent(user.username)}`, { method: "DELETE" });
    $("admin-ok").textContent = `Deleted account "${user.username}".`;
    $("admin-ok").hidden = false;
  } catch (error) {
    if (error.status === 401) return showSignedOut();
    showError("admin-error", error.message);
  }
  loadUsers();
}

$("admin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("admin-ok").hidden = true;
  $("admin-error").hidden = true;
  const username = $("admin-username").value.trim();
  const password = $("admin-password").value;
  $("admin-submit").disabled = true;
  try {
    const user = await api("/api/admin/users", { body: { username, password } });
    $("admin-form").reset();
    $("admin-ok").textContent = `Created regular account "${user.username}".`;
    $("admin-ok").hidden = false;
    loadUsers();
  } catch (error) {
    if (error.status === 401) return showSignedOut();
    showError("admin-error", error.message);
  } finally {
    $("admin-submit").disabled = false;
  }
});

// ---------- Extract, save, and saved recipes ----------

function showResult(text, json, canSave) {
  $("recipe-text").textContent = text;
  $("recipe-json").textContent = JSON.stringify(json, null, 2);
  $("save").hidden = !canSave;
  $("save").disabled = false;
  $("save").textContent = "Save recipe";
  $("save-error").hidden = true;
  $("result").hidden = false;
}

$("extract-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("extract-error").hidden = true;
  const button = $("extract-submit");
  button.disabled = true;
  button.textContent = "Extracting… (the first run loads the model)";
  try {
    const source = $("source").value;
    const data = await api("/api/extract", { body: { text: source } });
    unsaved = { source, text: data.text, json: data.json };
    showResult(data.text, data.json, true);
  } catch (error) {
    if (error.status === 401) return showSignedOut();
    showError("extract-error", error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Extract recipe";
  }
});

$("save").addEventListener("click", async () => {
  if (!unsaved) return;
  $("save-error").hidden = true;
  $("save").disabled = true;
  try {
    await api("/api/results", { body: { source: unsaved.source, text: unsaved.text, data: unsaved.json } });
    unsaved = null;
    $("save").textContent = "Saved ✓";
    loadSaved();
  } catch (error) {
    if (error.status === 401) return showSignedOut();
    $("save").disabled = false;
    showError("save-error", error.message);
  }
});

async function loadSaved() {
  try {
    renderSaved(await api("/api/results"));
  } catch (error) {
    if (error.status === 401) showSignedOut();
  }
}

function renderSaved(items) {
  const list = $("saved-list");
  list.replaceChildren();
  $("saved-empty").hidden = items.length > 0;
  for (const item of items) {
    const li = document.createElement("li");

    const open = document.createElement("button");
    open.type = "button";
    open.className = "link";
    open.textContent = item.title;
    open.addEventListener("click", () => openSaved(item.id));

    const when = document.createElement("span");
    when.className = "muted";
    when.textContent = new Date(item.created * 1000).toLocaleString();

    const del = document.createElement("button");
    del.type = "button";
    del.className = "link danger";
    del.textContent = "Delete";
    del.addEventListener("click", () => deleteSaved(item));

    li.append(open, when, del);
    list.append(li);
  }
}

async function openSaved(id) {
  try {
    const data = await api(`/api/results/${id}`);
    unsaved = null;
    showResult(data.text, data.json, false);
    $("result").scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (error) {
    if (error.status === 401) showSignedOut();
    else loadSaved();
  }
}

async function deleteSaved(item) {
  if (!confirm(`Delete "${item.title}"?`)) return;
  try {
    await api(`/api/results/${item.id}`, { method: "DELETE" });
  } catch (error) {
    if (error.status === 401) return showSignedOut();
  }
  loadSaved();
}

$("copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("recipe-text").textContent);
    $("copy").textContent = "Copied";
  } catch (e) {
    $("copy").textContent = "Copy failed";
  }
  setTimeout(() => { $("copy").textContent = "Copy"; }, 1500);
});

// ---------- Page load ----------

api("/api/me").then(showSignedIn).catch(showSignedOut);
