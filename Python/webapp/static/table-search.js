// A search box that filters a list as you type:
// <input type="search" data-search="a storage key"> and <table data-search-key="the same key">
// with rows <tr data-search-text="...">. A row shows when every word typed is in its text;
// case is ignored and _ - . count as spaces. The words stay for this browser tab.
(() => {
  const words = (text) => text.toLowerCase().replace(/[_.\-]+/g, " ").split(/\s+/).filter(Boolean);
  for (const box of document.querySelectorAll("input[data-search]")) {
    const key = box.dataset.search;
    const table = document.querySelector(`table[data-search-key="${key}"]`);
    const count = document.querySelector(`[data-search-count="${key}"]`);
    if (!table) continue;
    const rows = [...table.querySelectorAll("tr[data-search-text]")].map((row) => ({
      row, text: words(row.dataset.searchText).join(" "),
    }));
    const apply = () => {
      const wanted = words(box.value);
      let shown = 0;
      for (const { row, text } of rows) {
        const hit = wanted.every((word) => text.includes(word));
        row.hidden = !hit;
        if (hit) shown += 1;
      }
      if (count) count.textContent = wanted.length ? `${shown} of ${rows.length} shown` : "";
      try { sessionStorage.setItem(key, box.value); } catch {}
    };
    try { box.value = sessionStorage.getItem(key) || box.value; } catch {}
    box.addEventListener("input", apply);
    apply();
  }
})();
