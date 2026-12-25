// The Settings window's side menu: one section shows at a time.

import { $ } from "./dom.js";

const tabs = () => Array.from(document.querySelectorAll("#settings-nav [role=tab]"));

export function showSettingsSection(name, { focus = false } = {}) {
  for (const tab of tabs()) {
    const on = tab.dataset.section === name;
    tab.classList.toggle("active", on);
    tab.setAttribute("aria-selected", String(on));
    tab.tabIndex = on ? 0 : -1;
    $(`#set-${tab.dataset.section}`).hidden = !on;
    if (on && focus) tab.focus();
  }
  $(".settings-panes").scrollTop = 0;
}

export function initSettingsNav() {
  const all = tabs();
  all.forEach((tab, ix) => {
    tab.addEventListener("click", () => showSettingsSection(tab.dataset.section));
    tab.addEventListener("keydown", (e) => {
      const to = { ArrowDown: ix + 1, ArrowRight: ix + 1, ArrowUp: ix - 1, ArrowLeft: ix - 1,
        Home: 0, End: all.length - 1 }[e.key];
      if (to == null) return;
      e.preventDefault();
      showSettingsSection(all[(to + all.length) % all.length].dataset.section, { focus: true });
    });
  });
}
