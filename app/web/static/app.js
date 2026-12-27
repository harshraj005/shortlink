document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy-url]");
  if (!button) {
    return;
  }
  const value = button.getAttribute("data-copy-url");
  if (!value) {
    return;
  }
  const originalLabel = button.getAttribute("data-original-label") || button.textContent.trim();
  button.setAttribute("data-original-label", originalLabel);

  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
    } else {
      const temp = document.createElement("textarea");
      temp.value = value;
      temp.setAttribute("readonly", "");
      temp.style.position = "absolute";
      temp.style.left = "-9999px";
      document.body.appendChild(temp);
      temp.select();
      document.execCommand("copy");
      document.body.removeChild(temp);
    }
    button.textContent = "Copied!";
    button.setAttribute("aria-label", `Copied ${value}`);
  } catch {
    button.textContent = "Failed";
  }

  window.setTimeout(() => {
    button.textContent = originalLabel;
    button.removeAttribute("aria-label");
  }, 1500);
});
