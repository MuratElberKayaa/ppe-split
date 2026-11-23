// FAZ 06-A kamera sağlığı ekranı — gerçek tarayıcı (Edge/Chromium headless, CDP; bağımlılık yok, Node 22).
// Önce izole fixture (tests/ui/serve_health_fixture.py); önerilen: python tools/reliability/isolated_dashboard_tests.py --ui-health
//   UI_PASSWORD=<fixture parolası> UI_BASE=http://127.0.0.1:18021 UI_CTRL=http://127.0.0.1:18022 \
//     node dashboard/tests/ui/ui_check_health.mjs <ekran-görüntüsü-klasörü> [tarayıcı-yolu]
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const OUT = process.argv[2] || "ui-shots-health";
const BROWSER = process.argv[3] || "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe";
const BASE = process.env.UI_BASE || "http://127.0.0.1:18021", CTRL = process.env.UI_CTRL || "http://127.0.0.1:18022";
const UI_PASS = process.env.UI_PASSWORD || "";
if (UI_PASS.length < 12) throw new Error("UI_PASSWORD gerekli (fixture ile aynı geçici parola)");
const PORT = 9334;
mkdirSync(OUT, { recursive: true });
const results = [];
const sleep = ms => new Promise(r => setTimeout(r, ms));

const browser = spawn(BROWSER, ["--headless=new", "--disable-gpu", `--remote-debugging-port=${PORT}`, "--no-first-run",
  "--no-default-browser-check", `--user-data-dir=${mkdtempSync(join(tmpdir(), "ppe-ui-h-"))}`, "about:blank"], { stdio: "ignore" });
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
  await waitFor(`document.readyState === "complete" && document.getElementById("view-health")`);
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
  await go(BASE + "/#health");
  await waitFor(`!document.getElementById("loginView").hidden`);
  await ev(`const f = document.getElementById("loginForm"); f.elements.username.value = ${JSON.stringify(user)};
    f.elements.password.value = ${JSON.stringify(UI_PASS)}; f.requestSubmit(); return true;`);
  await waitFor(`!document.getElementById("appTabs").hidden`);
}
async function logout() {
  await ev(`document.getElementById("logout").click(); return true;`);
  await waitFor(`!document.getElementById("loginView").hidden`);
}
async function openHealth() {
  await ev(`document.getElementById("tab-health").click(); return true;`);
  await waitFor(`document.querySelectorAll("#hlList .hl-card").length > 0 || document.querySelector("#hlList .empty")`);
}
// Kart özeti: kamera kimliği (alt satır veya ad), rozet metni ve sınıfı, açıklama
const cards = () => ev(`return [...document.querySelectorAll("#hlList .hl-card")].map(c => ({
  name: c.querySelector(".hl-name").textContent, id: c.dataset.camera,
  state: [...c.classList].find(x => x !== "hl-card"), badge: c.querySelector(".hs").textContent,
  icon: c.querySelector(".hs i")?.getAttribute("aria-hidden"), why: c.querySelector(".hl-why").textContent,
  tech: !!c.querySelector("details.hl-tech") }));`);
const byId = list => Object.fromEntries(list.map(c => [c.id, c]));
const ctrl = path => fetch(CTRL + path, { method: "POST" });

await cdp("Page.enable");
await cdp("Runtime.enable");
await viewport(1400, 1000);
await ctrl("/resume");

// ================================================================ admin
await login("ui_admin");
await check("Sekme: 'Kamera Sağlığı' her rolde görünür; admin varsayılan canlı ekrandan geçebilir", async () => {
  await openHealth();
  const s = await ev(`return { sel: document.getElementById("tab-health").getAttribute("aria-selected"),
    vis: !document.getElementById("view-health").hidden, live: document.getElementById("view-live").hidden,
    hash: location.hash };`);
  assert(s.sel === "true" && s.vis && s.live && s.hash === "#health", JSON.stringify(s));
});
await check("Admin: altı kamera, her durum ayrı rozetle ve önce sorunlular", async () => {
  await waitFor(`document.querySelectorAll("#hlList .hl-card").length === 6`);
  const list = await cards(), m = byId(list);
  const want = { cam_ok: ["HEALTHY", "Sağlıklı"], cam_disc: ["DISCONNECTED", "Bağlantı yok"],
    cam_deg: ["DEGRADED", "Analiz sorunlu"], cam_rst: ["RESTARTING", "Yeniden başlatılıyor"],
    cam_fatal: ["FATAL", "Denemeler tükendi"], cam_unk: ["UNKNOWN", "Bilgi alınamıyor"] };
  for (const [id, [st, label]] of Object.entries(want))
    assert(m[id] && m[id].state === st && m[id].badge.endsWith(label), `${id}: ${JSON.stringify(m[id])}`);
  assert(list[0].id === "cam_fatal" && list[list.length - 1].id === "cam_ok", list.map(c => c.id).join(","));
  assert(list.every(c => c.icon === "true" && c.badge.length > 2), "rozet metinsiz/simge erişilebilir değil");
  assert(m.cam_disc.why.includes("bağlanılamıyor") && m.cam_deg.why.includes("donmuş") &&
         m.cam_rst.why.includes("devre kesici") && m.cam_fatal.why.includes("tükendi"), JSON.stringify(m));
  await shot("01_admin_saglik");
});
await check("Ayırt edilebilirlik: bağlantı kopması ile görüntü işleme sorunu farklı metin ve renkte", async () => {
  const s = await ev(`const st = id => getComputedStyle(document.querySelector('#hlList .hl-card[data-camera="' + id + '"] .hs')).backgroundColor;
    return { disc: st("cam_disc"), deg: st("cam_deg"), ok: st("cam_ok") };`);
  assert(s.disc !== s.deg && s.disc !== s.ok && s.deg !== s.ok, JSON.stringify(s));
});
await check("Bilinmeyen durum yeşil/başarılı gösterilmiyor (şeffaf zemin, kesik kenarlık)", async () => {
  const s = await ev(`const c = [...document.querySelectorAll("#hlList .hl-card.UNKNOWN .hs")].map(b => {
      const cs = getComputedStyle(b); return { bg: cs.backgroundColor, border: cs.borderStyle }; });
    const ok = getComputedStyle(document.querySelector("#hlList .hl-card.HEALTHY .hs")).backgroundColor;
    return { c, ok };`);
  assert(s.c.length === 1 && s.c.every(x => x.bg === "rgba(0, 0, 0, 0)" && x.border === "dashed" && x.bg !== s.ok), JSON.stringify(s));
});
await check("Ayrıntılar: son sinyal, son işleme, yeniden başlatma, devre kesici ve veri güncelliği", async () => {
  const t = await ev(`const card = id => document.querySelector('#hlList .hl-card[data-camera="' + id + '"]');
    return { ok: card("cam_ok").querySelector("dl").textContent, rst: card("cam_rst").querySelector("dl").textContent,
             unk: card("cam_unk").querySelector("dl").textContent };`);
  assert(/Son sinyal\d+ sn önce/.test(t.ok) && /Son başarılı görüntü işleme\d+ sn önce/.test(t.ok) &&
         t.ok.includes("Veri güncelliğiGüncel"), t.ok);
  assert(t.rst.includes("3 kez") && t.rst.includes("Devre kesiciAçık") && /Sonraki deneme\d+ sn içinde/.test(t.rst), t.rst);
  assert(t.unk.includes("Veri yok") && t.unk.includes("Son kayıt"), t.unk);
});
await check("Analiz hızı (07-A): ölçüm niteliği, tahmini birikme, TEST VERİSİ etiketi; bağlantı yokken 'Ölçüm yok'", async () => {
  const t = await ev(`const card = id => document.querySelector('#hlList .hl-card[data-camera="' + id + '"]');
    return { ok: card("cam_ok").querySelector("dl").textContent, disc: card("cam_disc").querySelector("dl").textContent,
             unk: card("cam_unk").querySelector("dl").textContent };`);
  assert(/Analiz hızı12\.4 kare\/sn \(gereken 12\.5\) · birikme 0\.3 sn \(tahmini\) · Ölçüldü \(\d+ sn önce\) · TEST VERİSİ/.test(t.ok), t.ok);
  assert(t.disc.includes("Analiz hızıÖlçüm yok (görüntü işlenmiyor)"), t.disc);
  assert(t.unk.includes("Analiz hızıÖlçüm yok") && !/kare\/sn/.test(t.unk), t.unk);
});
await check("Kare tazeliği (07-A.1): ölçülen yaş + atlanan kare; sıralı kuyrukta 'Ölçülemiyor'; bağlantı yokken 'Ölçüm yok'", async () => {
  const t = await ev(`const card = id => document.querySelector('#hlList .hl-card[data-camera="' + id + '"]');
    return { ok: card("cam_ok").querySelector("dl").textContent, deg: card("cam_deg").querySelector("dl").textContent,
             disc: card("cam_disc").querySelector("dl").textContent };`);
  assert(/Kare tazeliğikare yaşı 0\.18 sn \(p95 0\.24\) · atlanan kare %34 \(son 10 sn\) · 2 eski kare atıldı · ağ\/kamera kaynaklı ek gecikme 0\.4 sn · Ölçüldü \(\d+ sn önce\)/.test(t.deg), t.deg);
  assert(t.ok.includes("Kare tazeliğiÖlçülemiyor (sıralı işleme kuyruğu; işlenen karenin yaşı bilinmiyor); kuyrukta en az 1.2 sn birikme") && !/kare yaşı/.test(t.ok), t.ok);
  assert(t.disc.includes("Kare tazeliğiÖlçüm yok"), t.disc);
  /* FAZ 07-A.2: bağlantı / analiz / tazelik / çekim gecikmesi ayrı; gecikme her zaman 'bilinmiyor' */
  assert(t.ok.includes("Ölçüm kapsamıBağlantı: var · Analiz: çalışıyor · Kare tazeliği: ölçülemiyor · Kameradan analize gecikme: bilinmiyor"), t.ok);
  assert(t.deg.includes("Ölçüm kapsamıBağlantı: var · Analiz: sorunlu · Kare tazeliği: bu bilgisayarda ölçüldü · Kameradan analize gecikme: bilinmiyor"), t.deg);
  assert(t.disc.includes("Ölçüm kapsamıBağlantı: yok · Analiz: çalışmıyor"), t.disc);
});
await check("Süreç gözetimi şeridi: güncel; admin teknik ayrıntıyı (oturum kimliği) görür", async () => {
  const s = await ev(`return { txt: document.getElementById("hlSup").textContent,
    tech: document.querySelectorAll("details.hl-tech").length };`);
  assert(s.txt.includes("Sağlıklı") && s.txt.includes("Veri: Güncel") && s.tech === 7, JSON.stringify(s));
  const sess = await ev(`const d = document.querySelector("#hlSup details.hl-tech"); d.open = true; return d.textContent;`);
  assert(sess.includes("5e555e555e555e55") && !sess.includes("rtsp") && !sess.includes("UiS3cret"), sess);
});
await check("XSS: kamera adındaki HTML metin olarak gösteriliyor", async () => {
  const s = await ev(`return { x: window.__xss === undefined, img: document.querySelectorAll("#hlList img").length,
    name: [...document.querySelectorAll("#hlList .hl-name")].some(n => n.textContent.includes("<img")) };`);
  assert(s.x && s.img === 0 && s.name, JSON.stringify(s));
});
await check("Gizli bilgi: sayfada kaynak adresi/parola yok", async () => {
  const html = await ev(`return document.getElementById("view-health").innerHTML;`);
  assert(!/rtsp|UiS3cret|10\.9\.9\.9/.test(html), "sızıntı");
});
// ---------------------------------------------------------------- FAZ 06-B uyarılar ve geçmiş
const alertItems = () => ev(`return [...document.querySelectorAll("#hlAlerts .al-item")].map(li => ({ id: li.dataset.alert,
  sev: li.querySelector(".sev").textContent, txt: li.querySelector(".al-txt").textContent, seen: li.classList.contains("seen") }));`);
await check("Uyarılar (06-B): 4 açık uyarı, kritik önce; kısa kesinti kuralları; kartta uyarı satırı", async () => {
  for (let i = 0; i < 8; i++) {                                   // bekleme süresi (6 sn) + yoklama
    await ev(`document.getElementById("hlRefresh").click(); return true;`);
    await sleep(1500);
    if ((await alertItems()).length === 4) break;
  }
  const items = await alertItems();
  assert(items.length === 4, JSON.stringify(items));
  assert(items[0].sev === "Kritik" && items[0].txt.startsWith("cam_fatal: Denemeler tükendi"), JSON.stringify(items[0]));
  const txt = items.map(i => i.txt).join(" | ");
  assert(txt.includes("Otopark girişi: Bağlantı yok") && txt.includes("Depo: Analiz sorunlu") &&
         txt.includes("cam_rst: Yeniden başlatılıyor") && !txt.includes("Giriş kapısı") && !txt.includes("cam_unk"), txt);
  const line = await ev(`return document.querySelector('#hlList .hl-card[data-camera="cam_fatal"] .hl-alert')?.textContent;`);
  assert(line && line.startsWith("Kritik uyarı açık: Denemeler tükendi"), line);
  await shot("08_uyarilar");
});
await check("Sekme rozeti + üst şerit başka ekranda; sağlık ekranında şerit yok", async () => {
  const onHealth = await ev(`return document.getElementById("alertBar").hidden;`);
  await ev(`document.getElementById("tab-history").click(); return true;`);
  await waitFor(`!document.getElementById("alertBar").hidden`);
  const s = await ev(`const b = document.getElementById("tabHealthBadge"), bar = document.getElementById("alertBar");
    return { badge: b.textContent, crit: b.classList.contains("crit"), hidden: b.hidden, bar: bar.textContent,
      barCrit: bar.classList.contains("crit"), aria: document.getElementById("tab-health").getAttribute("aria-label"),
      role: bar.getAttribute("role") };`);
  await shot("09_serit_gecmis_ekrani");
  assert(onHealth && s.badge === "4" && s.crit && !s.hidden && s.barCrit && s.role === "status" &&
         s.bar.includes("4 açık kamera uyarısı") && s.aria.includes("4 görülmemiş uyarı"), JSON.stringify(s));
});
await check("'Gördüm': şerit ve rozet susar, sayfa yenilense de kalıcı; uyarı listede 'Görüldü' olarak kalır", async () => {
  await ev(`[...document.querySelectorAll("#alertBar button")].find(b => b.textContent.startsWith("Gördüm")).click(); return true;`);
  await waitFor(`document.getElementById("alertBar").hidden && document.getElementById("tabHealthBadge").hidden`);
  await go(BASE + "/#history");
  await waitFor(`!document.getElementById("appTabs").hidden`);
  await sleep(1500);
  const s = await ev(`return { bar: document.getElementById("alertBar").hidden, badge: document.getElementById("tabHealthBadge").hidden };`);
  await openHealth();
  await waitFor(`document.querySelectorAll("#hlAlerts .al-item").length === 4`);
  const items = await alertItems();
  assert(s.bar && s.badge && items.every(i => i.seen), JSON.stringify({ s, items }));
});
await check("Durum geçmişi: kartta açılır, geçişleri gösterir, yenilemede açık kalır", async () => {
  await ev(`document.querySelector('#hlList .hl-card[data-camera="cam_disc"] details.hl-hist').open = true; return true;`);
  await waitFor(`document.querySelector('#hlList .hl-card[data-camera="cam_disc"] ol.hist li')`);
  const t1 = await ev(`return document.querySelector('#hlList .hl-card[data-camera="cam_disc"] details.hl-hist').textContent;`);
  await ev(`document.getElementById("hlRefresh").click(); return true;`);
  await sleep(1500);
  const s = await ev(`const d = document.querySelector('#hlList .hl-card[data-camera="cam_disc"] details.hl-hist');
    return { open: d.open, items: d.querySelectorAll("ol.hist li").length };`);
  await shot("10_durum_gecmisi");
  assert(t1.includes("Bağlantı yok") && t1.includes("tarihinden") && s.open && s.items >= 1, JSON.stringify({ t1, s }));
});
await check("Sınırlı yoklama: ekran açıkken ~10 sn'de bir; başka sekmede istek yok", async () => {
  await ev(`window.__hc = 0; const f = window.fetch; window.fetch = (u, o) => { if (String(u) === "/api/health/cameras") window.__hc++; return f(u, o); }; return true;`);
  await sleep(21000);
  const n1 = await ev(`return window.__hc;`);
  await ev(`document.getElementById("tab-history").click(); return true;`);
  await ev(`window.__hc = 0; return true;`);
  await sleep(12000);
  const n2 = await ev(`return window.__hc;`);
  assert(n1 >= 2 && n1 <= 3 && n2 === 0, JSON.stringify({ n1, n2 }));
  await openHealth();
});
await check("Supervisor durunca eski 'Sağlıklı'/'FATAL' kullanılmıyor; geri gelince yeniden güncel", async () => {
  await ctrl("/pause");
  await sleep(8000);                                     // sınır max(4, 5 x 1 sn) + yazım/yoklama payı
  await ev(`document.getElementById("hlRefresh").click(); return true;`);
  await waitFor(`document.getElementById("hlSup").textContent.includes("Bilgi alınamıyor")`, 8000);
  const m = byId(await cards());
  assert(m.cam_ok.state === "DEGRADED" && m.cam_ok.why.includes("süreç gözetimi"), JSON.stringify(m.cam_ok));
  assert(!Object.values(m).some(c => c.state === "HEALTHY" || c.state === "FATAL"), JSON.stringify(m));
  assert(m.cam_disc.state === "DISCONNECTED", "taze ingest bağlantı kaybını yine göstermeli");
  assert(m.cam_fatal.state === "UNKNOWN" && m.cam_fatal.why.includes("bir süredir veri alınmıyor"), JSON.stringify(m.cam_fatal));
  const rst = await ev(`return document.querySelector('#hlList .hl-card[data-camera="cam_rst"] dl').textContent;`);
  assert(rst.includes("Son yeniden başlatmaBilinmiyor") && rst.includes("Eski (güncellenmiyor)"), rst);
  const sup = await ev(`return document.getElementById("hlSup").textContent;`);
  assert(sup.includes("güncel bilgi alınamıyor") && sup.includes("Veri: Eski"), sup);
  // 06-B: tek süreç gözetimi uyarısı (kamera başına uyarı yağmuru yok); bilgi kaybı kritik uyarıyı kapatmaz
  for (let i = 0; i < 8 && !(await alertItems()).some(a => a.txt.startsWith("Dedektör süreç gözetimi")); i++) {
    await ev(`document.getElementById("hlRefresh").click(); return true;`);
    await sleep(1500);
  }
  const al = await alertItems();
  const badge = await ev(`return document.getElementById("tabHealthBadge").textContent;`);
  assert(al.length === 5 && al.filter(a => !a.seen).length === 1 && badge === "1" &&
         al.some(a => !a.seen && a.txt.startsWith("Dedektör süreç gözetimi: Bilgi alınamıyor")), JSON.stringify({ al, badge }));
  assert(al.some(a => a.txt.startsWith("cam_fatal: Denemeler tükendi") && a.txt.includes("Şu an: Bilgi alınamıyor")),
         JSON.stringify(al));
  await shot("11_supervisor_uyarisi");
  await shot("02_supervisor_durdu");
  await ctrl("/resume");
  await sleep(3000);
  await ev(`document.getElementById("hlRefresh").click(); return true;`);
  await waitFor(`[...document.querySelectorAll("#hlList .hl-card.HEALTHY")].length === 1`, 8000);
});
await check("Mobil 390 px: yatay taşma yok, kartlar tek sütun", async () => {
  await viewport(390, 860, true);
  await sleep(300);
  const s = await ev(`const l = [...document.querySelectorAll("#hlList .hl-card")].map(c => c.getBoundingClientRect());
    return { sw: document.documentElement.scrollWidth, cols: new Set(l.map(r => Math.round(r.x))).size };`);
  await shot("03_mobil_390");
  assert(s.sw <= 390 && s.cols === 1, JSON.stringify(s));
  await viewport(1400, 1000);
});
await check("Koyu tema: rozet metinleri görünür kalıyor (beyaz metin / gri bilinmeyen)", async () => {
  await cdp("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: "dark" }] });
  await sleep(300);
  await shot("04_koyu_tema");
  const s = await ev(`return [...document.querySelectorAll("#hlList .hl-top .hs")].map(b => getComputedStyle(b).color);`);
  await cdp("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: "light" }] });
  assert(s.length === 6 && s.filter(c => c === "rgb(255, 255, 255)").length === 5, JSON.stringify(s));
});
await check("Hata durumu: API'ye ulaşılamazsa hata satırı ve 25 sn sonra eski durum 'Bilgi alınamıyor'", async () => {
  await ev(`const f = window.fetch; window.fetch = (u, o) => String(u).startsWith("/api/health/")
    ? Promise.reject(new TypeError("Failed to fetch")) : f(u, o); return true;`);
  await ev(`document.getElementById("hlRefresh").click(); return true;`);
  await waitFor(`document.getElementById("hlStatus").classList.contains("err")`);
  const early = (await cards()).filter(c => c.state === "HEALTHY").length;
  await sleep(26000);
  await ev(`document.getElementById("hlRefresh").click(); return true;`);
  await waitFor(`document.querySelectorAll("#hlList .hl-card.UNKNOWN").length === 6`, 6000);
  await shot("05_api_hatasi");
  assert(early === 1, `ilk hata anında son bilinen korunmalı (${early})`);
  const t = await ev(`return document.getElementById("view-health").textContent;`);
  assert(!t.includes("Güncel ·") && !t.includes("Sonraki deneme") && t.includes("Eski (güncellenmiyor)"), "eski veri güncel gösterildi");
});
await logout();

// ================================================================ kapsamlı roller
await check("Kullanıcı (supervisor rolü): yalnız yetkili iki kamera, teknik ayrıntı yok", async () => {
  await login("ui_user");
  await openHealth();
  await waitFor(`document.querySelectorAll("#hlList .hl-card").length === 2`);
  const list = await cards();
  const ids = list.map(c => c.id).sort().join(",");
  const html = await ev(`return document.getElementById("view-health").innerHTML;`);
  assert(ids === "cam_disc,cam_ok" && list.every(c => !c.tech), ids);
  assert(!/cam_fatal|cam_rst|cam_deg|cam_unk|5e555e55|technical/.test(html), "kapsam dışı bilgi sızdı");
  await waitFor(`document.querySelectorAll("#hlAlerts .al-item").length === 1`);
  const al = await alertItems();
  const badge = await ev(`return document.getElementById("tabHealthBadge").textContent;`);
  assert(al[0].txt.startsWith("Otopark girişi: Bağlantı yok") && !al[0].seen && badge === "1",   // 'Gördüm' kullanıcıya özel
         JSON.stringify({ al, badge }));
  await shot("06_kullanici");
  await logout();
});
await check("İzleyici: yalnız tek kamera; canlı izleme sekmesi yok, sağlık sekmesi var", async () => {
  await login("ui_viewer");
  await openHealth();
  await waitFor(`document.querySelectorAll("#hlList .hl-card").length === 1`);
  const s = await ev(`return { live: document.getElementById("tab-live").hidden, health: document.getElementById("tab-health").hidden,
    ids: [...document.querySelectorAll("#hlList .hl-card")].map(x => x.dataset.camera) };`);
  const api = await ev(`return (await fetch("/api/health/cameras/cam_fatal")).status;`);
  const hist = await ev(`return (await fetch("/api/health/cameras/cam_fatal/history")).status;`);
  const al = await ev(`return (await (await fetch("/api/health/alerts")).json()).open.length;`);
  await waitFor(`document.querySelector("#hlAlerts")?.textContent.includes("Açık uyarı yok.")`);
  assert(s.live && !s.health && s.ids.join() === "cam_ok" && api === 404 && hist === 404 && al === 0,
         JSON.stringify({ ...s, api, hist, al }));
  await shot("07_izleyici");
  await logout();
});
await check("Çıkış: önceki kullanıcının sağlık verisi DOM'da kalmıyor, yoklama duruyor", async () => {
  const s = await ev(`return { cards: document.querySelectorAll("#hlList .hl-card").length, sup: document.getElementById("hlSup").textContent,
    bar: document.getElementById("alertBar").hidden, badge: document.getElementById("tabHealthBadge").hidden,
    alerts: document.getElementById("hlAlerts").childElementCount };`);
  assert(s.cards === 0 && s.sup === "" && s.bar && s.badge && s.alerts === 0, JSON.stringify(s));
});

ws.close();
browser.kill();
for (const [s, n, d] of results) console.log(`[${s}] ${n}${d ? " — " + d : ""}`);
const failed = results.filter(r => r[0] === "FAIL").length;
console.log(`SONUÇ: ${results.length - failed}/${results.length} PASS`);
process.exit(failed ? 1 : 0);
