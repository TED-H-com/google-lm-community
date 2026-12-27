"use strict";

const $ = (selector, node = document) => node.querySelector(selector);
const all = (selector, node = document) =>
  Array.from(node.querySelectorAll(selector));
const zh = root.lang === "zh-Hant";

function paintTheme() {
  applyTheme();
  const dark = root.dataset.theme === "dark";
  $("#theme").setAttribute("aria-pressed", String(dark));
  $("#theme use").setAttribute("href", dark ? "#sun" : "#moon");
}
$("#theme").addEventListener("click", () => {
  themeChoice = root.dataset.theme === "dark" ? "light" : "dark";
  try {
    localStorage.setItem("glm-guide-theme", themeChoice);
  } catch {}
  paintTheme();
});
systemDark.addEventListener("change", paintTheme);
paintTheme();

const language = $(".language");
const counterpart = language.href;
function linkLanguages() {
  language.href = counterpart + location.hash;
}
linkLanguages();
window.addEventListener("hashchange", linkLanguages);

const toggle = $("#toggle");
function openMenu(open) {
  $("#nav").classList.toggle("open", open);
  toggle.setAttribute("aria-expanded", String(open));
  $("use", toggle).setAttribute("href", open ? "#close" : "#menu");
}
toggle.addEventListener("click", (event) => {
  const show = toggle.getAttribute("aria-expanded") === "false";
  openMenu(show);
  if (show && !event.detail) $("#nav a").focus();
});
document.addEventListener("click", (event) => {
  if (!toggle.contains(event.target)) openMenu(false);
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && $("#nav").classList.contains("open")) {
    openMenu(false);
    toggle.focus();
  }
});
$(".mast").addEventListener("focusout", (event) => {
  if (!$(".mast").contains(event.relatedTarget)) openMenu(false);
});
matchMedia("(min-width: 901px)").addEventListener("change", () =>
  openMenu(false),
);

const sections = all("#nav a").map((link) => [link, $(link.hash)]);
function markSection() {
  const reached =
    window.scrollY + window.innerHeight >=
    document.documentElement.scrollHeight - 2;
  const current = reached
    ? sections.at(-1)
    : sections.filter(([, el]) => el.getBoundingClientRect().top < 132).at(-1);
  for (const [link] of sections) {
    if (link === current?.[0]) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  }
}
markSection();
window.addEventListener("scroll", markSection, { passive: true });

function showSource(link, reveal) {
  const source = $(link.hash);
  for (const panel of all(".document")) panel.hidden = panel !== source;
  for (const chip of all(".answers a")) {
    if (chip === link) chip.setAttribute("aria-current", "true");
    else chip.removeAttribute("aria-current");
  }
  if (!reveal) return;
  // Keep keyboard focus on the citation, and scroll only if the passage is out of view.
  if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
    $("mark", source).animate([{ opacity: 0.3 }, { opacity: 1 }], {
      duration: 210,
    });
  }
  if ($("mark", source).getBoundingClientRect().bottom > innerHeight - 12) {
    source.scrollIntoView({ block: "nearest" });
  }
}

function group(selector, onChange) {
  const buttons = all(selector + " button");
  function select(active) {
    for (const button of buttons) {
      button.setAttribute("aria-pressed", String(active === button));
      document.getElementById(button.getAttribute("aria-controls")).hidden =
        active !== button;
    }
    if (onChange)
      onChange(document.getElementById(active.getAttribute("aria-controls")));
  }
  buttons.forEach((button) =>
    button.addEventListener("click", () => select(button)),
  );
  select(buttons[0]);
  return select;
}
const question = group(".choices", (article) =>
  showSource($("a", article), false),
);
$("[data-bird]").addEventListener("click", () =>
  question($(".choices button")),
);
for (const link of all(".answers a")) {
  link.addEventListener("click", (event) => {
    event.preventDefault();
    showSource(link, true);
  });
}
group(".steps", () => {
  $(".selection-info").textContent = $(
    '.steps [aria-pressed="true"] span:last-child',
  ).textContent;
});

const viewer = $("#viewer");
for (const link of all(".zoom")) {
  link.addEventListener("click", (event) => {
    if (!viewer.showModal || event.ctrlKey || event.metaKey || event.shiftKey)
      return;
    event.preventDefault();
    $("img", viewer).src = link.href;
    $("img", viewer).alt = $("img", link).alt;
    $("#view-title").textContent = $(
      "figcaption",
      link.parentElement,
    ).textContent;
    viewer.showModal();
    $(".image-scroll", viewer).scrollLeft = 0;
  });
}
viewer.addEventListener("click", (event) => {
  if (event.target === viewer) viewer.close();
});
const remote = $("#remote");
function updateLocation() {
  const location = remote.value;
  const local = !location.includes(":");
  $("[data-local]").hidden = !local;
  $("[data-remote]").hidden = local;
  $("#remote-name").textContent = location.split(":")[0];
  $("#preview").textContent =
    "./quickstart python tools/import_sources.py welcome " +
    location +
    " --provenance original";
}
remote.disabled = false;
remote.addEventListener("change", updateLocation);
updateLocation();

let feedback;
for (const copy of all(".copy")) {
  copy.addEventListener("click", async () => {
    const code = $("code", copy.closest(".command"));
    let text;
    try {
      await navigator.clipboard.writeText(code.textContent);
      text = zh ? "已複製指令" : "Command copied";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      text = zh ? "已選取指令，請手動複製" : "Text selected. Copy it manually.";
    }
    clearTimeout(feedback);
    $("#status").textContent = text;
    feedback = setTimeout(() => {
      $("#status").textContent = "";
    }, 2600);
  });
}
