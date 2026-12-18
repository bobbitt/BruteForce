// Small conveniences; the app works without JavaScript.
document.addEventListener("focusin", function (event) {
  var el = event.target;
  if (el.matches && el.matches(".measure input")) { el.select(); }
});

document.addEventListener("submit", function (event) {
  var form = event.target;
  var message = form.getAttribute("data-confirm");
  if (message && !window.confirm(message)) { event.preventDefault(); return; }
  // Stop a double tap from saving twice.
  if (form.classList.contains("logform")) {
    window.setTimeout(function () {
      form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
    }, 0);
  }
});
