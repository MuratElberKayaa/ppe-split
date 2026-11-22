// FAZ 06-C kamera yönetimi ekranı — gerçek tarayıcı (Edge/Chromium headless, CDP; bağımlılık yok, Node 22).
// Önerilen: python tools/reliability/isolated_dashboard_tests.py --ui-cams <ekran-görüntüsü-klasörü>
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const OUT = process.argv[2] || "ui-shots-cams";
const BROWSER = process.argv[3] || "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe";
const BASE = process.env.UI_BASE || "http://127.0.0.1:18031", CTRL = process.env.UI_CTRL || "http://127.0.0.1:18032";
const UI_PASS = process.env.UI_PASSWORD || "";
if (UI_PASS.length < 12) throw new Error("UI_PASSWORD gerekli (fixture ile aynı geçici parola)");
const PORT = 9335;
mkdirSync(OUT, { recursive: true });
const results = [];
const sleep = ms => new Promise(r => setTimeout(r, ms));

const browser = spawn(BROWSER, ["--headless=new", "--disable-gpu", `--remote-debugging-port=${PORT}`, "--no-first-run",
  "--no-default-browser-check", `--user-data-dir=${mkdtempSync(join(tmpdir(), "ppe-ui-c-"))}`, "about:blank"], { stdio: "ignore" });
let target;
for (let i = 0; i < 60 && !target; i++) {
  try { target = await (await fetch(`http://127.0.0.1:${PORT}/json/new?about:blank`, { method: "PUT" })).json(); }
  catch { await sleep(250); }
}
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise(r => ws.addEventListener("open", r, { once: true }));
let seq = 0;
const pending = new Map();
ws.addEventListener("message", e => {
  const m = JSON.parse(e.data);
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
});
const cdp = (method, params = {}) => new Promise((res, rej) => {
  const id = ++seq;
  pending.set(id, m => m.error ? rej(new Error(`${method}: ${m.error.message}`)) : res(m.result));
  ws.send(JSON.stringify({ id, method, params }));
});
async function ev(expr) {
  const r = await cdp("Runtime.evaluate", { expression: `(async () => { ${expr} })()`, awaitPromise: true, returnByValue: true });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
  return r.result.value;
}
async function waitFor(expr, timeout = 10000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) {
    try { if (await ev(`return !!(${expr});`)) return true; } catch { /* sayfa yükleniyor */ }
    await sleep(150);
  }
  throw new Error(`zaman aşımı: ${expr}`);
}
const viewport = (width, height, mobile = false) =>
  cdp("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile });
async function go(url) {
  await cdp("Page.navigate", { url: "about:blank" });
  await sleep(100);
  await cdp("Page.navigate", { url });
  await sleep(150);
  await waitFor(`document.readyState === "complete" && document.getElementById("view-cams")`);
}
async function shot(name) {
  const { data } = await cdp("Page.captureScreenshot", { format: "png", captureBeyondViewport: true });
  writeFileSync(join(OUT, `${name}.png`), Buffer.from(data, "base64"));
}
async function check(name, fn) {
  try { const d = await fn(); results.push(["PASS", name, d || ""]); }
  catch (e) { results.push(["FAIL", name, String(e.message || e).slice(0, 400)]); }
}
const assert = (c, msg) => { if (!c) throw new Error(msg); };
async function login(user) {
  await go(BASE + "/#cams");
  await waitFor(`!document.getElementById("loginView").hidden`);
  await ev(`const f = document.getElementById("loginForm"); f.elements.username.value = ${JSON.stringify(user)};
    f.elements.password.value = ${JSON.stringify(UI_PASS)}; f.requestSubmit(); return true;`);
  await waitFor(`!document.getElementById("appTabs").hidden`);
}
async function logout() {
  await ev(`document.getElementById("logout").click(); return true;`);
  await waitFor(`!document.getElementById("loginView").hidden`);
}
const row = id => `document.querySelector('#cmTable tr[data-camera="${id}"]')`;
const rowText = id => ev(`return ${row(id)}?.textContent ?? null;`);
async function reload() {
  await ev(`document.getElementById("cmReload").click(); return true;`);
  await sleep(700);
}
async function fill(values) {
  await ev(`const f = document.getElementById("cmForm");
    for (const [k, v] of Object.entries(${JSON.stringify(values)})) {
      const x = f.elements[k]; if (x.type === "checkbox") x.checked = v; else x.value = v;
      x.dispatchEvent(new Event("input", { bubbles: true })); x.dispatchEvent(new Event("change", { bubbles: true })); }
    return true;`);
}
const clickRowButton = (id, label) => ev(`[...${row(id)}.querySelectorAll("button")].find(b => b.textContent === ${JSON.stringify(label)}).click(); return true;`);
const confirmReply = v => ev(`window.__confirms = []; window.confirm = m => { window.__confirms.push(m); return ${v}; }; return true;`);

await cdp("Page.enable");
await cdp("Runtime.enable");
await viewport(1400, 1000);
const info = await (await fetch(CTRL + "/info")).json();

// ================================================================ admin
await login("ui_admin");
await check("Liste: yönetilen kamera 'Beklemede', .env kamerası 'Yönetilmiyor'; yapılandırma ve sağlık ayrı sütun", async () => {
  await waitFor(`${row("cam_a")} && ${row("legacy1")}`);
  const a = await rowText("cam_a"), l = await rowText("legacy1");
  const heads = await ev(`return [...document.querySelectorAll("#cmTable th")].map(t => t.textContent);`);
  assert(a.includes("Beklemede") && a.includes("A blok") && a.includes("10.20.0.11") && a.includes("camconfig.py sync"), a);
  assert(l.includes("Yönetilmiyor") && l.includes("Yönetime al"), l);
  assert(["Yapılandırma", "Gerçek sağlık", "Son bağlantı testi", "Son yapılandırma değişikliği"].every(h => heads.includes(h)), heads.join());
  await shot("01_liste");
});
await check("Ekle formu: parola alanı YOK, kimlik bilgisinin dedektörde nasıl tanımlanacağı yazıyor", async () => {
  await ev(`document.getElementById("cmAdd").click(); return true;`);
  await waitFor(`document.getElementById("cmDlg").open`);
  await fill({ camera_id: "cam_new" });
  const s = await ev(`return { pw: document.querySelectorAll("#cmForm input[type=password]").length,
    hint: document.getElementById("cmCredVar").textContent, focus: document.activeElement.name };`);
  assert(s.pw === 0 && s.hint === "python camconfig.py set-credential cam_new", JSON.stringify(s));
});
await check("Bağlantı testi (sahte RTSP, gerçek SSRF politikası): sunucu yanıt verdi, kimlik doğrulama istiyor", async () => {
  await fill({ name: "Yeni kamera", site: "B blok", host: info.rtsp_host, port: String(info.rtsp_port), path: "/s1" });
  await ev(`document.getElementById("cmTest").click(); return true;`);
  await waitFor(`document.getElementById("cmTestResult").textContent.includes("RTSP")`);
  const t = await ev(`return document.getElementById("cmTestResult").textContent;`);
  assert(t.includes("kimlik doğrulama istiyor") && t.includes("RTSP 401") && t.includes("panelin sunucusundan"), t);
  await shot("02_baglanti_testi");
});
await check("Bağlantı testi: yerel/iç hedef reddediliyor (127.0.0.1 ve metadata)", async () => {
  for (const host of ["127.0.0.1", "169.254.169.254"]) {
    await fill({ host, port: "554" });
    await ev(`document.getElementById("cmTest").click(); return true;`);
    await waitFor(`document.getElementById("cmTestResult").textContent.includes("yasaklı")`);
  }
});
await check("Doğrulama: adrese yazılan kullanıcı/parola reddediliyor, geri yazılmıyor, alan işaretleniyor", async () => {
  await fill({ host: "admin:GizliP4rola@10.20.0.30", port: String(info.rtsp_port) });
  await ev(`document.getElementById("cmSave").click(); return true;`);
  await waitFor(`document.getElementById("cmFormStatus").classList.contains("err")`);
  const s = await ev(`return { msg: document.getElementById("cmFormStatus").textContent,
    inv: document.getElementById("cmForm").elements.host.getAttribute("aria-invalid"),
    page: document.getElementById("cmDlg").innerText };`);
  assert(s.inv === "true" && s.msg.includes("kullanıcı adı/parola") && !s.msg.includes("GizliP4rola"), JSON.stringify(s));
});
await check("Kaydet: kamera eklendi, 'Beklemede' ve uygulama talimatı; pencere kapandı", async () => {
  await fill({ host: info.rtsp_host, port: String(info.rtsp_port), path: "/s1" });
  await ev(`document.getElementById("cmSave").click(); return true;`);
  await waitFor(`!document.getElementById("cmDlg").open && ${row("cam_new")}`);
  const t = await rowText("cam_new");
  assert(t.includes("Yeni kamera") && t.includes("Beklemede") && t.includes("B blok"), t);
  assert((await ev(`return document.getElementById("cmStatus").textContent;`)).includes("kaydedildi"), "durum satırı");
});
await check("Yinelenen kamera: aynı kaynak (normalize) başka kimlikle reddediliyor", async () => {
  await ev(`document.getElementById("cmAdd").click(); return true;`);
  await waitFor(`document.getElementById("cmDlg").open`);
  await fill({ camera_id: "cam_dup", name: "Kopya", host: info.rtsp_host, port: String(info.rtsp_port), path: "/s1/" });
  await ev(`document.getElementById("cmSave").click(); return true;`);
  await waitFor(`document.getElementById("cmFormStatus").textContent.includes("yinelenen")`);
  await confirmReply(true);
  await ev(`document.getElementById("cmDlgClose").click(); return true;`);
  await waitFor(`!document.getElementById("cmDlg").open`);
  assert(!(await ev(`return !!${row("cam_dup")};`)), "kopya kaydedilmiş");
});
await check("Kaydedilmemiş değişiklik: Escape onay soruyor; 'hayır' pencereyi açık tutuyor", async () => {
  await clickRowButton("cam_new", "Düzenle");
  await waitFor(`document.getElementById("cmDlg").open`);
  const ro = await ev(`return document.getElementById("cmForm").elements.camera_id.readOnly;`);
  await fill({ name: "Yeni kamera (değişti)" });
  await confirmReply(false);
  await cdp("Input.dispatchKeyEvent", { type: "keyDown", key: "Escape", code: "Escape", windowsVirtualKeyCode: 27 });
  await cdp("Input.dispatchKeyEvent", { type: "keyUp", key: "Escape", code: "Escape", windowsVirtualKeyCode: 27 });
  await sleep(300);
  const s = await ev(`return { open: document.getElementById("cmDlg").open, asked: window.__confirms.length };`);
  assert(ro && s.open && s.asked === 1, JSON.stringify({ ro, ...s }));
});
await check("Düzenle + kaydet: ad değişti, kimlik aynı, yeniden 'Beklemede'", async () => {
  await ev(`document.getElementById("cmSave").click(); return true;`);
  await waitFor(`!document.getElementById("cmDlg").open`);
  await waitFor(`${row("cam_new")}?.textContent.includes("Yeni kamera (değişti)")`);
  assert((await rowText("cam_new")).includes("cam_new"), "kimlik");
});
await check("Pasifleştir: onay metni geçmişin silinmediğini söylüyor; satır 'Pasif (istendi)'", async () => {
  await confirmReply(true);
  await clickRowButton("cam_new", "Pasifleştir");
  await waitFor(`${row("cam_new")}?.textContent.includes("Pasif (istendi)")`);
  const msg = await ev(`return window.__confirms[0];`);
  assert(msg.includes("SİLİNMEZ") && msg.includes("uyarısı üretmez"), msg);
  await shot("03_pasif");
});
await check("Yönetime al (.env kamerası): kimlik sabit, kaydedilince yönetilen olur", async () => {
  await clickRowButton("legacy1", "Yönetime al");
  await waitFor(`document.getElementById("cmDlg").open`);
  const s = await ev(`const f = document.getElementById("cmForm"); return { id: f.elements.camera_id.value,
    ro: f.elements.camera_id.readOnly, name: f.elements.name.value, msg: document.getElementById("cmFormStatus").textContent };`);
  assert(s.id === "legacy1" && s.ro && s.name === "Eski kapı" && s.msg.includes("korunur"), JSON.stringify(s));
  await fill({ host: "10.20.0.12", port: "554", path: "/live" });
  await ev(`document.getElementById("cmSave").click(); return true;`);
  await waitFor(`!document.getElementById("cmDlg").open && ${row("legacy1")}?.textContent.includes("Pasifleştir")`);
});
await check("Uygulama durumu: dedektör sync + yeniden başlatma (sahte) -> 'Uygulandı'; sağlık ayrı", async () => {
  await fetch(CTRL + "/apply?camera=cam_a", { method: "POST" });
  await sleep(800);
  await reload();
  await waitFor(`${row("cam_a")}?.textContent.includes("Uygulandı")`);
  const t = await rowText("cam_a");
  assert(t.includes("Sağlıklı"), t);
  await shot("04_uygulandi");
});
await check("Sağlık ekranına geçiş + pasif kamera 'Pasif' (bağlantı yok değil)", async () => {
  await fetch(CTRL + "/apply?camera=cam_new", { method: "POST" });
  await clickRowButton("cam_a", "Sağlık");
  await waitFor(`!document.getElementById("view-health").hidden && document.querySelector('#hlList .hl-card[data-camera="cam_new"]')`);
  const s = await ev(`const c = document.querySelector('#hlList .hl-card[data-camera="cam_new"]');
    return { badge: c.querySelector(".hs").textContent, why: c.querySelector(".hl-why").textContent };`);
  assert(s.badge.endsWith("Pasif") && s.why.includes("pasifleştirildi"), JSON.stringify(s));
});
await check("Gizli bilgi: sayfa/yanıtlarda parola veya kimlik bilgisi yok", async () => {
  const r = await ev(`return JSON.stringify(await (await fetch("/api/cameras")).json());`);
  const html = await ev(`return document.documentElement.innerHTML;`);
  assert(!/GizliP4rola|password|CAMERA_CRED_[a-z_]+=[^k]/.test(r) && !/GizliP4rola/.test(html), "sızıntı");
});
await check("Mobil 390 px: sayfa yatay taşmıyor (tablo kendi içinde kayar)", async () => {
  await ev(`document.getElementById("tab-cams").click(); return true;`);
  await viewport(390, 860, true);
  await sleep(500);
  const sw = await ev(`return document.documentElement.scrollWidth;`);
  await shot("05_mobil");
  await viewport(1400, 1000);
  assert(sw <= 390, String(sw));
});
await logout();

// ================================================================ kapsamlı roller (salt okunur)
for (const [user, label] of [["ui_user", "Kullanıcı (supervisor rolü)"], ["ui_viewer", "İzleyici"]]) {
  await check(`${label}: yalnız yetkili kamera, yönetim düğmeleri ve kaynak adresi yok`, async () => {
    await login(user);
    await waitFor(`${row("cam_a")}`);
    const s = await ev(`return { rows: document.querySelectorAll("#cmTable tbody tr").length, add: document.getElementById("cmAdd").hidden,
      btns: [...document.querySelectorAll("#cmTable td.ops button")].map(b => b.textContent),
      html: document.getElementById("view-cams").innerHTML };`);
    const api = await ev(`return (await fetch("/api/cameras", { method: "POST", headers: { "Content-Type": "application/json" },
      body: "{}" })).status;`);
    assert(s.rows === 1 && s.add && s.btns.join() === "Sağlık" && !/10\.20\.0|cam_new|legacy1/.test(s.html) && api === 403,
           JSON.stringify({ ...s, html: undefined, api }));
    await shot(`06_${user}`);
    await logout();
  });
}

ws.close();
browser.kill();
for (const [s, n, d] of results) console.log(`[${s}] ${n}${d ? " — " + d : ""}`);
const failed = results.filter(r => r[0] === "FAIL").length;
console.log(`SONUÇ: ${results.length - failed}/${results.length} PASS`);
process.exit(failed ? 1 : 0);
