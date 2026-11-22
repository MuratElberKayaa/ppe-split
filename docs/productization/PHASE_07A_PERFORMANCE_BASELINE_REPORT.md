# FAZ 07-A — Performans ölçümü altyapısı ve taban çizgisi

Tarih: 2026-11-22/23 · Dal: `integration/faz-01` (başlangıç `5b6c082`) · Ortam: ASUS dizüstü, Windows 11 26200,
Ryzen 7 6800HS (8C/16T), 15.3 GB RAM, RTX 3050 Laptop 4 GB (sürücü 566.07), Python 3.12.6, torch 2.14.1+cu126,
Ultralytics 8.4.183, OpenCV 4.10.0.84.

**Özet.** Bu fazda modeli hızlandırmadık; gerçek performansı doğru ölçecek altyapıyı kurduk ve sahte yükle
doğruladık. Kamera başına pencere FPS'i, kare muhasebesi (stride ile bilinçli atlama ↔ yük kaynaklı düşme), kuyruk
derinliği, ayrıştırılmış aşama süreleri, olay→outbox ve outbox→dashboard teslim gecikmesi, en az örnek şartlı
P50/P95/P99, süreç örneği kimliği (yeniden başlatmada seri ayrımı), ölçüm kaynağı etiketi (üretim/benchmark/sentetik)
ve kapsamı doğru süreç ağacı/GPU/WSL kaynak toplayıcısı eklendi. Profil A (sahte dedektör, 7 senaryo) **PASS**,
Profil B1 (yalnız kod çözme) **PASS**, Profil B2 (gerçek YOLO) **BLOCKED** (RAM), Profil C (gerçek RTSP)
**BLOCKED** (cihaz yok). **Gerçek CUDA performansı bu fazda ölçülmedi**; FAZ 07-B planı hazır.

---

## 1. Mevcut performans mimarisi (ön analiz)

```
kaynak (dosya/RTSP/YouTube)
  └─ kamera işçi süreci (mp spawn, kamera başına 1; detector.stream_worker)
       ├─ Ultralytics yükleyici: dosya = senkron çözme (LoadImagesAndVideos)
       │                        canlı = okuyucu thread + ≤30 karelik liste (LoadStreams)
       ├─ YOLO (best.pt, kendi CUDA bağlamı) → ByteTrack → eşleştirme + PPEMonitor → IncidentTracker
       ├─ çizim + JPEG → DurableSender: kare = en yenisi kazanır (1 yuva), olay/rapor = SQLite outbox (kalıcı)
       └─ telemetry.CameraTelemetry → <OUTBOX_DIR>/<cam>.health.json (5 sn) + kare meta'sında 'health' özeti (1 sn)
  dedektör ana süreci (camwatch.watch) ── manifest ──► supervisor (Job Object) ──► supervisor.health.json ──► dashboard
```

Ön sorular:

| # | Soru | Yanıt (kod incelemesi) |
|---|---|---|
| 1 | Her kamera bağımsız model mi yüklüyor? | **Evet.** `stream_worker` → `YOLO(MODEL_PATH)` her işçi sürecinde (`detector.py:466`). Takip durumu izole; bellek paylaşılmaz. |
| 2 | GPU belleği paylaşılıyor mu? | **Hayır.** Her süreç kendi CUDA bağlamını + ağırlıklarını taşır (FAZ 9: kamera başına ~215 MB cihaz belleği). GPU hesap kapasitesi paylaşılır (FAZ 9: 1→6 kamerada çıkarım p50 17→43 ms). |
| 3 | Video çözme CPU'da mı, GPU'da mı? | **CPU.** OpenCV/FFmpeg yazılım çözücü; donanım hızlandırma (`CAP_PROP_HW_ACCELERATION`) hiçbir yerde ayarlanmıyor. FFmpeg çok thread'li (B1: 1080p'de ~2.7 çekirdek, çevrimdışı tam hızda). |
| 4 | Kamera başına hedef FPS nasıl belirleniyor? | Açık bir hedef yok: **beklenen işlenen FPS = kaynak FPS / VID_STRIDE** (üretim stride 2 → 25 fps kaynakta 12.5). Dosya, `wall0 + t` ile gerçek zamana sabitlenir (önde gidince uyur); canlı akış kare geldikçe işlenir. |
| 5 | Kaynak ile çıkarım arasında sınırlı kuyruk var mı? | Canlı akış: Ultralytics `LoadStreams` liste tamponu **≤ 30 kare** (`BUFFER=1`, varsayılan, FIFO) veya **1 kare** (`BUFFER=0`, yalnız son). Dosya: kuyruk yok. Dashboard'a kare: 1 yuva (en yenisi). Olaylar: kalıcı outbox, `OUTBOX_MAX_*` ile sınırlı. |
| 6 | İşlenmeyen kareler nerede atlanıyor? | (a) **VID_STRIDE**: okuyucuda `grab()` (çözülür, renk dönüşümü yok) — bilinçli. (b) `BUFFER=0`: okuyucu eski kareyi yenisiyle değiştirir — yük kaynaklı, **sayılmıyor**. (c) `BUFFER=1` + tampon dolu: okuyucu `grab()` çağırmaz; düşme FFmpeg/soket/kamera tarafında olur — **gözlenemez**. (d) Dashboard JPEG'leri: en yenisi kazanır (olay değil). Dosyada yük kaynaklı düşme yoktur. |
| 7 | Akış birikince gecikmiş kareler işlenmeye devam ediyor mu? | **Evet (varsayılan `BUFFER=1`).** Kuyruk FIFO; yetişemeyen işçi giderek eskiyen kareleri işler, gecikme birikir (yakalama/atlama politikası yok). Telemetri bunu `lag_sec` + `lagging` bayrağıyla görür. Profil A "overload" senaryosu bu davranışı yeniden üretir (40 sn'de 14.5 sn birikme). |
| 8 | Dedektör → outbox → dashboard süresi nasıl ölçülüyordu? | **Ölçülmüyordu.** FAZ 9 yalnız dashboard tarafını (kare ingest, DB olay yazımı) ölçmüştü. Bu fazda eklendi (§2.3). |
| 9 | Supervisor restart metrikleri nasıl etkiliyor? | İşçi/dedektör yeniden başlayınca telemetri **sıfırdan** başlar. Önceki örnekleyici (`sampler.py`) kamerayı yalnız kimliğiyle anahtarlıyordu → eski ve yeni sürecin sayaçları aynı seride karışabilirdi. Artık her süreç örneğinin `instance_id`'si var; toplayıcı seri anahtarı = kamera + `instance_id`. |
| 10 | Sağlık sistemiyle ilişki | `perf` bloğu aynı `health.json`'da (supervisor'ın okuduğu dosya; supervisor sözleşmesi değişmedi). Dashboard'a kare meta'sındaki beyaz listeli özet gider; Kamera Sağlığı kartı "Analiz hızı" satırını ingest tazeliğine göre measured/stale/unavailable gösterir. |

Zaten var olan ve **yeniden yazılmayan** ölçümler: aşama süreleri (`r.speed` preprocess/inference/postprocess,
ByteTrack sarmalayıcısı, match/monitor/render/submit), `lag_sec`, 1 sn'lik `proc_fps`, kapsam, sinyal/donma, süreç
CPU/RSS/thread/tanıtıcı, NVML/torch bellek, outbox metrikleri, dashboard `/api/ops/metrics`, `sampler.py`/`soak.py`.

## 2. Ölçüm noktaları ve veri sözleşmesi

### 2.1 Kamera `perf` bloğu (`health.json`, şema `ppe.camera-perf/1`)

| Alan | Anlam | Nitelik |
|---|---|---|
| `instance_id` | Süreç örneği (her başlatmada yeni, 12 hex) | — |
| `origin`, `profile` | `production` / `benchmark` / `synthetic` (`PPE_PERF_ORIGIN`, `PPE_BENCH_PROFILE`) | geçersiz → production |
| `fps.processed_window` | Son 10 sn penceresinde işlenen kare/sn: (n−1)/(şimdi − penceredeki ilk kare) — akış durursa düşer, donmaz | ölçüldü |
| `fps.expected_processed` | kaynak FPS / stride | türetildi |
| `fps.input_consumed_est` | işlenen × stride (okuyucunun tükettiği kaynak karesi hızı) | dosyada kesin, canlıda tahmini |
| `frames.processed / source_consumed_est / skipped_stride` | Kare muhasebesi; `skipped_stride` = bilinçli atlama | ölçüldü / türetildi |
| `frames.dropped_load` | Yük kaynaklı düşme: dosyada **0 (tasarım gereği)**; canlıda **null + `not_observable_in_loader`** | 0 uydurulmaz |
| `frames.no_signal_frames / source_lost / reconnect_attempts / source_open_failures` | Kod çözme/kopma vekilleri | ölçüldü |
| `queue.mode / capacity / depth{p50,p95} / depth_max` | `stream_buffer`(30) / `latest_only`(1) / `file_sync` | ölçüldü |
| `latency_ms.<aşama>` | `frame, wait, source_wait, preprocess, inference, postprocess, bytetrack, match, monitor, decision, render, submit, event_to_outbox` → n, p50, p95, p99, max, insufficient | ölçüldü |
| `lag_sec` + `basis` | `file_timeline` (ölçüldü) / `nominal_fps_assumed` (tahmini) / `synthetic_timeline` | dayanak açık |
| `last_frame_at`, `process_started_at`, `clock: monotonic` | Zaman damgaları (süreler monotonic) | — |
| `sampling` | yöntem, pencere, en az örnek kuralı | — |

`source_wait_ms` = üreteç bekleme süresi − (preprocess + inference + postprocess + ByteTrack): dosyada ≈ kod çözme
(+ stride ile atlanan karelerin `grab`'i), canlı akışta okuyucu kuyruğunu bekleme. `decision_ms` = eşleştirme +
PPEMonitor. `event_to_outbox_ms` = kare üreteçten çıktıktan (YOLO + ByteTrack bitti) olaylar outbox'a yazılana kadar
(yalnız olay taşıyan karelerde).

Dashboard'a giden özet (`compact`) yalnız 4 yeni alan ekler: `fps_window`, `expected_fps`, `lag_basis`, `origin`
(dashboard `observability.sanitize_health` beyaz listesi; başka alan geçemez).

### 2.2 Gizlilik

`perf` bloğu ve toplayıcı çıktısı kaynak adresi, kimlik bilgisi, hata metni, komut satırı, görüntü, olay/incident
kimliği içermez. Toplayıcı sağlık/durum dosyalarından **beyaz liste** alan okur; süreç komut satırını yalnız rol için
okur, bellekte bile yalnız argüman özetini (SHA-256) tutar. Testler: `test_perf_block_contains_no_source_or_secret`,
`test_read_cameras_whitelists_and_counts_bad_files`, `test_command_lines_and_secrets_never_leave_the_collector`,
`test_performance_row_in_api_for_scoped_roles_without_secrets`, `test_status_file_latency_is_bounded_and_secret_free`.

### 2.3 Teslim gecikmesi (`DurableSender.latency_stats()` → `status.json` `latency`)

| Alan | Başlangıç → bitiş | Saat |
|---|---|---|
| `persist_ms` | outbox yazımı (SQLite transaction) | perf_counter |
| `ack_ms` | olay/rapor POST gidiş-dönüş (2xx) | perf_counter |
| `frame_post_ms` | canlı kare POST (2xx) | perf_counter |
| `delivery_live_ms` | outbox `created_at` → 2xx; bu süreçte yazılmış | aynı host duvar saati |
| `delivery_replay_ms` | aynı; süreç açılmadan önce yazılmış (kesinti süresi dahil) | aynı host duvar saati |
| `clock_anomalies` | saat geri gittiği için atılan örnek sayısı | — |

`created_at` kalıcı olduğu için duvar saatidir; dedektör ve teslim aynı makinede olduğundan farklı bilgisayar saati
karışmaz. Saat geri alınırsa örnek **atılır ve sayılır** (uydurulmaz). Dashboard'un saatiyle (container) **hiçbir
fark hesaplanmaz**; dashboard tarafı süreleri kendi `perf_counter`'ıyla ölçmeye devam eder (`/api/ops/metrics`).

### 2.4 Uçtan uca alarm gecikmesi — ne ölçülebilir, ne ölçülemez

| Bölüm | Durum |
|---|---|
| Gerçek çekim anı → kare okuyucuya ulaştı | **Ölçülemez** (RTSP'de çekim zaman damgası yok). Yalnız dosya kaynağında `lag_sec` dosya zaman çizelgesine göre ölçülür; canlıda **tahmini**. Gerçek ölçüm için FAZ 07-B §5 (ekran-saati yöntemi). |
| Kare üreteçten çıktı (çıkarım bitti) → olay outbox'ta | `event_to_outbox_ms` (ölçüldü) |
| Çıkarım dahil kare süresi | `frame_ms`, `wait_ms`, aşamalar (ölçüldü) |
| Outbox → dashboard 2xx | `delivery_live_ms` (ölçüldü, aynı host) |
| Dashboard → DB commit | `/api/ops/metrics` `db_write.events` (FAZ 9) |
| Dashboard → kullanıcı ekranı | WebSocket probu (FAZ 9) / UI yoklaması (sağlık ekranı 10 sn) |

Bileşenlerin yüzdelikleri **toplanmaz** (yüzdelik toplamı yüzdelik değildir). Bu nedenle raporlarda "uçtan uca
alarm gecikmesi" diye tek bir sayı **verilmez**.

## 3. FPS ve gecikme hesapları

- **Pencere FPS:** `perfstats.RateWindow(10 sn)`; zaman damgaları monotonic; geri giden damga yok sayılır; yeni run'da
  sıfırlanır (yeniden bağlanma beklemesi FPS'i düşürmez, ama durma süresince FPS 0'a iner). Gözlem < 1 sn → null.
- **Yüzdelikler:** `perfstats.summarize` — doğrusal enterpolasyon (numpy `linear` ile eşdeğer, testli); **en az örnek**
  p50 ≥ 5, p95 ≥ 20, p99 ≥ 100. Eksikse değer null ve `insufficient` listesinde. NaN/inf/None/bool örnek sayılmaz.
- **Örnekleme:** kare başına sınırlı kayan pencere (son 600 kare = `HEALTH_WINDOW`); teslim pencereleri 512 mesaj;
  toplayıcı aralığı 2 sn (GPU her 5 örnekte bir). Sağlık dosyası 5 sn'de bir (`HEALTH_EVERY`).
- **Lag:** (ilk kareden beri geçen monotonic süre) − (işlenen kaynak süresi). Dosyada ölçüm; canlıda nominal FPS ve
  kare düşmediği varsayımına dayanır (`BUFFER=0` ile kare düşerse lag fazla görünür) → **tahmini**.
- **Eğim:** yalnız ≥ 600 sn pencerede hesaplanır (kısa pencerede saatlik eğim anlamsız; önceki örnekleyici bunu
  yapmıyordu).

## 4. CPU / RAM / GPU kaynak izleme (`tools/reliability/perfmon.py`)

| Kapsam | Ölçüm | Not |
|---|---|---|
| Host | toplam / kullanılabilir RAM, sistem CPU %, sayfa dosyası (30 sn'de bir; Windows'ta ~0.5 sn süren çağrı), disk | — |
| Süreç ağacı | Kök PID'in ağacı: rol (`supervisor`, `detector_main`, `camera_worker`, `*_launcher`, `other`), RSS, **USS**, commit, CPU, thread, tanıtıcı | kimlik = PID + oluşturulma zamanı |
| Ağaç belleği | **RSS toplamı = üst sınır** (paylaşımlı DLL sayfaları her süreçte tekrar sayılır), **USS toplamı = alt sınır**; commit (sayfa dosyası karşılığı) ayrı | çift sayım yok |
| GPU | NVML (yoksa `nvidia-smi`): kullanım, cihaz belleği, sıcaklık, güç — **cihaz geneli**; süreç RSS'iyle karıştırılmaz; süreç içi `torch_reserved_mb` ayrı | desteklenmeyen alan null; GPU yok → `unavailable` + neden |
| WSL2/Docker | `vmmem*` working set (VM'nin host görünümü) | container içi bellek DEĞİL |
| Toplayıcı | kendi CPU %, RSS, örnek süresi, yazıcı durumu | ölçüm maliyeti |

Doğruluk bulguları (bu fazda ölçülerek düzeltildi):

1. İlk sürümde toplayıcı örneği p50 **1.55 sn** sürüyor ve **%77 CPU** harcıyordu: `swap_memory()` ~0.5 sn, tüm
   süreçlerin `memory_info`'su (WSL taraması) ~1.6 sn, `nvidia-smi` süreci ~1.5 sn. Düzeltme: sayfa dosyası 30 sn'de
   bir, WSL için önce yalnız ad, NVML. Sonuç: örnek p50 **76–116 ms**, CPU p50 **%3.2–5.3**, RSS ~61 MB.
2. Windows `private` (commit) fiziksel bellek değildir: sahte işçide commit ~515 MB, USS ~29 MB, RSS ~47 MB
   (numpy/OpenBLAS rezervleri). Ağaç belleği artık USS–RSS aralığıyla verilir; commit ayrı alan.
3. Windows venv `python.exe` başlatıcıdır: başlatıcı ile gerçek yorumlayıcı aynı argümanları taşır (argv[0] farklı).
   Toplayıcı bunları `*_launcher` olarak ayırır ve rol toplamlarına katmaz.
4. Ağaç dışı tek ek okuma: `vmmem*` adlı süreçlerin belleği. Başka hiçbir sürecin komut satırı/belleği okunmaz
   (`test_only_own_tree_is_touched`, `test_wsl_vm_reads_memory_only_of_vmmem`).

## 5. Kamera başına metrikler

Kamera başına: pencere FPS, beklenen FPS, kare muhasebesi, kuyruk, aşama yüzdelikleri, lag (+dayanak), bayraklar,
worker RSS/USS, teslim gecikmesi. Toplayıcı özeti kamerayı **süreç örneği başına** ayırır: sayaç farkı yalnız aynı
örnek içinde alınır; bir örnekte sayaç azalırsa fark "ölçülemedi" sayılır (eksi değer üretilmez).

Dashboard (Kamera Sağlığı kartı, "Analiz hızı" satırı; viewer/supervisor/admin — kamera kapsamına göre):
`12.4 kare/sn (gereken 12.5) · birikme 0.3 sn (tahmini) · Ölçüldü (2 sn önce) · TEST VERİSİ`.
Nitelik: **Ölçüldü** (güncel, analiz sürüyor) / **Eski veri** (son bilinen değer, güncel ingest yok) / **Ölçüm yok**
(veri yok veya görüntü işlenmiyor — 0 gösterilmez). Gecikme dosyada "(ölçüldü)", canlıda "(tahmini)". Sentetik veya
benchmark kaynaklı ölçüm "TEST VERİSİ". Çıkarım/kare p95 yalnız admin teknik ayrıntısında. Kamera bağlantı durumu ve
supervisor/işçi sağlığı kartta zaten vardı (FAZ 06-A/B) — değişmedi. Eski dedektör (`fps_window` yok) → 1 sn'lik
`proc_fps` "anlık" dayanakla gösterilir.

## 6. Benchmark profilleri (`tools/reliability/perfbench.py`)

| Profil | Ne | Bu fazda |
|---|---|---|
| `preflight` | RAM/disk/Python süreç sayısı/WSL VM/GPU → PASS / BLOCKED (fail-closed) | çalıştı |
| A `fake` | Gerçek supervisor + camwatch + telemetri + outbox + DurableSender; model yok; işçi bilinen hız ve "çıkarım" süresiyle; yerel sahte ingest | **PASS** (7 senaryo) |
| B1 `decode` | İzinli videoların yalnız OpenCV çözme maliyeti | **PASS** |
| B2 `model` | Gerçek YOLO çevrimdışı video | **BLOCKED** (RAM); çalıştırma yolu bilerek yok — FAZ 07-B |
| C `rtsp` | Gerçek RTSP | **BLOCKED** (cihaz yok); YouTube eşdeğer sayılmaz |

Çıkış kodu: 0 PASS, 1 FAIL, 3 BLOCKED, 4 ABORTED. Her sonuç `run_id`, `provenance` (git commit, değişmiş izli dosya
sayısı, paket sürümleri, model SHA-256, GPU adı, RAM, kamera kimlikleri) ve senaryo parametrelerini taşır.

## 7. Kaynak güvenliği

- Ön kontrol eşikleri (MB): fake 400 + 80/kamera; decode 800; model **1024 + 1600/kamera** (FAZ 9: kamera süreci
  1.0–1.6 GB RSS; FAZ 02-B 4 kamera ~6.4 GB). Bellek ölçülemezse BLOCKED.
- Koşu boyunca `RamGuard`: kullanılabilir RAM tabanın altına inerse (fake/decode 400 MB, model 1024 MB) koşu durur,
  sonuç ABORTED. Ölçülemeyen bellek de tetikler.
- Disk: fake 1 GB, model 2 GB boş; JSONL yazıcısı 1 GB boşluğun altında yazımı askıya alır (görünür sayaç).
- Sahte ingest yalnız `127.0.0.1`; supervisor/dedektör `DETECTOR_ENV_FILE=none` + `evaluation.isolation` denetimi;
  geçici `OUTBOX_DIR`, kamera kilidi klasörü, run klasörü (koşu sonunda silinir).
- Hiçbir süreç/container durdurulmadı; `career-agent` ve diğer projelere dokunulmadı. Senaryolardaki "öldürme"
  yalnız koşunun kendi supervisor/işçi süreçlerine uygulandı.
- Gerçek YOLO, GPU benchmark ve 24 saatlik soak **başlatılmadı**.

Gözlenen makine durumu (paylaşımlı geliştirici dizüstü): kullanılabilir RAM ön kontrollerde **0.9–1.9 GB**, Profil A
4 kamerada en düşük **0.81 GB**, B1 sırasında en düşük **0.44 GB**; WSL2 VM working set ~2.4 GB.

## 8. Gerçekleştirilen testler

### 8.1 Birim / entegrasyon

| Paket | Sonuç | Yeni |
|---|---|---|
| `detector` pytest (tam) | **714 passed** (önce 691) | `tests/test_perf_metrics.py` (23): FPS doğruluğu ve durmada düşüş, stride ↔ yük düşmesi ayrımı, en az örnek kuralı, numpy eşdeğerliği, eksik/NaN, eskimiş kare, kuyruk derinliği, instance kimliği, origin, GPU yok / NVML hatası, kare başına maliyet < 1 ms (1080p), teslim gecikmesi canlı/replay, saat geri gidişi, başarısız teslimde örnek yok ve olay korunur, sınırlı pencere, gizli bilgi yok |
| `tools/reliability` (perfmon, soak_stop, rel_image, steelbench) | **55 passed, 1 skipped** | `test_perfmon.py` (21): roller/başlatıcı, USS–RSS sınırları, PID yeniden kullanımı, yalnız kendi ağacı, kök değişimi, GPU yok/hatalı/desteklenmeyen alan, WSL kapsamı, JSONL döndürme / disk dolu / bozuk satır, kamera beyaz listesi, yeniden başlatmada seri ayrımı, eskimiş örnek dışlama, kısa pencerede eğim yok, toplayıcı belleği sınırlı, provenance, ön kontrol fail-closed, RamGuard, B2/C asla çalışmaz |
| `dashboard` pytest (izole PostgreSQL) | **639 passed** (önce 626) | `tests/test_camera_performance.py` (13): measured/stale/unavailable, canlı gecikme tahmini, eski dedektör yedeği, origin, beyaz liste, rol kapsamı + gizli bilgi |
| UI `--ui-health` (Edge) | **21/21 PASS** (ekran görüntüleri incelendi: masaüstü + 390 px mobil) | +1 kontrol: "Analiz hızı" satırı, TEST VERİSİ etiketi, bağlantı yokken "Ölçüm yok" |
| UI `--ui`, `--ui-live`, `--ui-cams` | **42/42, 153/153, 17/17 PASS** | regresyon |

Testlerin ana PostgreSQL'e ulaşmadığı: dashboard testleri yalnız `isolated_dashboard_tests.py` ile (geçici
`postgres:17`, yayınlanmış port yok, `cluster_name=ppe-ephemeral-test` + `db_guard` fail-closed); dedektör ve araç
testleri DB kullanmaz. Supervisor circuit breaker, kamera kilitleri, outbox bütünlüğü ve secret redaction mevcut
paketlerle (dedektör tam paket) yeniden doğrulandı.

### 8.2 Profil A — sahte dedektör (origin=synthetic; **model kapasitesi DEĞİL**)

Bilinen doğru: kaynak 25 fps, stride 2 → beklenen **12.5** işlenen kare/sn; "çıkarım" 20 ms ± 5 ms (uyku);
25 karede bir olay. 60 sn koşu, 8 sn ısınma, 2 sn örnekleme. Ham veri `tools/reliability/output/2026112*_perfA_*`.

| Senaryo | Kamera | Pencere FPS p50 (kamera başına) | Çıkarım p50 / p95 / p99 ms (n) | Olay: yazılan / ulaşan / eksik / tekrar | Süreç örnekleri | Sonuç |
|---|---|---|---|---|---|---|
| steady | 1 | 12.457 | 20.23 / 24.99 / 25.51 (600) | 30 / 30 / 0 / 0 | cam1: 1 | PASS |
| steady | 2 | 12.448, 12.447 | 20.19 / 24.97 / 25.43 | 60 / 60 / 0 / 0 | 1, 1 | PASS |
| steady | 4 | 12.459, 12.439, 12.439, 12.440 | 20.19–20.26 / 24.94–25.01 / 25.30–26.86 | 120 / 120 / 0 / 0 | 1, 1, 1, 1 | PASS |
| worker_restart (cam1 20. sn'de çöker, yalnız o yeniden başlar) | 2 | cam1: 12.477 → 12.439; cam2: 12.457 | 20.0–20.2 / 24.96–24.99 | 59 / 59 / 0 / 0 (1 replay, 945 ms) | cam1: **2**, cam2: **1** | PASS |
| detector_crash (ana süreç 30. sn'de çöker, supervisor yeniden başlatır) | 2 | önce 12.459 / 12.457, sonra 12.441 / 12.441 | 20.1–20.2 / 24.8–25.1 | 56 / 56 / 0 / 0 | 2, 2 | PASS |
| supervisor_restart (supervisor 30. sn'de öldürülür, Job Object ağacı kapatır, yeni supervisor) | 2 | önce 12.439 / 12.439, sonra 12.420 / 12.420 | 20.1–20.3 / 24.96–25.06 | 56 / 56 / 0 / 0 | 2, 2 (supervisor kimliği 2) | PASS |
| overload (25 fps, stride 1, çıkarım 60 ms → kapasite 16.67) | 1 | **16.403** (beklenen 25 karşılanamaz) | 60.32 / 60.67 / 61.93 | 29 / 29 / 0 / 0 | 1 | PASS: lag 40 sn'de **14.5 sn**, `lagging` bayrağı |

Ölçüm doğruluğu: pencere FPS'i beklenenin %99.4–99.8'i (sapma −0.04…−0.08 kare/sn: kare başına ~1 ms döngü yükü);
çıkarım p50 bilinen 20 ms'in ±0.3 ms'i; overload'da 16.40 / 16.67 (döngü yükü). Kare muhasebesi: işlenen 662 →
`source_consumed_est` 1324, `skipped_stride` 662 (stride 2), yük düşmesi alanı sentetik kaynakta null (gözlenemez).
Yeniden başlatmalarda sayaçlar sıfırdan başlayan ayrı seriler olarak raporlandı (eksi fark 0).

Teslim (sahte ingest, `127.0.0.1`, HTTP/1.1, Nagle kapalı): `persist_ms` p50 1.1–2.6, `ack_ms` p50 1.35–1.6,
`delivery_live_ms` p50 2.1–3.8 ms, en kötü tekil 1004 ms (steady-2, tek örnek: işletim sistemi zamanlaması/yeniden
deneme); `event_to_outbox_ms` p50 1.6–3.1 ms. Olay örnekleri pencere başına 9–30 olduğu için p95/p99 **yetersiz
örnek** (bilerek null). İlk denemede sahte ingest HTTP/1.0 + Nagle nedeniyle `ack_ms` ~60 ms ölçüldü; bu sunucu
kaynaklı yapay gecikmeydi, düzeltildi (dashboard'un gerçek teslim süresi değildir).

Süreç kaynakları (sahte işçi; gerçek model DEĞİL): işçi USS ~29 MB / RSS ~47 MB / commit ~515 MB; supervisor USS
~15 MB / RSS ~27 MB; dedektör ana süreci USS ~12.5 MB / RSS ~22 MB; ağaç (4 kamera) USS 144 MB – RSS 247 MB.
Toplayıcı: CPU p50 %3.2–5.3 (max %14), örnek p50 76–116 ms (ilk örnek ~0.85 sn), RSS ~61 MB, yazıcı kaybı 0,
bozuk satır 0.

### 8.3 Profil B1 — yalnız kod çözme (çevrimdışı throughput; gerçek zamanlı gecikme DEĞİL)

OpenCV 4.10.0 (FFmpeg, yazılım), 16 thread. Kare başına süre = `grab` (+stride−1 ek `grab`) + `retrieve`.

| Video | SHA-256 | Çözünürlük / FPS / süre / codec | Stride | Kare ms p50 / p95 / p99 (n) | Çevrimdışı FPS | CPU çekirdek ort. | Gerçek zaman katı |
|---|---|---|---|---|---|---|---|
| V1 `16533594_1920_1080_25fps.mp4` | `6dd2ad33…66fd64` | 1920×1080 / 25 / 14.92 sn / h264 | 1 | 5.15 / 5.90 / 6.56 (373) | 188.9 | 2.66 | 7.6× |
| | | | 2 | 4.96 / 5.89 / 6.34 (186) | 192.7 | 4.71 | 15.4× |
| V2 `5434223-hd_1920_1080_24fps.mp4` | `df2f645c…01ea2fa4` | 1920×1080 / 23.976 / 24.07 sn / h264 | 1 | 5.28 / 6.95 / 7.74 (577) | 180.1 | 2.74 | 7.5× |
| | | | 2 | 5.91 / 6.91 / 7.38 (288) | 164.6 | 4.22 | 13.7× |
| V3 `8965526-uhd_2160_3840_25fps.mp4` | `b9183548…d0567ef5`* | 2160×3840 / 25 / 12.6 sn / h264 | 1 | 23.97 / 31.46 / 39.51 (315) | 39.1 | 2.24 | 1.6× |
| | | | 2 | 20.66 / 26.66 / 28.67 (157) | 45.6 | 4.68 | 3.7× |

\* Tam özetler `result.json`'da: V1 `6dd2ad33bf1fde977ad1c13ad2900739e81e5d213f1d1e2f89b9f9854066fd64`,
V2 `df2f645caad8d90eee93ad1c5b012de4394981e5eeabd92e37bfc16101ea2fa4`,
V3 `b9183548a9ec8bfddd2298bea144476aa14c29dc7e67c7ce009a2821d0567ef5`. Videoların lisansı **doğrulanmadı**
(`LICENSE_UNVERIFIED`, FAZ 10-A.4'ten beri); yalnız yerel iç ölçüm.

Yorum (tahmini, B1'den türetilmiş): gerçek zamanda 1080p25 bir kamera yalnız kod çözme için ~0.35 çekirdek
(2.66 × 25/189), UHD ~1.4 çekirdek harcar. **Stride 2 kod çözme maliyetini yarıya indirmez**: H.264'te atlanan kare de
çözülür (`grab`); yalnız renk dönüşümü/kopya kazanılır. Bu, FAZ 9'daki "CPU kamera başına ~1.4 çekirdek" bulgusunun
çözmeden kaynaklanan payını açıklar.

### 8.4 Profil B2 / C

| Profil | Kamera | Gereken RAM | Kullanılabilir | Sonuç |
|---|---|---|---|---|
| B2 model | 1 | 2624 MB | 1416 MB | **BLOCKED** (insufficient_resources) |
| B2 model | 2 | 4224 MB | 1423 MB | **BLOCKED** |
| B2 model | 4 | 7424 MB | 1423 MB | **BLOCKED** |
| C RTSP | — | — | — | **BLOCKED** (no_rtsp_camera_available) |

Model: `best.pt` SHA-256 `6886ad2fc301cf992152d4b047307071cac940082ab071175c0ef498fe67ba43`.

### 8.5 Ölçüm maliyeti (detector döngüsü)

`test_frame_cost_of_new_metrics_is_small`: 1080p karede `tel.frame` + kuyruk derinliği + aşama ekleme toplamı
< 1 ms/kare (eşik; FAZ 9 kare bütçesi 40–80 ms). Yeni detector kodu kare başına: 3 çıkarma/toplama, 1 `getattr`
zinciri (kuyruk), 3 deque ekleme; olay taşıyan karede +1. Teslim tarafında başarılı istek başına 1–51 deque ekleme.

## 9. Ölçüm sonuçları ve sınırları

- **Gerçek CUDA performansı ölçülmedi.** Profil A sayıları ölçüm araçlarının doğruluğunu kanıtlar, modelin
  kapasitesini değil. Gerçek modelle bilinen son ölçüm FAZ 9'dur (2026-11-01, IMGSZ 640; `docs/PERFORMANCE_BASELINE.md`).
- Canlı akışta yük kaynaklı kare düşmesi Ultralytics yükleyicisinde **gözlenemez** (sayaç yok; okuyucu thread'ine
  müdahale edilmedi). Alan null kalır.
- Canlı akışta `lag_sec` tahminidir; gerçek çekim→bildirim süresi ölçülmedi.
- `status.json` (teslim gecikmesi) süreç örneği kimliği taşımaz; yeniden başlatılan kamerada teslim istatistiği son
  göndericiye aittir (Profil A worker_restart'ta görüldü). Kamera FPS/aşama serileri etkilenmez.
- NVML bu dizüstüde GPU kullanımını çoğu örnekte vermiyor (null); cihaz belleği ve sıcaklık geliyor. Süreç başına
  VRAM WDDM altında genellikle `[N/A]` — yalnız cihaz geneli + `torch_reserved_mb`.
- Profil A'nın sahte ingest'i dashboard değildir; gerçek dashboard teslim/DB süreleri FAZ 9 ölçümleri ve FAZ 07-B'de
  izole yığınla ölçülecek.
- Paylaşımlı makinede RAM 0.4–1.9 GB arasında dalgalanıyor; aynı ölçümler ayrılmış bir makinede farklı çıkar.

## 10. Bilinen darboğazlar (mevcut kanıtla)

1. **RAM** — kamera başına ayrı süreç + ayrı model/CUDA bağlamı: 1.0–1.6 GB/kamera (FAZ 9), 4 kamerada ~6.4 GB
   (FAZ 02-B). Bu makinede gerçek model benchmark'ını engelleyen etken.
2. **CPU kod çözme** — yazılım H.264: 1080p25 ≈ 0.35 çekirdek/kamera, UHD ≈ 1.4; stride 2 çözmeyi azaltmaz (B1).
3. **Birikme politikası** — `BUFFER=1` (varsayılan) FIFO: yetişemeyen kamera eski kareleri işler, gecikme sınırsız
   büyür (overload: 40 sn'de 14.5 sn). Kare düşmez ama alarm gecikir; `lagging` görünür.
4. **GPU paylaşımı** — süreçler arası zaman paylaşımı: çıkarım p50 1 kamerada 17 ms → 6 kamerada 43 ms (FAZ 9).
5. Kare başına JPEG kodlama + çizim (`render_ms`) ve Python döngüsü — FAZ 9'da kare süresinin ölçülebilir payı.

FAZ 07-C için öneriler (uygulanmadı; model/karar mantığı değişmedi): `BUFFER=0` veya sınırlı-gecikme politikası
(ölçüm: kuyruk derinliği + lag), NVDEC/donanım çözme, tek süreçte paylaşılan model + kamera başına takip (RAM),
FP16/TensorRT, JPEG kodlamanın seyreltilmesi, stride'ın kaynak düzeyinde (kamera akış FPS'i) uygulanması.

## 11. FAZ 07-B için gerekli koşullar

`PHASE_07B_CUDA_BENCHMARK_PLAN.md`: kullanıcı onayı; `perfbench preflight --profile model --cams N` PASS
(1 kamera ≥ 2.6 GB, 2 ≥ 4.2 GB, 4 ≥ 7.4 GB boş RAM — bu dizüstüde pratikte ayrılmış saha bilgisayarı veya diğer
uygulamaların kullanıcı tarafından kapatılması); `IMGSZ=640` açıkça (kod varsayılanı 960); izole hedef; 10 senaryo
için eşikler FAZ 9 kanıtına dayalı öneri.

## 12. Production kabul engelleri

1. Gerçek CUDA benchmark'ı (S1–S10) yapılmadı — BLOCKED (RAM).
2. Gerçek RTSP kamerayla hiçbir performans/gecikme ölçümü yok — BLOCKED (cihaz).
3. Gerçek çekim→bildirim gecikmesi ölçülmedi (yöntem planlandı).
4. 4/24 saatlik gerçek model soak'ı bu kodla yapılmadı (FAZ 02-B soak eski telemetriyle 17.8 sa PASS).
5. Kabul eşikleri öneridir; İSG/işletme onayı yok.
6. Canlı akışta yük kaynaklı kare düşmesi ölçülemiyor; `BUFFER` politikası kararı verilmedi.
7. Önceki fazlardan açık: üretim DB 0006'da (0007/0008 bekliyor), supervisor üretimde etkin değil, şifreli yedek
   anahtarları, video lisansları.

## 13. Git durumu

Dal `integration/faz-01`, başlangıç `5b6c082`. Değişiklikler bu raporla birlikte TEK commit (SHA: `git log -1 -- docs/productization/PHASE_07A_PERFORMANCE_BASELINE_REPORT.md`); push yok. Ham ölçüm verisi Git dışı (`tools/reliability/output/`).

Değişen/eklenen dosyalar:

| Dosya | Değişiklik |
|---|---|
| `detector/perfstats.py` (yeni) | Bağımlılıksız yüzdelik (en az örnek), sınırlı pencere, kayan hız penceresi |
| `detector/telemetry.py` | `perf` bloğu, instance/origin, pencere FPS, kare muhasebesi, kuyruk, GPU durum kodu, compact +4 alan |
| `detector/detector.py` | Yalnız ölçüm: kuyruk modu, `source_wait_ms`, `decision_ms`, `event_to_outbox_ms`, kuyruk derinliği |
| `detector/outbox.py` | `head()` satırına `created_at`; teslim/persist/ack/kare POST gecikmesi; `latency_stats()` |
| `detector/tests/fake_detector.py` | Profil A `perf` modu (gerçek telemetri + DurableSender, bilinen yük) |
| `detector/tests/test_perf_metrics.py` (yeni), `test_telemetry.py` | 23 yeni test; compact alan sözleşmesi güncellendi |
| `tools/reliability/perfmon.py`, `perfbench.py`, `test_perfmon.py` (yeni) | Toplayıcı, benchmark, 21 test |
| `dashboard/observability.py`, `camhealth.py`, `static/index.html` | Beyaz liste +4 alan; `performance` satırı; "Analiz hızı" |
| `dashboard/tests/test_camera_performance.py` (yeni), `tests/ui/serve_health_fixture.py`, `ui_check_health.mjs` | 13 test + 1 UI kontrolü |
| `docs/productization/PHASE_07A_…`, `PHASE_07B_…` (yeni) | Bu rapor ve plan |

Değişmeyenler: `best.pt`, CONF, ByteTrack eşikleri, PPEMonitor, IncidentTracker, alarm kuralları, kimlik bilgisi
deposu, supervisor yeniden başlatma politikası, migration 0007/0008, snapshot retention, gerçek kamera
yapılandırması, üretim `.env`/outbox/DB/container'lar.
