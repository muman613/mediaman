// Keep in-progress searches and uploads intact when the library changes.
const library = document.querySelector("[data-revision]");
async function checkLibrary() {
  const revision = library.dataset.revision;
  const started = performance.now();
  try {
    const response = await fetch("/changes?since=" + encodeURIComponent(revision));
    if (response.status === 401) {
      location.reload();
      return;
    }
    if (response.ok && (await response.json()).revision !== revision) {
      const search = document.querySelector(".toolbar input[type=search]");
      if (document.querySelector("dialog[open]") || search.value !== search.defaultValue ||
          document.activeElement.closest(".toolbar")) {
        library.querySelector("[role=status]").hidden = false;
      } else {
        location.reload();
      }
      return;
    }
  } catch {
    // Retry after a temporary connection failure.
    setTimeout(checkLibrary, 1000);
    return;
  }
  setTimeout(checkLibrary, Math.max(0, 250 - (performance.now() - started)));
}
if (library) checkLibrary();

// Use the browser's time zone and the offset in effect when the file was modified.
const fileTimes = document.querySelectorAll(".card-foot time, .details time");
if (fileTimes.length) {
  const format = new Intl.DateTimeFormat(undefined, {
    year: "numeric", month: "short", day: "numeric",
    hour: "numeric", minute: "2-digit", second: "2-digit", timeZoneName: "short",
  });
  for (const time of fileTimes) {
    time.textContent = format.format(new Date(time.dateTime));
  }
}

// Keep dialog controls and view preferences local to the browser.
for (const button of document.querySelectorAll("[data-open]")) {
  button.addEventListener("click", () => document.getElementById(button.dataset.open).showModal());
}
for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => button.closest("dialog").close());
}
document.querySelector("dialog[data-start]")?.showModal();

for (const button of document.querySelectorAll("[data-confirm]")) {
  button.addEventListener("click", event => {
    if (!window.confirm(button.dataset.confirm)) event.preventDefault();
  });
}

const reveal = document.querySelector("[data-reveal]");
if (reveal) {
  reveal.addEventListener("click", () => {
    const field = document.getElementById("token");
    const show = field.type === "password";
    field.type = show ? "text" : "password";
    reveal.setAttribute("aria-label", show ? "Hide token" : "Show token");
    reveal.querySelector("use").setAttribute("href", "/static/icons.svg#" + (show ? "eye-off" : "eye"));
  });
}

const copy = document.querySelector("[data-copy]");
if (copy) {
  copy.addEventListener("click", async () => {
    const field = document.getElementById(copy.dataset.copy);
    field.select();
    try {
      await navigator.clipboard.writeText(field.value);
      copy.textContent = "Copied";
    } catch {
      copy.textContent = "Copy selection manually";
    }
  });
}

// Reveal the video icon if the poster could not be generated.
for (const poster of document.querySelectorAll(".thumb.video img")) {
  poster.addEventListener("error", () => {
    poster.hidden = true;
  });
  if (poster.complete && !poster.naturalWidth) poster.hidden = true;
}

const resources = document.querySelector(".resources");
const views = document.querySelectorAll("[data-view]");
function setView(view) {
  if (!resources) return;
  resources.classList.toggle("list", view === "list");
  resources.classList.toggle("grid", view !== "list");
  for (const button of views) {
    button.setAttribute("aria-pressed", String(button.dataset.view === view));
  }
}
let savedView = "grid";
try {
  savedView = sessionStorage.getItem("mediaman-view") || "grid";
} catch {
  // Private browsing may block local storage.
}
setView(savedView);
for (const button of views) {
  button.addEventListener("click", () => {
    setView(button.dataset.view);
    try {
      sessionStorage.setItem("mediaman-view", button.dataset.view);
    } catch {
      // The current page still works without saved preferences.
    }
  });
}
for (const select of document.querySelectorAll(".toolbar select")) {
  select.addEventListener("change", () => {
    if (select.name === "container") {
      select.form.elements.namedItem("folder")?.remove();
    }
    select.form.requestSubmit();
  });
}
