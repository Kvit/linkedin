// The channel buttons above a conversation: one channel shown at a time, or
// all of them. A day whose entries are all hidden is hidden too.
for (const group of document.querySelectorAll(".thread-filter")) {
  const buttons = [...group.querySelectorAll("[data-filter]")];
  const lists = group.parentElement.querySelectorAll(".messages");
  const show = (channel) => {
    for (const button of buttons) button.setAttribute("aria-pressed", button.dataset.filter === channel);
    for (const list of lists) {
      let day = null;
      for (const item of list.children) {
        if (item.classList.contains("day")) {
          day = item;
          day.hidden = true;
          continue;
        }
        item.hidden = channel !== "all" && item.dataset.channel !== channel;
        if (day && !item.hidden) day.hidden = false;
      }
    }
  };
  for (const button of buttons) button.addEventListener("click", () => show(button.dataset.filter));
}
