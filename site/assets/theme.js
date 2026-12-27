// Apply a saved preference before the first paint. Storage may be disabled.
const root = document.documentElement;
const systemDark = matchMedia("(prefers-color-scheme: dark)");
let themeChoice;
try {
  themeChoice = localStorage.getItem("glm-guide-theme");
} catch {}
function applyTheme() {
  root.dataset.theme = themeChoice || (systemDark.matches ? "dark" : "light");
}
applyTheme();
root.classList.add("js");
