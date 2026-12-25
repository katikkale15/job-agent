// Apply yourself: one click copies a value; the button says so for a moment.
document.addEventListener("click", async (event) => {
  const button = event.target.closest("button.copy");
  if (!button) return;
  event.preventDefault();
  const source = button.dataset.from ? document.getElementById(button.dataset.from) : null;
  const text = source ? (source.value ?? source.textContent) : button.dataset.v;
  try {
    await navigator.clipboard.writeText(text);
  } catch (_) {
    const area = Object.assign(document.createElement("textarea"), { value: text });
    document.body.append(area); area.select(); document.execCommand("copy"); area.remove();
  }
  const was = button.textContent;
  button.textContent = "Copied"; button.classList.add("done");
  setTimeout(() => { button.textContent = was; button.classList.remove("done"); }, 1200);
});
