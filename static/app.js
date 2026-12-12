// Progressive enhancement only: all playlist writes remain validated server-side.
let loadingStartedAt = 0;
let loadingTimer;
let previousFocus;
document.addEventListener("submit", (event) => {
  const form = event.target.closest("form[data-loading-message]");
  if (!form || event.defaultPrevented) return;
  const overlay = document.getElementById("page-loading");
  if (!overlay || !form.checkValidity()) return;
  if (document.body.hasAttribute("aria-busy")) {
    event.preventDefault();
    return;
  }
  document.getElementById("page-loading-message").textContent = form.dataset.loadingMessage;
  document.getElementById("page-loading-detail").textContent = form.dataset.loadingDetail || "Please keep this page open while OPS finishes the request.";
  previousFocus = document.activeElement;
  loadingStartedAt = Date.now();
  overlay.hidden = false;
  document.querySelector(".app-shell").inert = true;
  document.body.setAttribute("aria-busy", "true");
  overlay.focus();
  loadingTimer = window.setInterval(() => {
    const seconds = Math.floor((Date.now() - loadingStartedAt) / 1000);
    document.getElementById("page-loading-elapsed").textContent = `Elapsed: ${seconds} seconds${seconds >= 60 ? ". Still waiting; do not submit again." : ""}`;
  }, 1000);
});

// Restoring from browser history must never leave a submitted page locked.
window.addEventListener("pageshow", () => {
  const overlay = document.getElementById("page-loading");
  if (overlay) overlay.hidden = true;
  clearInterval(loadingTimer);
  document.body.removeAttribute("aria-busy");
  const shell = document.querySelector(".app-shell");
  if (shell) shell.inert = false;
  if (previousFocus?.isConnected) previousFocus.focus();
});

const localTimes = [];
document.querySelectorAll("time[data-local-time]").forEach((element) => {
  let iso = element.dateTime.replace(" ", "T");
  if (!/[zZ]|[+-]\d{2}:\d{2}$/.test(iso)) iso += "Z";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return;
  localTimes.push({element, date});
  element.title = `${date.toISOString()} UTC · displayed in your browser's local time`;
});
const updateLocalTimes = () => {
  const relativeFormat = new Intl.RelativeTimeFormat(undefined, {numeric: "auto"});
  const dateFormat = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "short"});
  localTimes.forEach(({element, date}) => {
    const seconds = (date.getTime() - Date.now()) / 1000;
    const absolute = Math.abs(seconds);
    const [divisor, unit] = absolute < 60 ? [1, "second"] : absolute < 3600 ? [60, "minute"] : absolute < 86400 ? [3600, "hour"] : [86400, "day"];
    element.textContent = `${relativeFormat.format(Math.round(seconds / divisor), unit)} · ${dateFormat.format(date)}`;
  });
};
updateLocalTimes();
window.setInterval(() => { if (!document.hidden) updateLocalTimes(); }, 60000);

document.querySelectorAll("[data-filter-input]").forEach((input) => {
  const target = document.getElementById(input.dataset.filterInput);
  if (!target) return;
  const result = document.getElementById(input.dataset.filterResult);
  input.addEventListener("input", () => {
    const query = input.value.toLocaleLowerCase().trim();
    let visible = 0;
    const rows = target.querySelectorAll("[data-filter-row]");
    rows.forEach((row) => {
      row.hidden = !row.textContent.toLocaleLowerCase().includes(query);
      if (!row.hidden) visible += 1;
    });
    if (result) result.textContent = `${visible} of ${rows.length} entries shown`;
  });
});

document.querySelectorAll("input[data-select-search]").forEach((input) => {
  const select = document.getElementById(input.dataset.selectSearch);
  if (!select) return;
  const groups = Array.from(select.children).map((node) => node.cloneNode(true));
  input.addEventListener("input", () => {
    const value = select.value;
    const query = input.value.toLocaleLowerCase().trim();
    select.replaceChildren();
    let count = 0;
    groups.forEach((original) => {
      const copy = original.cloneNode(true);
      const options = copy.tagName === "OPTION" ? [copy] : Array.from(copy.children);
      options.forEach((option) => {
        const keep = !option.value || option.value === value || option.value.startsWith("new:") || `${copy.label || ""} ${option.textContent}`.toLocaleLowerCase().includes(query);
        if (!keep) option.remove();
        else if (option.value && !option.value.startsWith("new:")) count += 1;
      });
      if (copy.tagName === "OPTION" ? copy.parentNode || !original.value || original.value === value : copy.children.length) select.append(copy);
    });
    select.value = value;
    select.dispatchEvent(new Event("change", {bubbles: true}));
    const result = document.querySelector(`[data-select-result="${select.id}"]`);
    if (result) result.textContent = `${count} playlists shown. Current selection is retained.`;
  });
});

document.querySelectorAll("[data-pair-form]").forEach((form) => {
  const mode = form.querySelector("[data-sync-mode]");
  const policy = form.querySelector("[data-initial-policy]");
  const sourceSelect = form.elements.source_selection;
  const targetSelect = form.elements.target_selection;
  const account = (value) => value.startsWith("new:") ? value.substring(4) : value.split("|")[0];
  const constrainDestination = () => {
    const sourceAccount = account(sourceSelect.value);
    Array.from(targetSelect.options).forEach((option) => {
      option.disabled = Boolean(option.value && sourceAccount && account(option.value) === sourceAccount);
    });
    if (targetSelect.selectedOptions[0]?.disabled) {
      targetSelect.value = "";
      const hint = form.querySelector('[data-select-result="target-selection"]');
      if (hint) hint.textContent = "Choose the following playlist on the other service.";
    }
  };
  sourceSelect.addEventListener("change", constrainDestination);
  targetSelect.addEventListener("change", constrainDestination);
  constrainDestination();
  const updateDirection = () => {
    const oneWay = mode.value === "source_to_target";
    form.querySelector('[data-direction-label="source"]').textContent = oneWay ? "Source playlist" : "First playlist";
    form.querySelector('[data-direction-label="target"]').textContent = oneWay ? "Following playlist" : "Second playlist";
    Array.from(policy.options).forEach((option) => { option.disabled = oneWay && option.value !== "source_authoritative"; });
    if (oneWay) policy.value = "source_authoritative";
  };
  mode.addEventListener("change", updateDirection);
  updateDirection();
  form.addEventListener("submit", (event) => {
    const source = form.elements.source_selection.value;
    const target = form.elements.target_selection.value;
    const message = source && target && account(source) === account(target) ? "Choose one Spotify playlist and one YouTube Music playlist." : source.startsWith("new:") && target.startsWith("new:") ? "Choose an existing playlist on one service, then create its counterpart." : "";
    const error = form.querySelector("[data-pair-error]");
    error.hidden = !message;
    error.textContent = message;
    if (message) { event.preventDefault(); error.tabIndex = -1; error.focus(); }
  });
});

document.querySelectorAll("[data-show-password]").forEach((button) => {
  button.addEventListener("click", () => {
    const input = document.getElementById(button.dataset.showPassword);
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    button.textContent = show ? "Hide password" : "Show password";
    button.setAttribute("aria-pressed", String(show));
  });
});

document.querySelectorAll("[data-copy-code]").forEach((button) => {
  button.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(document.getElementById(button.dataset.copyCode).textContent.trim()); button.textContent = "Code copied"; }
    catch { button.textContent = "Select and copy the code above"; }
  });
});

document.querySelectorAll("[data-check-after]").forEach((button) => {
  const update = () => {
    const wait = Math.max(0, Math.ceil(Number(button.dataset.checkAfter) - Date.now() / 1000));
    button.disabled = wait > 0;
    button.textContent = wait ? `Check again in ${wait} seconds` : "I completed authorization — check now";
  };
  update(); window.setInterval(update, 1000);
});

document.querySelectorAll("form[data-unsaved-warning]").forEach((form) => {
  let changed = false;
  let submitting = false;
  form.addEventListener("change", () => { changed = true; const message = form.querySelector('[data-save-state]'); if (message) message.textContent = "Unsaved changes"; });
  form.addEventListener("submit", () => { submitting = true; });
  window.addEventListener("beforeunload", (event) => { if (changed && !submitting) { event.preventDefault(); event.returnValue = ""; } });
});
