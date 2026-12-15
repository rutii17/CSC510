const $ = (id) => document.getElementById(id);

let mode = "login"; // "login" or "signup"

async function api(path, options = {}) {
  const response = await fetch(path, {
    method: options.body ? "POST" : "GET",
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

function showSignedIn(username) {
  $("username").textContent = username; // textContent, never innerHTML: safe against injected markup
  $("user-bar").hidden = false;
  $("auth-view").hidden = true;
  $("tool-view").hidden = false;
}

function showSignedOut() {
  $("user-bar").hidden = true;
  $("tool-view").hidden = true;
  $("result").hidden = true;
  $("auth-view").hidden = false;
}

function setMode(next) {
  mode = next;
  const signup = mode === "signup";
  $("tab-login").setAttribute("aria-selected", String(!signup));
  $("tab-signup").setAttribute("aria-selected", String(signup));
  $("confirm-row").hidden = !signup;
  $("auth-hint").hidden = !signup;
  $("auth-submit").textContent = signup ? "Create account" : "Sign in";
  $("auth-password").autocomplete = signup ? "new-password" : "current-password";
  $("auth-error").hidden = true;
}

function showError(id, message) {
  $(id).textContent = message;
  $(id).hidden = false;
}

$("tab-login").addEventListener("click", () => setMode("login"));
$("tab-signup").addEventListener("click", () => setMode("signup"));

$("auth-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("auth-error").hidden = true;
  const username = $("auth-username").value.trim();
  const password = $("auth-password").value;
  if (!username || !password) return showError("auth-error", "Enter a username and password.");
  if (mode === "signup" && password !== $("auth-confirm").value) {
    return showError("auth-error", "The passwords don't match.");
  }
  $("auth-submit").disabled = true;
  try {
    const data = await api(mode === "signup" ? "/api/signup" : "/api/login", { body: { username, password } });
    $("auth-form").reset();
    showSignedIn(data.username);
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

$("extract-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("extract-error").hidden = true;
  const button = $("extract-submit");
  button.disabled = true;
  button.textContent = "Extracting… (the first run loads the model)";
  try {
    const data = await api("/api/extract", { body: { text: $("source").value } });
    $("recipe-text").textContent = data.text;
    $("recipe-json").textContent = JSON.stringify(data.json, null, 2);
    $("result").hidden = false;
  } catch (error) {
    if (error.status === 401) return showSignedOut();
    showError("extract-error", error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Extract recipe";
  }
});

$("copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("recipe-text").textContent);
    $("copy").textContent = "Copied";
  } catch (e) {
    $("copy").textContent = "Copy failed";
  }
  setTimeout(() => { $("copy").textContent = "Copy"; }, 1500);
});

// On page load: are we already signed in?
api("/api/me").then((data) => showSignedIn(data.username)).catch(showSignedOut);
