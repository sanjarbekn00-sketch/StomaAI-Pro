const q = new URLSearchParams(location.search);
const desc = q.get("desc");
if (desc) document.getElementById("detail").textContent = "Код ошибки: " + desc;
document.getElementById("retry").onclick = () => window.stoma.retry();
document.getElementById("settings").onclick = () => window.stoma.openSettings();
// Пробуем подключиться сами каждые 30 секунд.
setInterval(() => { if (navigator.onLine) window.stoma.retry(); }, 30000);
