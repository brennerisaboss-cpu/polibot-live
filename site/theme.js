// Applies the saved theme before the first paint, to avoid a flash.
try {
  var saved = localStorage.getItem("polibot-theme");
  if (saved) document.documentElement.dataset.theme = saved;
} catch (e) { /* storage blocked: follow the system theme */ }
