// Gerçek tarayıcı (Microsoft Edge / Chromium, headless) ile dashboard UI testi. Bağımlılık yok: Node 22 yerleşik
// WebSocket + fetch ile Chrome DevTools Protocol. Önce izole fixture'ı başlatın (tests/ui/serve_fixture.py).
//   UI_PASSWORD=<fixture'daki parola> node dashboard/tests/ui/ui_check.mjs <ekran-görüntüsü-klasörü> [tarayıcı-yolu]
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const OUT = process.argv[2] || "ui-shots";
const BROWSER = process.argv[3] || "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe";
const FULL = "http://127.0.0.1:8001", BAD = "http://127.0.0.1:8002", EMPTY = "http://127.0.0.1:8003";
const PORT = 9333;
mkdirSync(OUT, { recursive: true });
const results = [];
const sleep = ms => new Promise(r => setTimeout(r, ms));

// ---------------------------------------------------------------- CDP
const browser = spawn(BROWSER, ["--headless=new", "--disable-gpu", `--remote-debugging-port=${PORT}`, "--no-first-run",
  "--no-default-browser-check", `--user-data-dir=${mkdtempSync(join(tmpdir(), "ppe-ui-"))}`, "about:blank"], { stdio: "ignore" });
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
async function waitFor(expr, timeout = 8000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) {
    try { if (await ev(`return !!(${expr});`)) return true; } catch { /* sayfa yükleniyor */ }
    await sleep(100);
  }
  throw new Error(`zaman aşımı: ${expr}`);
}
async function viewport(width, height, mobile = false) {
  await cdp("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile });
}
async function go(url) {                     // her zaman tam sayfa yüklemesi (aynı sayfada yalnızca hash değişmesin)
  await cdp("Page.navigate", { url: "about:blank" });
  await sleep(100);
  await cdp("Page.navigate", { url });
  await sleep(150);
  await waitFor(`document.readyState === "complete" && document.getElementById("view-live")`);
}
async function shot(name) {
  const { data } = await cdp("Page.captureScreenshot", { format: "png", captureBeyondViewport: true });
  writeFileSync(join(OUT, `${name}.png`), Buffer.from(data, "base64"));
}
async function check(name, fn) {
  try { const detail = await fn(); results.push(["PASS", name, detail || ""]); }
  catch (e) { results.push(["FAIL", name, String(e.message || e).slice(0, 300)]); }
}
const assert = (c, msg) => { if (!c) throw new Error(msg); };
const rows = id => ev(`return document.querySelectorAll("#${id} tbody tr").length;`);
const text = sel => ev(`return document.querySelector(${JSON.stringify(sel)})?.textContent ?? null;`);
async function submit(formId, values) {
  await ev(`const f = document.getElementById("${formId}");
    for (const [k, v] of Object.entries(${JSON.stringify(values)})) f.elements[k].value = v;
    f.requestSubmit(); return true;`);
  await sleep(150);
}
async function idle(statusId) {             // yükleme başlamış VE bitmiş olmalı (boş durum satırı = henüz başlamadı)
  await waitFor(`(t => t && !t.startsWith("Yükleniyor"))(document.getElementById("${statusId}").textContent)`);
}
async function clickAt(selector) {
  const box = await ev(`const el = document.querySelector(${JSON.stringify(selector)});
    el.scrollIntoView({ block: "center" }); const r = el.getBoundingClientRect();
    return { x: r.x + r.width / 2, y: r.y + r.height / 2 };`);
  for (const type of ["mouseMoved", "mousePressed", "mouseReleased"])
    await cdp("Input.dispatchMouseEvent", { type, x: box.x, y: box.y, button: "left", clickCount: 1 });
}

await cdp("Page.enable");
await cdp("Runtime.enable");
// FAZ 6: Node tarafı doğrudan API çağrıları için ayrı oturum (tarayıcı oturumundan bağımsız)
const UI_PASS = process.env.UI_PASSWORD || "";   // fixture ile AYNI geçici parola (kaynak kodda sabit parola yok)
if (UI_PASS.length < 12) throw new Error("UI_PASSWORD ortam değişkeni gerekli (fixture'ı başlatırken kullanılan parola)");
async function nodeLogin(base, user) {
  const r = await fetch(base + "/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json",
    Origin: base }, body: JSON.stringify({ username: user, password: UI_PASS }) });
  if (!r.ok) throw new Error(`node giriş ${r.status}`);
  return r.headers.get("set-cookie").split(";")[0];
}
async function nodeSession(base, user) {     // FAZ 02-C: yazma uçları için çerez + CSRF (başka bir inceleyici gibi)
  const r = await fetch(base + "/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json",
    Origin: base }, body: JSON.stringify({ username: user, password: UI_PASS }) });
  if (!r.ok) throw new Error(`node giriş ${r.status}`);
  return { cookie: r.headers.get("set-cookie").split(";")[0], csrf: (await r.json()).csrf_token };
}
const ADMIN_COOKIE = await nodeLogin(FULL, "ui_admin");
const api = async (base, path) => (await fetch(base + path, { headers: { cookie: ADMIN_COOKIE } })).json();
const summary = await api(FULL, "/api/history/summary");
async function uiLogin(user, pass = UI_PASS) {
  await waitFor(`!document.getElementById("loginView").hidden`);
  await ev(`const f = document.getElementById("loginForm"); f.elements.username.value = ${JSON.stringify(user)};
    f.elements.password.value = ${JSON.stringify(pass)}; f.requestSubmit(); return true;`);
}
async function uiLogout() {
  await ev(`document.getElementById("logout").click(); return true;`);
  await waitFor(`!document.getElementById("loginView").hidden`);
}

// ================================================================ masaüstü
await viewport(1400, 1000);
await go(FULL + "/");
await check("Oturumsuz: yalnız giriş ekranı, sekmeler ve veriler gizli", async () => {
  await waitFor(`!document.getElementById("loginView").hidden`);
  const s = await ev(`return { tabs: document.getElementById("appTabs").hidden, live: document.getElementById("view-live").hidden,
    h: document.getElementById("view-history").hidden, imgs: document.querySelectorAll("#grid img").length };`);
  assert(s.tabs && s.live && s.h && s.imgs === 0, JSON.stringify(s));
  await shot("00_giris");
});
await check("Giriş: yanlış parola genel hata mesajı, parola alanı temizlenir", async () => {
  await uiLogin("ui_admin", "yanlis-parola-xyz");
  await waitFor(`document.getElementById("loginStatus").classList.contains("err")`);
  const r = await ev(`return { msg: document.getElementById("loginStatus").textContent,
    pw: document.getElementById("loginForm").elements.password.value };`);
  assert(r.msg.includes("hatalı") && r.pw === "", JSON.stringify(r));
});
await uiLogin("ui_admin");
await waitFor(`!document.getElementById("appTabs").hidden`);
await check("Canlı İzleme: varsayılan sekme, diğer ekranlar gizli", async () => {
  const s = await ev(`return { sel: document.getElementById("tab-live").getAttribute("aria-selected"),
    live: !document.getElementById("view-live").hidden, h: document.getElementById("view-history").hidden,
    st: document.getElementById("view-stats").hidden, r: document.getElementById("view-runs").hidden };`);
  assert(s.sel === "true" && s.live && s.h && s.st && s.r, JSON.stringify(s));
});
await check("Canlı İzleme: WebSocket ile gelen kare tarayıcıda görüntüleniyor (binary protokol)", async () => {
  const inc = (await api(FULL, "/api/history/incidents?status=closed&limit=200")).items.find(i => i.snapshot);
  const jpg = new Uint8Array(await (await fetch(FULL + inc.snapshot, { headers: { cookie: ADMIN_COOKIE } })).arrayBuffer());
  // gerçek dedektör gibi akış: karo /api/state ile oluşana kadar gelen kareler atlanır, sonrakiler çizilir
  let shown = false;
  for (let i = 0; i < 15 && !shown; i++) {
    const fd = new FormData();
    fd.append("frame", new Blob([jpg], { type: "image/jpeg" }), "f.jpg");
    fd.append("payload", JSON.stringify({ cam: "cam9", name: "Canlı test", meta: { status: "running", width: 8, height: 8,
      proc_fps: 1, source: "videos/x.mp4" }, summary: { t: i, people: 0, ok: 0, viol: 0, analyzing: 0 }, people: [] }));
    assert((await fetch(FULL + "/ingest/frame", { method: "POST", body: fd })).ok, "kare gönderilemedi");
    await sleep(300);
    shown = await ev(`return [...document.querySelectorAll("#grid .stage img")].some(i => i.src.startsWith("blob:") && i.naturalWidth > 0);`);
  }
  assert(shown, "kare tarayıcıda çizilmedi");
  await shot("01_canli_masaustu");
  return "blob JPEG çizildi";
});
await check("Canlı İzleme (FAZ 9): izlenemeyen kamera ve değerlendirilemeyen kişiler açıkça yazılıyor", async () => {
  const post = async meta => {
    const fd = new FormData();
    fd.append("frame", new Blob([new Uint8Array([255, 216, 255, 217])], { type: "image/jpeg" }), "f.jpg");
    fd.append("payload", JSON.stringify({ cam: "cam9", name: "Canlı test", meta: { status: "running", width: 8, height: 8,
      proc_fps: 1, source: "videos/x.mp4", ...meta }, summary: { t: 1, people: 2, ok: 0, viol: 0, analyzing: 2 }, people: [] }));
    assert((await fetch(FULL + "/ingest/frame", { method: "POST", body: fd })).ok, "kare gönderilemedi");
  };
  const tile = `[...document.querySelectorAll("#grid .stage")].find(t => t.querySelector(".cam-name").textContent.startsWith("Canlı test"))`;
  await post({ health: { state: "connected", flags: ["no_signal"], coverage: { visible: 0, analyzing: 0 } } });
  await waitFor(`(${tile})?.querySelector(".health").textContent.includes("izlenemiyor")`);
  const down = await ev(`const t = ${tile}; return { h: t.querySelector(".health").textContent, cls: t.querySelector(".health").className,
    off: t.classList.contains("off"), conn: document.getElementById("connText").textContent };`);
  assert(down.cls.includes("down") && down.off && down.conn.includes("İZLENEMİYOR"), JSON.stringify(down));
  await post({ health: { state: "connected", flags: ["unevaluated_persons", "unevaluated_long"], coverage: { visible: 2,
    decided: 0, analyzing: 2, analyzing_by_reason: { too_small: 1, edge: 1 }, track_frames: 200, track_frames_unevaluated: 182,
    unevaluated_by_reason: { edge: 180, low_conf: 2 }, open_unevaluated_long: 1, open_unevaluated_max_sec: 14.5,
    tracks_closed_never_evaluated: 3, tracks_seen: 7, never_evaluated_max_sec: 23.9 } } });
  await waitFor(`(${tile})?.querySelector(".health").textContent.includes("değerlendirilemiyor")`);
  const cov = await ev(`const t = ${tile}; return { h: t.querySelector(".health").textContent, off: t.classList.contains("off") };`);
  assert(cov.h.includes("2 kişi değerlendirilemiyor") && cov.h.includes("uzak/küçük 1") && cov.h.includes("kadraj kenarı 1")
    && !cov.off, JSON.stringify(cov));
  await waitFor(`[...document.querySelectorAll("#covWrap tbody tr")].some(r => r.textContent.includes("Canlı test"))`);
  const panel = await ev(`return [...document.querySelectorAll("#covWrap tbody tr")].find(r => r.textContent.includes("Canlı test")).textContent;`);
  assert(panel.includes("%9.0") && panel.includes("%91.0") && panel.includes("kadraj kenarı %90.0")
    && panel.includes("1 kişi (en uzun 14.5 sn)") && panel.includes("3 / 7"), panel);
  assert((await text(".cov-note")).includes("Uygun\" sayılmaz") || (await text(".cov-note")).includes("sayılmaz"), "not yok");
  return `${down.h} | ${cov.h} | kapsam: ${panel}`;
});

await ev(`document.getElementById("tab-history").click(); return true;`);
await idle("hStatus");
await check("İhlal Geçmişi: ilk sayfa 50 satır + toplam", async () => {
  const n = await rows("hTable"), s = await text("#hStatus");
  assert(n === 50 && s.includes(`${summary.incidents.incidents} ihlal`), `${n} satır, '${s}'`);
  return s;
});
await check("İhlal Geçmişi: 'Daha fazla yükle' kalan satırları getiriyor", async () => {
  await ev(`document.querySelector("#hMore button").click(); return true;`);
  await waitFor(`document.querySelectorAll("#hTable tbody tr").length === ${summary.incidents.incidents}`);
  assert(await ev(`return document.getElementById("hMore").hidden;`), "düğme gizlenmedi");
  return `${summary.incidents.incidents} satır`;
});
await check("İhlal Geçmişi: 6 durumun hepsi etiketli pill olarak görünüyor", async () => {
  const pills = await ev(`return [...new Set([...document.querySelectorAll("#hTable .pill")].map(p => p.className.split(" ")[1]))].sort();`);
  assert(JSON.stringify(pills) === JSON.stringify(["active", "closed", "orphan", "run_end", "stale", "unknown"]), pills);
});
await check("Kamera adı: eski kayıt doğrulanamadı olarak, güncel ad geçmişe yazılmadan", async () => {
  const t = await ev(`return [...document.querySelectorAll("#hTable tbody tr td:nth-child(2)")].map(td => td.textContent);`);
  assert(t.some(x => x.startsWith("Eski kayıt: kaynak doğrulanamadı") && x.includes("cam3")), "eski kayıt etiketi yok");
  assert(!t.some(x => x.includes("Bugün başka video")), "güncel ad geçmiş kayıtta gösterildi");
  assert(t.some(x => x.startsWith("Giriş kapısı")), "run etiketi yok");
});
await check("XSS: kamera adındaki HTML metin olarak gösteriliyor, çalışmıyor", async () => {
  const r = await ev(`return { flag: window.__xss === 1, img: [...document.images].some(i => i.getAttribute("src") === "x"),
    shown: [...document.querySelectorAll("#hTable td")].some(td => td.textContent.includes('<img src=x onerror=')) };`);
  assert(!r.flag && !r.img && r.shown, JSON.stringify(r));
});
await shot("02_gecmis_masaustu");
await check("Filtre: durum = Sürüyor", async () => {
  await submit("hForm", { status: "active" }); await idle("hStatus");
  const p = await ev(`return [...document.querySelectorAll("#hTable .pill")].map(p => p.textContent);`);
  assert(p.length === summary.by_status.active && p.every(x => x === "Sürüyor"), p);
});
await check("Filtre: ekipman = ikisi birden", async () => {
  await submit("hForm", { status: "", equipment: "both" }); await idle("hStatus");
  const s = await text("#hStatus");
  assert(s.startsWith(`${summary.incidents.both} ihlal`), s);
});
await check("Filtre: kamera seçenekleri DB'den, kamera filtresi", async () => {
  const opts = await ev(`return [...document.querySelector("#hForm select[name=camera_id]").options].map(o => o.value);`);
  assert(["", "cam1", "cam2", "cam3"].every(v => opts.includes(v)), opts);
  await submit("hForm", { equipment: "", camera_id: "cam2" }); await idle("hStatus");
  const c = await ev(`return [...document.querySelectorAll("#hTable tbody tr .why")].filter(x => /^cam/.test(x.textContent)).map(x => x.textContent.split(" ")[0]);`);
  assert(c.length > 0 && c.every(x => x === "cam2"), c);
});
await check("Filtre: veri olmayan tarih aralığı -> boş durum mesajı", async () => {
  await submit("hForm", { camera_id: "", from: "2020-01-01", to: "2020-01-02" }); await idle("hStatus");
  assert((await text("#hStatus")) === "Bu filtrelere uyan ihlal kaydı yok." && (await rows("hTable")) === 0, await text("#hStatus"));
});
await ev(`document.getElementById("hReset").click(); return true;`);
await idle("hStatus");
await check("Detay penceresi: snapshot, kamera, durum ve sıralı zaman çizelgesi", async () => {
  await ev(`const tr = [...document.querySelectorAll("#hTable tbody tr")].find(r => r.querySelector("img.thumb"));
    tr.querySelector("button").click(); return true;`);
  await waitFor(`document.getElementById("detail").open && document.querySelector("#detailBody .detail-top img")`);
  await waitFor(`document.querySelector("#detailBody .detail-top img").naturalWidth > 0`);
  const d = await ev(`const tl = [...document.querySelectorAll("#detailBody tbody tr")].map(r => [...r.cells].map(c => c.textContent));
    return { types: tl.map(r => r[1]), times: tl.map(r => r[0]), body: document.getElementById("detailBody").textContent };`);
  assert(JSON.stringify(d.types) === JSON.stringify(["Başladı", "Sürüyor", "Bitti"]), d.types);
  const ts = d.times.map(t => { const [dd, mm, yy, h, mi, s] = t.match(/\d+/g).map(Number); return Date.UTC(yy, mm - 1, dd, h, mi, s); });
  assert(ts.every((t, i) => i === 0 || t >= ts[i - 1]), d.times);
  assert(d.body.includes("Giriş kapısı") && d.body.includes("Kapandı") && d.body.includes("cam1"), "detay alanları eksik");
  assert(!/null|undefined/.test(d.body), "detayda 'null'/'undefined' metni var");
  await shot("03_detay_masaustu");
  await ev(`document.getElementById("detailClose").click(); return true;`);
  assert(!(await ev(`return document.getElementById("detail").open;`)), "pencere kapanmadı");
});

await ev(`document.getElementById("tab-stats").click(); return true;`);
await idle("sStatus");
await check("İstatistikler: kutucuklar API özetiyle aynı", async () => {
  const s = await api(FULL, `/api/history/summary?${new URLSearchParams(await ev(`
    const f = document.getElementById("sForm"); return { from: dayStartISO(f.elements.from.value), to: dayStartISO(f.elements.to.value, 1), tz: TZ };`))}`);
  const tiles = await ev(`return Object.fromEntries([...document.querySelectorAll("#sTiles div")].map(d => [d.querySelector("span").textContent, d.querySelector("b").textContent]));`);
  const want = { "Kayıtlı ihlal": s.incidents.verified, "Baret eksik": s.incidents.helmet, "Yelek eksik": s.incidents.vest,
    "İkisi birden": s.incidents.both, "Şu an süren": s.by_status.active, "Belirsiz / başlangıçsız": s.by_status.unknown + s.by_status.orphan,
    "Kapanan": s.by_status.closed, "Ham olay kaydı": s.events.total };
  for (const [k, v] of Object.entries(want)) assert(tiles[k] === v.toLocaleString("tr-TR"), `${k}: ${tiles[k]} != ${v}`);
  return JSON.stringify(tiles);
});
await check("İstatistikler: günlük grafik çubukları ve hover ipucu", async () => {
  const n = await ev(`return document.querySelectorAll("#sChart path.bar[d^=M]").length;`);
  assert(n >= 1, "çubuk yok");
  const sel = `#sChart rect.hit:nth-of-type(${await ev(`return document.querySelectorAll("#sChart rect.hit").length;`)})`;
  await clickAt(sel);
  try { await waitFor(`!document.querySelector("#sChart .tip").hidden`, 3000); }
  catch (e) {
    throw new Error("ipucu açılmadı; tıklanan nokta: " + await ev(`const el = document.querySelector(${JSON.stringify(sel)});
      const r = el.getBoundingClientRect(); const at = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
      return (at ? at.tagName + "." + at.getAttribute("class") : "yok") + " @" + Math.round(r.x) + "," + Math.round(r.y) + " " + Math.round(r.width) + "x" + Math.round(r.height);`));
  }
  const tip = await text("#sChart .tip");
  const inside = await ev(`const c = document.getElementById("sChart").getBoundingClientRect(),
    t = document.querySelector("#sChart .tip").getBoundingClientRect(); return t.left >= c.left && t.right <= c.right;`);
  assert(inside, "ipucu grafik kutusundan taşıyor");
  assert(/ihlal \(baret \d+, yelek \d+\)/.test(tip), tip);
  await shot("04_istatistik_masaustu");
  return tip;
});

await ev(`document.getElementById("tab-runs").click(); return true;`);
await idle("rStatus");
await check("Kamera / Run Raporları: kamera ve run tabloları", async () => {
  const c = await rows("rCams"), r = await rows("rTable");
  assert(c === 4 && r === 4, `${c} kamera, ${r} run`);  // cam9: run kimliksiz canlı test karesi (run oluşturmaz)
});
await check("Run filtresi (FAZ 10-A): 'Bağlantı koptu' normal bitişten ayrı, nedeniyle gösteriliyor", async () => {
  await ev(`const f = document.getElementById("rForm"); f.elements.status.value = "disconnected";
    f.requestSubmit(); return true;`);
  await waitFor(`document.querySelectorAll("#rTable tbody tr").length === 1`);
  const t = await ev(`return document.querySelector("#rTable tbody tr").textContent;`);
  assert(t.includes("Bağlantı koptu") && t.includes("kaynak bağlantısı koptu") && !t.includes("Bitti"), t);
  await ev(`const f = document.getElementById("rForm"); f.elements.status.value = ""; f.requestSubmit(); return true;`);
  await waitFor(`document.querySelectorAll("#rTable tbody tr").length === 4`);
  return t.slice(0, 120);
});
await check("Run detayı -> 'Bu run'ın ihlallerini listele' geçmişi run'a göre filtreliyor", async () => {
  await ev(`const tr = [...document.querySelectorAll("#rTable tbody tr")].find(r => r.textContent.includes("Bitti"));
    tr.querySelector("button").click(); return true;`);
  await waitFor(`document.getElementById("detail").open && document.querySelector("#detailBody table")`);
  const body = await text("#detailBody");
  assert(body.includes("Kişi (iz) raporu") && body.includes("Kişi bir süre görülmedi"), "run detayı eksik");
  await shot("05_run_detay_masaustu");
  await ev(`[...document.querySelectorAll("#detailBody button")].find(b => b.textContent.includes("ihlallerini")).click(); return true;`);
  await waitFor(`!document.getElementById("view-history").hidden && !document.getElementById("hRunChip").hidden`);
  await idle("hStatus");
  // fixture: bu run'da 1 + 1 (stale) + 1 (run_end) + 60 kapalı = 63 ihlal; tüm run'larda toplam 66 (filtresiz)
  await waitFor(`document.getElementById("hStatus").textContent.startsWith("63 ihlal")`).catch(() => {});
  const s = await text("#hStatus");
  assert(s.startsWith("63 ihlal"), s);
  return s;
});

// ================================================================ insan incelemesi (FAZ 02-C)
// Bu bölüm veri değiştirir (karar yazar); sayım kontrolleri yukarıda bitti. Hedef: cam1'deki snapshot'lı kapalı ihlal.
const RV = "#detailBody .review";
const REV_INC = (await api(FULL, "/api/history/incidents?status=closed&camera_id=cam1&limit=200")).items.find(i => i.snapshot);
const revHistory = async () => (await api(FULL, `/api/history/incidents/${REV_INC.incident_id}/reviews`)).history;
async function wrapReviewFetch() {           // sayfadaki karar POST'larının request_id'leri; istenirse yanıt "kaybolur"
  await ev(`if (!window.__rvWrapped) { const F = window.fetch; window.__rvPosts = []; window.__rvDropNext = false;
      window.fetch = function (u, o) {
        if (o && o.method === "POST" && String(u).endsWith("/review")) {
          window.__rvPosts.push(JSON.parse(o.body).request_id);
          if (window.__rvDropNext) { window.__rvDropNext = false;      // sunucu işler, yanıt istemciye ulaşmaz
            return F.call(this, u, o).then(() => { throw new TypeError("simüle ağ kopması"); }); }
        }
        return F.call(this, u, o); };
      window.__rvWrapped = true; }
    window.__rvPosts.length = 0; return true;`);
}
async function openReview(id) {
  await ev(`const tr = document.querySelector('#hTable tr[data-incident="${id}"]');
    if (tr) tr.querySelector("button").click(); else showIncident(${JSON.stringify(id)}); return true;`);
  await waitFor(`document.getElementById("detail").open && document.querySelector("${RV} .rv-now .rv")`);
  await waitFor(`!document.querySelector("${RV}").textContent.includes("yükleniyor")`);
}
const rvState = () => ev(`const r = document.querySelector("${RV}"), m = r.querySelector(".msg");
  return { badge: r.querySelector(".rv-now .rv")?.textContent, now: r.querySelector(".rv-now").textContent,
    nul: /null|undefined/.test(r.textContent),
    reason: r.querySelector(".rv-reason")?.textContent || "", msg: m ? m.textContent : "", ok: m ? m.classList.contains("ok") : false,
    conflict: r.querySelector(".conflict:not([hidden])")?.textContent || "", form: !!r.querySelector("form"),
    hist: [...r.querySelectorAll("ol.rv-hist li")].map(li => li.textContent), posts: window.__rvPosts ? [...window.__rvPosts] : [] };`);
async function decide(status, note, clicks = 1) {
  await ev(`const f = document.querySelector("${RV} form");
    f.querySelectorAll("input[name=decision]").forEach(x => { x.checked = x.value === ${JSON.stringify(status)}; });
    f.elements.note.value = ${JSON.stringify(note)}; f.elements.note.dispatchEvent(new Event("input"));
    const b = f.querySelector("button[type=submit]"); for (let i = 0; i < ${clicks}; i++) b.click(); return true;`);
}
const settled = () => waitFor(`(m => m && m.textContent && m.textContent !== "Kaydediliyor…")(document.querySelector("${RV} .msg"))
  || document.querySelector("${RV} .conflict:not([hidden])")`);

await viewport(1400, 1000);
await go(`${FULL}/#history`);
await idle("hStatus");
await check("İnceleme (FAZ 02-C): her satırda ayrı inceleme rozeti, başlangıçta 'İncelenmedi', otomatik durumdan ayrı", async () => {
  const r = await ev(`const rv = [...document.querySelectorAll("#hTable tbody td.rv-cell .rv")];
    return { n: rv.length, rows: document.querySelectorAll("#hTable tbody tr").length, txt: [...new Set(rv.map(x => x.textContent))],
      pillMix: rv.some(x => x.classList.contains("pill")), head: [...document.querySelectorAll("#hTable th")].map(x => x.textContent) };`);
  assert(r.n === r.rows && r.n > 0 && JSON.stringify(r.txt) === '["İncelenmedi"]' && !r.pillMix && r.head.includes("İnceleme"),
    JSON.stringify(r));
  return `${r.n} satır`;
});
await check("İnceleme: 'İnceleme bekleyenler' kuyruğu UNREVIEWED filtresiyle API sayısını veriyor", async () => {
  const want = (await api(FULL, "/api/history/summary")).by_review_status.UNREVIEWED;
  await ev(`document.getElementById("hQueue").click(); return true;`); await idle("hStatus");
  const s = await text("#hStatus"), v = await ev(`return document.querySelector("#hForm select[name=review_status]").value;`);
  assert(v === "UNREVIEWED" && s.startsWith(`${want} ihlal`), `${v} '${s}' (beklenen ${want})`);
  await ev(`document.getElementById("hReset").click(); return true;`); await idle("hStatus");
  return s;
});
await check("Karar paneli: 3 karar + açıklama, 500 karakter sayacı, kişisel veri uyarısı, adaylık açıklaması", async () => {
  await wrapReviewFetch();
  await openReview(REV_INC.incident_id);
  const p = await ev(`const r = document.querySelector("${RV}"), t = r.querySelector("textarea");
    return { opts: [...r.querySelectorAll("input[name=decision]")].map(x => x.value), checked: !!r.querySelector("input[name=decision]:checked"),
      max: t.getAttribute("maxlength"), count: r.querySelector(".count").textContent, pii: r.querySelector(".pii").textContent,
      cand: r.querySelector(".cand").textContent, label: r.querySelector(".field").textContent, hist: r.textContent.includes("Henüz karar verilmedi") };`);
  assert(JSON.stringify(p.opts) === '["CONFIRMED_VIOLATION","FALSE_ALARM","INCONCLUSIVE"]' && !p.checked && p.max === "500"
    && p.count === "0 / 500" && p.pii.includes("kişisel veri") && p.cand.includes("eğitim verisi olmaz")
    && p.label.includes("isteğe bağlı") && p.hist, JSON.stringify(p));
  await ev(`const t = document.querySelector("${RV} textarea"); t.value = "abc"; t.dispatchEvent(new Event("input")); return true;`);
  assert((await text(`${RV} .count`)) === "3 / 500", "sayaç güncellenmedi");
  await shot("14_inceleme_panel");
});
await check("Karar: seçim yapılmadan gönderilmiyor (istek yok)", async () => {
  await ev(`const f = document.querySelector("${RV} form"); f.querySelector("button[type=submit]").click(); return true;`);
  const s = await rvState();
  assert(s.msg === "Bir karar seçin." && s.posts.length === 0, JSON.stringify(s));
});
await check("Karar: 'Yanlış alarm' + gerekçe kaydedildi; çift tıklama tek karar; panel, liste ve geçmiş güncellendi; HTML metin", async () => {
  await decide("FALSE_ALARM", "Gölge algılandı <b>kalın değil</b>", 2);
  await settled();
  const s = await rvState(), h = await revHistory();
  const row = await ev(`return document.querySelector('#hTable tr[data-incident="${REV_INC.incident_id}"] td.rv-cell .rv')?.textContent;`);
  const bold = await ev(`return !!document.querySelector("${RV} b");`);
  assert(s.ok && s.msg === "Karar kaydedildi." && s.badge === "Yanlış alarm" && s.now.includes("ui_admin") && !s.nul,
    JSON.stringify(s));
  assert(h.length === 1 && h[0].status === "FALSE_ALARM" && h[0].note === "Gölge algılandı <b>kalın değil</b>", JSON.stringify(h));
  assert(new Set(s.posts).size === 1 && row === "Yanlış alarm" && !bold && s.hist.length === 1
    && s.reason.includes("<b>kalın değil</b>"), JSON.stringify({ posts: s.posts, row, bold, hist: s.hist }));
  await shot("15_inceleme_kaydedildi");
  return `POST ${s.posts.length}, kimlik ${new Set(s.posts).size}`;
});
await check("Karar değiştirme: gerekçesiz istemcide durur; gerekçeyle v2, önceki karar geçmişte", async () => {
  await wrapReviewFetch();
  const lbl = await ev(`return document.querySelector("${RV} .field").textContent;`);
  await decide("CONFIRMED_VIOLATION", "   ");
  const s1 = await rvState();
  assert(lbl.includes("zorunlu") && s1.msg.includes("gerekçe") && s1.posts.length === 0, JSON.stringify({ lbl, s1 }));
  await decide("FALSE_ALARM", "aynı karar");
  const s2 = await rvState();
  assert(s2.msg.includes("zaten bu durumda") && s2.posts.length === 0, JSON.stringify(s2));
  await decide("CONFIRMED_VIOLATION", "Yeniden bakıldı: baret yok");
  await settled();
  const s3 = await rvState(), h = await revHistory();
  assert(s3.ok && s3.badge === "İhlal doğrulandı" && h.length === 2 && h[1].previous_status === "FALSE_ALARM"
    && s3.hist.length === 2 && s3.hist[0].includes("önceki: Yanlış alarm"), JSON.stringify({ s3, h }));
});
await check("Çakışma (409): başka inceleyicinin kararı gösteriliyor; kullanıcı gözden geçirip yeniden kaydedebiliyor", async () => {
  const other = await nodeSession(FULL, "ui_cam1");                 // kapsamı cam1 olan ikinci inceleyici
  const cur = (await revHistory()).at(-1).version;
  const w = await fetch(FULL + `/api/history/incidents/${REV_INC.incident_id}/review`, { method: "POST",
    headers: { cookie: other.cookie, "X-CSRF-Token": other.csrf, "Content-Type": "application/json", Origin: FULL },
    body: JSON.stringify({ status: "INCONCLUSIVE", expected_version: cur, request_id: crypto.randomUUID(),
                           note: "Diğer inceleyici: görüntü bulanık" }) });
  assert(w.status === 200, `ikinci inceleyici yazamadı: ${w.status}`);
  await wrapReviewFetch();
  await decide("FALSE_ALARM", "Benim kararım: yelek var");          // panel hâlâ eski sürümü biliyor
  await settled();
  const s = await rvState();
  assert(s.conflict.includes("ui_cam1") && s.conflict.includes("Karar verilemedi") && s.badge === "Karar verilemedi" && !s.nul
    && s.hist.length === 3 && (await revHistory()).length === 3, JSON.stringify(s));
  const kept = await ev(`const f = document.querySelector("${RV} form");
    return [f.querySelector("input[name=decision]:checked")?.value, f.elements.note.value];`);
  assert(kept[0] === "FALSE_ALARM" && kept[1] === "Benim kararım: yelek var", JSON.stringify(kept));
  await shot("16_inceleme_cakisma");
  await ev(`document.querySelector("${RV} form button[type=submit]").click(); return true;`);
  await waitFor(`document.querySelector("${RV} .msg").textContent === "Karar kaydedildi."`);
  const h = await revHistory(), s2 = await rvState();
  assert(h.length === 4 && h[3].status === "FALSE_ALARM" && h[3].previous_status === "INCONCLUSIVE" && !s2.conflict
    && new Set(s2.posts).size === 2, JSON.stringify({ h: h.map(x => x.status), posts: s2.posts }));
  return s.conflict.slice(0, 140);
});
await check("Ağ kopması: yanıtı kaybolan karar aynı request_id ile yeniden gönderilince ikinci kez kaydedilmiyor", async () => {
  await wrapReviewFetch();
  await ev(`window.__rvDropNext = true; return true;`);
  await decide("INCONCLUSIVE", "Ağ testi: karar verilemedi");
  await settled();
  const s1 = await rvState();
  assert(s1.msg.includes("ulaşılamadı") && (await revHistory()).length === 5, JSON.stringify(s1));   // sunucu işledi
  await ev(`document.querySelector("${RV} form button[type=submit]").click(); return true;`);
  await waitFor(`document.querySelector("${RV} .msg").textContent === "Bu karar zaten kaydedilmişti."`);
  const s2 = await rvState(), h = await revHistory();
  assert(h.length === 5 && s2.posts.length === 2 && s2.posts[0] === s2.posts[1] && s2.badge === "Karar verilemedi",
    JSON.stringify({ n: h.length, posts: s2.posts, badge: s2.badge }));
  await ev(`document.getElementById("detailClose").click(); return true;`);
  return `aynı kimlik ${s2.posts[0].slice(0, 8)}`;
});
await check("İstatistikler: insan incelemesi kutusu API ile aynı; otomatik 'Kayıtlı ihlal' sayısı değişmedi", async () => {
  await ev(`document.getElementById("tab-stats").click(); return true;`); await idle("sStatus");
  const q = new URLSearchParams(await ev(`const f = document.getElementById("sForm");
    return { from: dayStartISO(f.elements.from.value), to: dayStartISO(f.elements.to.value, 1), tz: TZ };`));
  const s = await api(FULL, `/api/history/summary?${q}`);
  const t = await ev(`return Object.fromEntries([...document.querySelectorAll("#sReview div")].map(d => [d.dataset.review, d.querySelector("b").textContent]));`);
  const auto = await ev(`return [...document.querySelectorAll("#sTiles div")].find(d => d.querySelector("span").textContent === "Kayıtlı ihlal")?.querySelector("b").textContent;`);
  for (const k of ["UNREVIEWED", "CONFIRMED_VIOLATION", "FALSE_ALARM", "INCONCLUSIVE"])
    assert(t[k] === s.by_review_status[k].toLocaleString("tr-TR"), `${k}: ${t[k]} != ${s.by_review_status[k]}`);
  assert(s.by_review_status.INCONCLUSIVE === 1 && auto === s.incidents.verified.toLocaleString("tr-TR")
    && s.incidents.verified === summary.incidents.verified, JSON.stringify({ t, auto, v: s.incidents.verified }));
  await shot("17_istatistik_inceleme");
  return JSON.stringify(t);
});

// ================================================================ 390 px mobil
await viewport(390, 844, true);
for (const [tab, idx] of [["live", "06"], ["history", "07"], ["stats", "08"], ["runs", "09"]]) {
  await check(`390px: ${tab} sekmesinde yatay taşma yok`, async () => {
    await go(`${FULL}/#${tab}`);
    if (tab !== "live") await idle({ history: "hStatus", stats: "sStatus", runs: "rStatus" }[tab]);
    const w = await ev(`return { sw: document.documentElement.scrollWidth, iw: window.innerWidth };`);
    await shot(`${idx}_${tab}_390`);
    assert(w.sw <= w.iw, JSON.stringify(w));
    return JSON.stringify(w);
  });
}
await check("390px: detay penceresi ekrana sığıyor", async () => {
  await go(`${FULL}/#history`); await idle("hStatus");
  await ev(`document.querySelector("#hTable tbody tr button").click(); return true;`);
  await waitFor(`document.getElementById("detail").open && document.querySelector("#detailBody dl")`);
  const r = await ev(`const b = document.getElementById("detail").getBoundingClientRect();
    const over = [...document.querySelectorAll("#detailBody dd")].some(dd => dd.getBoundingClientRect().right > b.right + 1);
    return { l: b.left, r: b.right, w: innerWidth, over, nul: /null/.test(document.getElementById("detailBody").textContent) };`);
  assert(!r.over && !r.nul, "değer taşması veya null metni: " + JSON.stringify(r));
  await shot("10_detay_390");
  assert(r.l >= 0 && r.r <= r.w, JSON.stringify(r));
});
await check("390px (FAZ 02-C): karar paneli pencereye sığıyor, seçenekler ve not alanı taşmıyor", async () => {
  await ev(`document.getElementById("detailClose").click(); return true;`);
  await openReview(REV_INC.incident_id);
  await ev(`document.querySelector("${RV} form").scrollIntoView(); return true;`);
  const r = await ev(`const b = document.getElementById("detail").getBoundingClientRect();
    const over = [...document.querySelectorAll("${RV} label, ${RV} textarea, ${RV} button, ${RV} li, ${RV} .rv-now")]
      .filter(x => x.getBoundingClientRect().right > b.right + 1).map(x => x.tagName);
    return { over, l: b.left, r: b.right, w: innerWidth, sw: document.getElementById("detail").scrollWidth,
             cw: document.getElementById("detail").clientWidth };`);
  await shot("19_inceleme_390");
  await ev(`document.getElementById("detailClose").click(); return true;`);
  assert(!r.over.length && r.l >= 0 && r.r <= r.w && r.sw <= r.cw + 1, JSON.stringify(r));
});

// ================================================================ roller (FAZ 6)
await viewport(1400, 1000);
await go(`${FULL}/#history`);
await check("Çıkış: giriş ekranına döner, API 401, önceki kullanıcının verisi DOM'da kalmaz", async () => {
  await uiLogout();
  const code = await ev(`return (await fetch("/api/history/incidents")).status;`);
  const left = await ev(`return { rows: document.querySelectorAll("tbody tr").length, imgs: [...document.images]
    .filter(i => i.getAttribute("src")).length, tiles: document.querySelectorAll("#grid .stage").length };`);
  assert(code === 401 && left.rows === 0 && left.imgs === 0 && left.tiles === 0, JSON.stringify({ code, left }));
});
await check("Viewer: #live adresi bile istatistiğe düşer; görüntü ve canlı API'ler kapalı", async () => {
  await ev(`history.replaceState(null, "", "/#live"); return true;`);
  await uiLogin("ui_viewer");
  await waitFor(`!document.getElementById("appTabs").hidden`);
  await idle("sStatus");
  const s = await ev(`return { liveTab: document.getElementById("tab-live").hidden, stats: !document.getElementById("view-stats").hidden,
    user: document.getElementById("userName").textContent };`);
  assert(s.liveTab && s.stats && s.user.includes("İzleyici"), JSON.stringify(s));
  await ev(`document.getElementById("tab-history").click(); return true;`); await idle("hStatus");
  const g = await ev(`return { restricted: [...document.querySelectorAll("#hTable td .why")].filter(x => x.textContent === "yetki gerekli").length,
    thumbs: document.querySelectorAll("#hTable img.thumb").length };`);
  const inc = (await api(FULL, "/api/history/incidents?status=closed&limit=200")).items.find(i => i.snapshot);
  const codes = await ev(`return [await fetch(${JSON.stringify(inc.snapshot)}).then(r => r.status),
    await fetch("/api/state").then(r => r.status), await fetch("/api/admin/users").then(r => r.status)];`);
  await shot("13_viewer_gecmis");
  assert(g.restricted >= 1 && g.thumbs === 0 && JSON.stringify(codes) === "[403,403,403]", JSON.stringify({ g, codes }));
  return JSON.stringify(codes);
});
await check("Viewer (FAZ 02-C): inceleme sonucu salt okunur; karar formu, inceleyen adı ve gerekçe yok; yazma ve geçmiş API'si 403", async () => {
  const row = await ev(`return document.querySelector('#hTable tr[data-incident="${REV_INC.incident_id}"] td.rv-cell')?.textContent;`);
  await openReview(REV_INC.incident_id);
  const v = await ev(`const r = document.querySelector("${RV}");
    return { form: !!r.querySelector("form"), ta: !!r.querySelector("textarea"), txt: r.textContent,
      queue: document.getElementById("hQueue").hidden };`);
  const codes = await ev(`const p = "/api/history/incidents/${REV_INC.incident_id}";
    const w = await fetch(p + "/review", { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF },
      body: JSON.stringify({ status: "FALSE_ALARM", expected_version: 5, request_id: crypto.randomUUID() }) });
    return [w.status, (await fetch(p + "/reviews")).status];`);
  await shot("18_viewer_inceleme");
  await ev(`document.getElementById("detailClose").click(); return true;`);
  assert(row && row.startsWith("Karar verilemedi") && !v.form && !v.ta && v.queue && v.txt.includes("Karar verilemedi")
    && !/ui_admin|ui_cam1|Ağ testi|Gerekçe:|null|undefined/.test(v.txt) && JSON.stringify(codes) === "[403,403]",
    JSON.stringify({ row, v, codes }));
  return JSON.stringify(codes);
});
await check("Kamera kapsamı (yalnız cam1): geçmişte başka kamera görünmüyor", async () => {
  await uiLogout(); await uiLogin("ui_cam1");
  await waitFor(`!document.getElementById("appTabs").hidden`);
  await ev(`document.getElementById("tab-history").click(); return true;`); await idle("hStatus");
  const cams = await ev(`return [...new Set([...document.querySelectorAll("#hTable tbody tr td:nth-child(2) .why")].map(x => x.textContent.split(" ")[0]))];`);
  assert(JSON.stringify(cams) === '["cam1"]', cams);
});
await check("Kamera kapsamı (FAZ 02-C): cam1 inceleyicisi kendi kamerasında karar verebiliyor, kapsam dışı ihlale yazamıyor (404)", async () => {
  await openReview(REV_INC.incident_id);
  const f = await ev(`return !!document.querySelector("${RV} form") && !document.getElementById("hQueue").hidden;`);
  const out = (await api(FULL, "/api/history/incidents?camera_id=cam2&limit=5")).items[0].incident_id;
  const code = await ev(`return (await fetch("/api/history/incidents/${out}/review", { method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": CSRF },
    body: JSON.stringify({ status: "FALSE_ALARM", expected_version: 0, request_id: crypto.randomUUID() }) })).status;`);
  await ev(`document.getElementById("detailClose").click(); return true;`);
  await uiLogout();
  assert(f && code === 404, JSON.stringify({ f, code }));
});

// ================================================================ boş veri ve DB hatası
await check("Boş veritabanı: anlaşılır boş durum mesajları", async () => {
  await go(`${EMPTY}/#history`); await uiLogin("ui_admin"); await idle("hStatus");
  const h = await text("#hStatus");
  await go(`${EMPTY}/#stats`); await idle("sStatus");
  const c = await text("#sChart");
  await go(`${EMPTY}/#runs`); await idle("rStatus");
  const r = await text("#rStatus"), cams = await text("#rCams");
  await shot("11_bos_runs");
  assert(h === "Bu filtrelere uyan ihlal kaydı yok." && c === "Bu aralıkta ihlal kaydı yok." &&
    r === "Bu filtrelere uyan run yok." && cams === "Henüz kayıtlı kamera yok.", JSON.stringify({ h, c, r, cams }));
});
await check("DB erişilemez (503): giriş ekranında anlaşılır hata, veri gösterilmez", async () => {
  await go(`${BAD}/#history`);
  await waitFor(`document.getElementById("loginStatus").textContent.includes("Veritabanına")`);
  await uiLogin("ui_admin");
  await waitFor(`document.getElementById("loginStatus").classList.contains("err") &&
    document.getElementById("loginStatus").textContent.includes("Veritabanına")`);
  assert(await ev(`return document.getElementById("appTabs").hidden;`), "sekmeler göründü");
  await shot("12_db_503");
});

// ---------------------------------------------------------------- rapor
ws.close();
browser.kill();
for (const [s, n, d] of results) console.log(`[${s}] ${n}${d ? " — " + d : ""}`);
const failed = results.filter(r => r[0] === "FAIL").length;
console.log(`SONUÇ: ${results.length - failed}/${results.length} PASS`);
process.exit(failed ? 1 : 0);
