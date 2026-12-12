const input = document.getElementById("url");
const err = document.getElementById("err");
window.stoma.getUrl().then((u) => { input.value = u || ""; input.select(); });
async function save() {
  err.textContent = "";
  const r = await window.stoma.saveUrl(input.value);
  if (!r.ok) err.textContent = r.error;
}
document.getElementById("save").onclick = save;
input.addEventListener("keydown", (e) => { if (e.key === "Enter") save(); });
document.getElementById("cancel").onclick = () => window.stoma.retry();
