# FAZ 07-B — Gerçek CUDA benchmark planı

Durum: **PLAN** (çalıştırılmadı). FAZ 07-A'da gerçek model koşusu **BLOCKED** kaldı (kullanılabilir RAM 1.8–1.9 GB;
1 kamera için gereken ≥ 2.6 GB). Bu belge yalnız uygulanabilir test planıdır; hiçbir hedef "sağlandı" sayılmaz.
FAZ 07-B **kullanıcı onayı olmadan başlatılmaz**.

Ölçüm araçları FAZ 07-A'da eklendi ve sahte yükle doğrulandı (bkz. `PHASE_07A_PERFORMANCE_BASELINE_REPORT.md` §8):
`detector/telemetry.py` (`perf` bloğu), `detector/outbox.py` (teslim gecikmesi), `tools/reliability/perfmon.py`
(kaynak toplayıcı), `tools/reliability/perfbench.py` (ön kontrol + profiller).

## 1. Değişmeyecekler (test edilen sürüm)

| Alan | Değer |
|---|---|
| Model | `detector/models/best.pt`, SHA-256 `6886ad2fc301cf992152d4b047307071cac940082ab071175c0ef498fe67ba43` (5 479 954 bayt) |
| Ayarlar | `DEVICE=0`, **`IMGSZ=640` (açıkça verilmeli — kod varsayılanı 960)**, `CONF=0.25`, `TRACKER=bytetrack.yaml`, `VID_STRIDE=2`, `JPEG_QUALITY=80`, `STREAM_WIDTH=960`, `BUFFER=1` |
| Kod | FAZ 07-A commit'i (rapordaki SHA). PPEMonitor / IncidentTracker / alarm kuralları / supervisor politikası DEĞİŞMEZ |
| Yazılım | Python 3.12.6, torch 2.14.1+cu126, Ultralytics 8.4.183, OpenCV 4.10.0.84, NVIDIA sürücü 566.07 |
| Kaynaklar | V1 `16533594_1920_1080_25fps.mp4`, V2 `5434223-hd_1920_1080_24fps.mp4` (izinli yerel stok video; SHA-256 FAZ 07-A B1 sonucunda). 3. ve 4. kamera V1/V2'yi **tekrar kullanır** (bağımsız içerik değildir) |
| Hedef | Yerel sahte ingest (`perfbench` Sink) veya izole `ppe-rel` yığını; **üretim yığını (`ppe-split`) ve üretim outbox'ı asla** |

Her koşu `result.json` içinde `provenance` (git commit, değişmiş izli dosya sayısı, paket sürümleri, model SHA-256,
GPU adı, RAM toplamı, kamera kimlikleri) ve `run_id` taşır. Ölçümler `PPE_PERF_ORIGIN=benchmark` +
`PPE_BENCH_PROFILE=B2-...` ile işaretlenir; dashboard'da "TEST VERİSİ" görünür.

## 2. Ön koşullar (hepsi sağlanmadan başlanmaz)

1. Kullanıcı onayı (GPU benchmark + süre).
2. `python tools/reliability/perfbench.py preflight --profile model --cams N` → **PASS**. Eşik: kullanılabilir RAM ≥
   1024 + 1600 × N MB (FAZ 9: kamera süreci 1.0–1.6 GB RSS; FAZ 02-B: 4 kamerada ~6.4 GB). 1 kamera ≥ 2.6 GB, 2 kamera
   ≥ 4.2 GB, 4 kamera ≥ 7.4 GB. Bu dizüstüde 4 kamera ancak tarayıcı/IDE/başka projeler kapalıyken mümkün olabilir;
   gerçekçi seçenek **ayrılmış saha bilgisayarı**.
3. Disk ≥ 2 GB boş (örnekler + outbox). GPU'da başka iş yok (`nvidia-smi` cihaz belleği taban değeri kaydedilir).
4. Docker/WSL2 VM belleği ve diğer Python süreçleri yalnız **kaydedilir**; hiçbiri durdurulmaz (`career-agent` ve diğer
   projeler dahil).
5. Koşu sırasında `RamGuard` tabanı 1024 MB: altına inilirse koşu ABORTED (sonuç yine yazılır).
6. Laptop prizde, güç planı "En iyi performans", GPU sıcaklığı başlangıçta < 60 °C.

## 3. Koşu çerçevesi (her senaryo)

- Dedektör **supervisor altında** (`supervisor.py run --camera-restart 1`), ayrı `OUTBOX_DIR`, `DETECTOR_ENV_FILE=none`
  + açık ortam değişkenleri (üretim `.env`'i okunmaz), `PPE_CAMERA_LOCK_DIR` geçici klasör.
- Toplayıcı: `perfmon.Collector` kök = supervisor yorumlayıcısı, aralık 2 sn (GPU 10 sn'de bir), çıktı
  `tools/reliability/output/<UTC>_perfB2_<senaryo>/samples.jsonl` (sınırlı, döndürmeli, disk korumalı).
- Isınma: ilk 30 sn (model yükleme + ilk run) analizden çıkarılır; başlangıç süresi ayrıca raporlanır.
- Yüzdelikler: kare başına kayan pencere (son 600 kare); p50 ≥ 5, p95 ≥ 20, p99 ≥ 100 örnek şartı. Pencere
  yüzdeliklerinin medyanı + en kötü değeri raporlanır (kamera başına, süreç örneği başına ayrı).
- Gecikme dili: dosya kaynağında `lag_sec` **ölçülmüş** (dosya zaman çizelgesi); canlı akışta **tahmini** (nominal FPS
  varsayımı). Gerçek çekim zamanı bilinmediği için hiçbir senaryo "uçtan uca alarm gecikmesi" iddia etmez; bileşenler
  ayrı verilir: `source_wait_ms`, `inference_ms`, `bytetrack_ms`, `decision_ms`, `event_to_outbox_ms`,
  `delivery_live_ms` (aynı host saati), dashboard DB yazımı (`/api/ops/metrics`, yalnız izole yığında).

## 4. Senaryolar

Kabul eşikleri **öneridir** ve FAZ 9 CUDA ölçümüne dayanır (`docs/PERFORMANCE_BASELINE.md`, 2026-11-01, aynı dizüstü,
IMGSZ 640, stride 2, 1080p, 120 sn pencere). İşletme/İSG onayı olmadan SLO değildir.

### S1 — Tek kamera taban çizgisi

| Alan | Plan |
|---|---|
| Donanım | RAM ≥ 2.6 GB boş, GPU boş |
| Süre | 10 dk (+30 sn ısınma) |
| Ölçülen | işlenen FPS (pencere), beklenen FPS, lag p50/p95/max, `frame/source_wait/inference/bytetrack/decision/render/submit_ms` p50/p95/p99, başlangıç süresi, worker USS/RSS, ağaç USS–RSS aralığı, GPU %/cihaz belleği/torch rezerve, CPU |
| Kabul | FPS p50 ≥ 12.25 (beklenen 12.5; FAZ 9: 12.42); lag p95 ≤ 0.5 sn (FAZ 9: −0.08); inference p95 ≤ 40 ms (FAZ 9: 32.3); frame p95 ≤ 80 ms (50.1); toplayıcı CPU p95 ≤ %5 |
| Başarısızlık | FPS < %95 beklenen; `lagging` bayrağı > 10 sn sürekli; ABORTED; çıkış kodu ≠ 0 |
| Veri | `samples.jsonl`, `result.json`, supervisor `events.jsonl` (kopya), health/status son durumu |
| Geri dönüş | `supervisor.py stop`; geçici klasör silinir; üretimde değişiklik yok |

### S2 — İki kamera

| Alan | Plan |
|---|---|
| Donanım | RAM ≥ 4.2 GB boş |
| Süre | 10 dk |
| Ölçülen | S1 + kameralar arası adalet (FPS farkı), GPU paylaşımı etkisi (inference p50 artışı) |
| Kabul | Her kamera FPS p50 ≥ 0.98 × beklenen; lag p95 ≤ 0.5 sn; inference p95 ≤ 45 ms (FAZ 9: 29.5–30.9) |
| Başarısızlık | Herhangi bir kamerada FPS < %95 beklenen veya lag eğimi > 0.1 sn/dk |
| Veri / geri dönüş | S1 ile aynı |

### S3 — Dört kamera

| Alan | Plan |
|---|---|
| Donanım | RAM ≥ 7.4 GB boş (bu dizüstüde pratikte yalnız her şey kapalıyken; tercihen saha bilgisayarı) |
| Süre | 15 dk |
| Ölçülen | S2 + sistem CPU p95, sayfa dosyası kullanımı, ağaç USS toplamı |
| Kabul | Her kamera FPS p50 ≥ 0.97 × beklenen; lag p95 ≤ 1.0 sn; inference p95 ≤ 60 ms (FAZ 9: 41.2–44.6); sistem CPU p95 ≤ %85 (FAZ 9: 64); kullanılabilir RAM hiç < 1 GB değil |
| Başarısızlık | RamGuard tetiklenmesi; FPS < %95; sayfalama nedeniyle `frame_ms` p99 > 500 ms |

### S4 — Kamera (işçi) yeniden başlatma

| Alan | Plan |
|---|---|
| Kurulum | 2 kamera; `PPE_CAMERA_RESTART=1` (supervisor `--camera-restart 1`); 5. dakikada cam1 işçisi PID'i ile `taskkill /F` (yalnız bu koşunun işçisi; PID `perfmon` ağacından) |
| Süre | 10 dk |
| Ölçülen | cam1 kesinti süresi (son kare → yeni süreçte ilk kare; `last_frame_at` + yeni `instance_id`), model yeniden yükleme süresi, cam2 FPS'i olay boyunca, VRAM (eski süreç belleği serbest bırakıldı mı), outbox replay |
| Kabul | cam1 ≤ 30 sn içinde yeniden kare işler; cam2 FPS p50 olay penceresinde ≥ 0.95 × beklenen ve `instance_id` değişmez; cihaz belleği olay sonrası ±50 MB içinde tabana döner; eksik olay 0 |
| Başarısızlık | Devre kesici açılması, cam2 yeniden başlaması, VRAM artışının kalıcı olması |

### S5 — Supervisor / dedektör yeniden başlatma

| Alan | Plan |
|---|---|
| Kurulum | 2 kamera; (a) dedektör ana süreci zorla sonlandırılır → supervisor yeniden başlatır; (b) supervisor yorumlayıcısı sonlandırılır → Job Object ağacı kapatır → supervisor elle yeniden başlatılır |
| Ölçülen | Tüm kameralarda ilk kareye dönüş süresi, artık süreç sayısı (`leftover_processes`), VRAM tabana dönüş, eski/yeni `instance_id` ayrımı (sayaçlar birleşmemeli), outbox replay süresi ve tekrarları |
| Kabul | (a) ≤ 60 sn içinde tüm kameralar işliyor (FAZ 02-B soak: arızadan toparlanma ≤ 92 sn); (b) artık süreç 0, VRAM ≤ 10 sn içinde tabana döner; eksik olay 0 |

### S6 — GPU VRAM serbest bırakma

| Alan | Plan |
|---|---|
| Kurulum | 1 → 2 → 0 kamera; her geçişte 60 sn bekle; ardından `supervisor.py stop` |
| Ölçülen | `nvidia-smi` cihaz belleği (cihaz geneli), her işçide `torch_reserved_mb` (süreç içi), durdurma sonrası 10/30/60 sn değerleri |
| Kabul | Kamera başına ~215 MB (FAZ 9) ± %30; durdurmadan sonra ≤ 10 sn içinde başlangıç tabanı ± 50 MB |
| Not | WDDM altında süreç başına VRAM `nvidia-smi --query-compute-apps` ile genellikle `[N/A]`; bu durumda yalnız cihaz geneli + torch rezerve raporlanır (karıştırılmaz) |

### S7 — Uzun süreli kaynak tüketimi

| Alan | Plan |
|---|---|
| Süre | 4 saat (24 saat yalnız kullanıcı ayrıca isterse; FAZ 02-B soak düzeni) |
| Kurulum | 2 kamera (RAM uygunsa 3), dosya döngüsü (`LOOP=1`) |
| Ölçülen | ağaç USS (alt sınır) ve RSS (üst sınır) eğimi, worker başına USS eğimi, tanıtıcı/thread eğimi, VRAM eğimi, lag eğimi, outbox WAL, örnek dosyası boyutu (döndürme), toplayıcı RSS |
| Kabul | worker USS eğimi ≤ 20 MB/sa (ilk saatten sonra); tanıtıcı eğimi ≈ 0 (≤ 10/sa); VRAM eğimi ≤ 10 MB/sa; lag eğimi ≤ 0.05 sn/sa; toplayıcı RSS < 100 MB ve sabit |
| Not | Eğim yalnız ≥ 10 dk pencerede hesaplanır; Windows'un çalışma kümesini kırpması RSS'i düşürebilir — karar USS ile verilir |

### S8 — Kamera başına FPS

S1–S3 ve S7 verisinden: pencere FPS p50 / p05, beklenen FPS (kaynak FPS / stride), `input_consumed_est`, stride ile
atlanan kare sayısı ve "yük kaynaklı düşme" alanı (dosyada 0 — tasarım gereği; canlı akışta **ölçülemez**, rapor böyle
yazar). Kabul: S1–S3'teki FPS eşikleri; p05 ≥ 0.8 × beklenen (run başlangıçları hariç).

### S9 — P95/P99 gecikme

| Bileşen | Öneri (≤ 4 kamera) | Dayanak |
|---|---|---|
| `inference_ms` p99 | ≤ 100 ms | FAZ 9 p99 max 34–71 ms |
| `frame_ms` p99 | ≤ 250 ms | FAZ 9 soak p99 max 98–145 ms |
| `event_to_outbox_ms` p95 | ≤ 30 ms | FAZ 07-A: SQLite yazımı p50 ~1.4 ms (sahte yük) |
| `delivery_live_ms` p95 (sağlıklı dashboard) | ≤ 500 ms | FAZ 9 DB olay yazımı p95 14–65 ms, kare ingest p95 ≤ 33 ms |

p99 için ≥ 100 örnek şartı; olay örnekleri az olduğundan `event_to_outbox_ms` / `delivery_*` için p99 genellikle
"yetersiz örnek" olur — bu bir başarısızlık değildir, raporda böyle yazılır.

### S10 — Outbox olay bütünlüğü

Her senaryoda: sahte ingest'e (veya izole DB'ye) ulaşan benzersiz `event_id` kümesi = dedektörün outbox'a yazdığı
küme. Kabul: eksik 0, ölü 0, karantina 0; tekrar (en az bir kez teslim) serbest ama DB'de tekil. S4/S5'te replay
(`delivery_replay_ms`) ayrı raporlanır.

## 5. Profil C — Gerçek RTSP (ayrı onay + cihaz gerekir)

YouTube/HTTP akışı RTSP kamera yerine geçmez. Plan (cihaz sağlandığında):

| Etki | Ölçüm |
|---|---|
| Kaynak | Kamera modeli, firmware, çözünürlük, FPS, GOP, H.264/H.265, bit hızı (kameranın web arayüzünden; kimlik bilgisi Credential Manager'da, FAZ 06-D) |
| Ağ | `ping` RTT p50/p95 ve kayıp % (5 dk), kablolu vs Wi-Fi; TCP/UDP taşıma |
| Kod çözme | `perfbench decode` benzeri yalnız-çözme koşusu RTSP için (FAZ 07-B'de eklenecek); H.265 CPU maliyeti |
| Gecikme | Ekranda milisaniyeli saat gösteren bir monitörü kameraya çekip kare zaman damgasıyla karşılaştırma (yalnız bu yöntemle **gerçek** çekim→işleme gecikmesi ölçülür); aksi hâlde "tahmini" |
| Kopma | Kamera güç/ağ kesme → `reconnect_attempts`, `source_lost`, kesinti süresi, supervisor etiketi |
| `BUFFER` | `BUFFER=1` (varsayılan; kare düşmez, gecikme birikir) ve `BUFFER=0` (yalnız son kare; gecikme sınırlı, kare düşer) karşılaştırması — kuyruk derinliği `perf.queue.depth` |
| Uzun süre | 4 saat; lag eğimi, yeniden bağlanma sayısı |

## 6. Rapor ve geri dönüş

- Sonuç: `docs/productization/PHASE_07B_CUDA_BENCHMARK_REPORT.md` (her senaryo PASS / FAIL / BLOCKED / NOT_RUN).
- Ham veri Git dışı (`tools/reliability/output/`). Üretim `.env`, outbox, DB ve görüntüler değişmez.
- Geri dönüş: koşular yalnız geçici klasör ve izole hedef kullanır; `supervisor.py stop` + klasör silme yeterlidir.
- Model optimizasyonu (TensorRT/FP16/IMGSZ/batch, `BUFFER=0` kararı) yalnız FAZ 07-C önerisi olarak yazılır.
