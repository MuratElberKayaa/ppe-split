# FAZ 07-B — Gerçek CUDA ve kamera kapasitesi doğrulaması

Durum: **07-B.1 tek kamera OFFLINE CUDA = PASS** (§6c), **07-B.2 işçi GPU kurtarma = PASS** (§6d), **S5 ana süreç + supervisor çökmesi = PASS** (§6e), 2026-12-07; **S2 iki kamera = PASS** (§6f), **S7 4 saat iki kamera uzun koşu = PASS** (§6g), **S9/S10 analizi** (§6h), **S9 kesin ölçüm = PASS** (§6j, tüm koşu histogramı), **S4/S5 replay = PASS** (§6i: V2 + dashboard kesintisi; S10 PASS), 2026-12-08. İlk ön kontrol (2026-11-23) RAM nedeniyle BLOCKED idi. S3 (dört kamera) ve FIFO/fresh karşılaştırması **NOT_RUN**: kullanıcı onayı
ve kaynak koşulu bekleniyor. §6c–§6e gerçek model (best.pt, RTX 3050) sonuçlarıdır; hiçbir senaryo sahte yük ile tamamlanmış gösterilmemiştir.

Tarih: 2026-11-23 · Worktree `C:\Users\PC\Desktop\ppe-split-integration` · Dal `integration/faz-01` · HEAD `22fb4aa`
(çalışma ağacı temiz; `benim/integration/faz-01`'den 12 commit ileride, push yok). Ana worktree WIP (8 dashboard
dosyası + `docs/productization/`) dokunulmadı.

## 1. Donanım envanteri

| Bileşen | Değer |
|---|---|
| CPU | AMD Ryzen 7 6800HS — 8 çekirdek / 16 iş parçacığı |
| RAM | 15.26 GB fiziksel (tek 16 GB DIMM, 4800 MHz) · commit limiti 47.0 GB (sayfa dosyası dahil) |
| GPU | NVIDIA GeForce RTX 3050 Laptop GPU, **4096 MiB**, compute capability 8.6, WDDM, sürücü 566.07 (CUDA 12.7) |
| Disk | C: 79.1 GB boş (372.3 GB kullanılmış) |
| Güç | Prizde (PowerOnline=True), plan "Performance", AC uyku/hazırda bekletme/ekran kapanma = asla |
| Windows | Bekleyen güncelleme yeniden başlatması yok (WU ve CBS anahtarları yok); `wuauserv` durdurulmuş |

## 2. Yazılım ve sabit girdiler

| Alan | Değer |
|---|---|
| Yorumlayıcı | `C:\Users\PC\Desktop\ppe-split-main\detector\.venv` — Python 3.12.6 (izole venv, sistem site-packages kapalı) |
| Paketler | torch 2.14.1+cu126, torchvision 0.29.1+cu126, ultralytics 8.4.183, opencv-python 4.10.0.84, numpy 2.5.4, psutil 7.2.2, lap 0.5.13, nvidia-ml-py 13.615.71 — plan §1 ile aynı |
| Model | `detector/models/best.pt` SHA-256 `6886ad2fc301cf992152d4b047307071cac940082ab071175c0ef498fe67ba43` — plan ve 07-A raporuyla **eşleşiyor** |
| V1 | `detector/videos/16533594_1920_1080_25fps.mp4` SHA-256 `6dd2ad33bf1fde977ad1c13ad2900739e81e5d213f1d1e2f89b9f9854066fd64` (9 771 120 bayt) — 07-A ile eşleşiyor |
| V2 | `detector/videos/5434223-hd_1920_1080_24fps.mp4` SHA-256 `df2f645caad8d90eee93ad1c5b012de4394981e5eeabd92e37bfc16101ea2fa4` (18 041 361 bayt) — 07-A ile eşleşiyor |

### Yapılandırma uyarısı

Kod varsayılanları `IMGSZ=960`, `VID_STRIDE=1`, `STREAM_WIDTH=960` (`detector/detector.py:68-74`). Her gerçek koşu
**`IMGSZ=640` ve `VID_STRIDE=2`'yi açıkça** vermelidir; vermeyen koşu 640 testi olarak raporlanmaz. FAZ 9
(`docs/PERFORMANCE_BASELINE.md`) `STREAM_WIDTH=640` ile ölçüldü, plan ise 960 yazıyor: FAZ 9 ile doğrudan karşılaştırma
için ilk profil `STREAM_WIDTH=640` kullanmalı; 960 ayrı bir profil olarak etiketlenir (yayın JPEG kodlaması CPU maliyeti
farklıdır).

## 3. Kaynak yeterliliği (07-B.0)

### 3.1 perfbench ön kontrolü (fail-closed, `perfbench.py preflight --profile model`)

| Profil | Gereken RAM (1024 + 1600×N) | Kullanılabilir | Disk (≥ 2048 MB) | Karar |
|---|---|---|---|---|
| 1 kamera | 2624 MB | 1828 MB | 81 034 MB ✓ | **BLOCKED** |
| 2 kamera | 4224 MB | 1830 MB | ✓ | **BLOCKED** |
| 4 kamera | 7424 MB | 1831 MB | ✓ | **BLOCKED** |

Çıkış kodu 3 (BLOCKED). GPU durumu `ok`, cihaz belleği 0 MiB kullanımda, GPU'da çalışan süreç yok, 51 °C (< 60 °C ✓).

### 3.2 Minimal CUDA/PyTorch uyumluluk probu (model YÜKLENMEDİ)

Korumalı prob: başlangıç için ≥ 1500 MB şartı, 1024 MB tabanında anında çıkış. Yalnız `import torch`, CUDA bağlamı,
1024×1024 matris çarpımı ve 1×3×640×640 FP16 tensör.

| Ölçüm | Değer |
|---|---|
| Sonuç | **PASS** — `cuda_available=True`, torch CUDA derlemesi 12.6 ≤ sürücü CUDA 12.7, cuDNN 9.1.0.2, matmul ve FP16 doğru |
| `import torch` | 5.49 sn, RSS 497 MB |
| CUDA bağlamı | 0.53 sn; RSS 789 MB, **özel bellek tepe 1711 MB**; torch rezerve 42 MB; cihaz boş belleği 3303 / 4096 MiB |
| Sistem RAM | kullanılabilir 1970 → **en düşük 1089 MB** (tabana 65 MB kaldı) |
| Süreç çıkışından sonra | `nvidia-smi` cihaz belleği 0 MiB (bağlam serbest bırakıldı) |

**Yorum:** Modelsiz CUDA bağlamı tek başına ~880 MB kullanılabilir RAM tüketti. FAZ 9'a göre gerçek kamera süreci
1.0–1.6 GB RSS (model + kod çözme + ByteTrack + yayın kodlama). Şu anki durumda tek kamera bile RamGuard tabanını
(1024 MB) aşar → koşu ABORTED olur. Taban gevşetilmedi; gerçek model başlatılmadı.

### 3.3 Bellek tüketicileri (yalnız gözlem — hiçbiri durdurulmadı)

| Grup | Süreç | Çalışma kümesi |
|---|---|---|
| Chrome | 26 | ~2.96 GB |
| VS Code | 37 | ~2.14 GB |
| Claude | 11 | ~1.37 GB |
| WSL2 VM (`vmmemWSL`, Docker Desktop) | 1 | 1.23 GB çalışma kümesi / **7.8 GB özel** |
| Docker Desktop arka uç | 6 | ~0.6 GB |
| Diğer (svchost, Defender, Explorer, …) | — | ~1.5 GB |

Çalışan container'lar (başka proje, dokunulmadı): `career-agent-postgres-test`, `career-agent-n8n-test`,
`career-agent-n8n`, `career-agent-postgres`. Üretim PPE yığını (`ppe-split`) çalışmıyor. Çalışan PPE/Python dedektör
süreci yok.

## 4. Önceki gerçek CUDA kanıtları ve koşul karşılaştırması

| Kaynak | Koşullar | Bulgu | 07-B ile eşdeğer mi? |
|---|---|---|---|
| FAZ 9 (`docs/PERFORMANCE_BASELINE.md`, 2026-11-01) | aynı dizüstü, YOLO26n `best.pt`, IMGSZ 640, CONF 0.25, ByteTrack, **STREAM_WIDTH 640**, stride 2, V1/V2 1080p, 120 sn pencere, tam dashboard yığını | 1 kamera FPS p50 12.42, çıkarım p95 32.3 ms; ≤ 5 kamera lag p95 ≤ 0; kamera başına VRAM ~215 MB; RSS 1.0–1.6 GB/süreç | Kısmen: telemetri `perf` bloğu, fresh politika, 07-A.2 zamanlama kodu o zaman yoktu |
| FAZ 02-B soak (`tools/reliability/output/20261119T171818Z_soak24h`, commit `e6d6ce3`) | 4 kamera, stride 2, 17.8 sa (operatör erken durdurdu), arıza enjeksiyonu her 40 dk | dedektör RSS p50 3.6 GB / max 6.5 GB; CPU p50 ~%331 | Hayır: farklı commit, kapasite değil dayanıklılık testi |

Not: Bu soak'ın `result.json`'u yazılmadı (`result.recovered.json` var); başka bir oturumdan kalan bir arka plan
bekleme döngüsü hâlâ bu dosyayı bekliyor (yalnız `sleep`, kaynak tüketimi yok).

## 5. Uygulanabilirlik değerlendirmesi

- **perfbench `model` profili koşu yapmaz:** FAZ 07-A'da yalnız ön kontrol + komut planı olarak yazıldı
  (`tools/reliability/perfbench.py:523`). 07-B.1 için gerçek koşu yolunun (supervisor altında gerçek dedektör, ayrı
  `OUTBOX_DIR`, `DETECTOR_ENV_FILE=none`, açık `IMGSZ=640`, perfmon toplayıcı, RamGuard, yerel sahte ingest) eklenmesi
  gerekir → kaynak kod değişikliği; testleriyle birlikte tek commit.
- **GPU sınır değil:** 4 GB VRAM; FAZ 9'a göre 4 kamera ~0.9–1.0 GB cihaz belleği.
- **RAM sınır:** 1 kamera için ≥ 2.6 GB (öneri: prob sonucuna göre ≥ 3.0 GB) kullanılabilir RAM gerekir. 2 kamera
  4.2 GB, 4 kamera 7.4 GB — bu dizüstüde 4 kamera pratikte ancak tarayıcı/IDE ve WSL2/Docker kapalıyken mümkün; tercih
  ayrılmış saha bilgisayarı.

## 6. Önerilen ilk gerçek profil (onay bekliyor — çalıştırılmadı)

| Alan | Değer |
|---|---|
| Etiket | **OFFLINE CUDA BENCHMARK** — S1 tek kamera (gerçek RTSP değildir) |
| Kaynak | V1 dosyası, gerçek zaman hızında, `LOOP=1` |
| Ayarlar | `DEVICE=0`, `IMGSZ=640`, `CONF=0.25`, `TRACKER=bytetrack.yaml`, `VID_STRIDE=2`, `STREAM_WIDTH=640`, `LIVE_FRAME_POLICY=fifo` (varsayılan) |
| Süre | 30 sn ısınma + 10 dk |
| İzolasyon | supervisor `run --camera-restart 1` (yalnız test süreci, test kilidi klasörü); ayrı geçici `OUTBOX_DIR`; `DETECTOR_ENV_FILE=none`; yerel sahte ingest (`perfbench` Sink); üretim `.env`, outbox, DB, dashboard'a dokunulmaz; ana PostgreSQL'e bağlantı yok |
| Durdurma | kullanılabilir RAM < 1024 MB → ABORTED; GPU cihaz belleği > 3600 MiB; disk koruması; çökme fırtınası (devre kesici); beklenmeyen DB bağlantısı; kullanıcı talebi. Otomatik tekrar deneme yok |

## 6a. Yeniden kontrol — 2026-12-07

HEAD hâlâ `22fb4aa`, çalışma ağacında yalnız bu rapor (izlenmeyen). `best.pt` SHA-256 değişmedi. Ön kontrol yine
**BLOCKED**: kullanılabilir RAM **898 MB** (gereken 2624 MB); "Memory Compression" 2.8 GB → sistem bellek baskısında.
GPU cihaz belleği 670 MiB kullanımda (Steam, NVIDIA Share, masaüstü kabuğu, VS Code, Docker Desktop — yalnız gözlendi),
50 °C. Disk 104 GB boş. Gerçek model başlatılmadı.

## 6b. Gerçek koşu aracı hazırlandı (model yüklenmeden doğrulandı) — 2026-12-07

Kullanıcı kararı: seçenek 2 ("2 ile devam et"). `perfbench.py model` artık gerçek koşuyu yapabilir; **varsayılanı
değişmedi** (yalnız ön kontrol + plan, çıkış 3). Gerçek koşu yalnız `--execute` + ön kontrol PASS ile başlar.

| Konu | Uygulama |
|---|---|
| Komut | `python tools/reliability/perfbench.py model --cams 1 --seconds 630 --execute` (kameralar yalnız 1/2/4) |
| Etiket | `OFFLINE CUDA BENCHMARK`; `PPE_PERF_ORIGIN=benchmark`, `PPE_BENCH_PROFILE=B2-offline-cuda-<N>cam-imgsz640` |
| Ayarlar (açık) | `IMGSZ=640`, `VID_STRIDE=2`, `STREAM_WIDTH=640`, `DEVICE=0`, `CONF=0.25`, ByteTrack, `BUFFER=1`, `LIVE_FRAME_POLICY=fifo` |
| Yalıtım | `DETECTOR_ENV_FILE=none`; ortamdan kamera/kimlik/DB/dashboard anahtarları silinir (`VIDEO_SOURCE(S)`, `SOURCE_*`, `YOUTUBE_*`, `CAMERA_CRED_*`, `CAMERA_CONFIG_FILE`, `STORE_CREDENTIAL_CAMERAS`, `DATABASE_URL`, `PG*`, `INGEST_TOKEN`, `DASHBOARD_URL`, `LIVE_*`); kaynaklar yalnız yerel V1/V2; hedef yalnız 127.0.0.1 sahte ingest; geçici outbox + kamera kilidi; `assert_env_isolated` |
| Korumalar | RamGuard (1024 MB) → ABORTED; supervisor `--min-available-mb 1024`; GpuGuard cihaz belleği > 3600 MiB → ABORTED; supervisor beklenmedik çıkışı → FAIL; Ctrl+C → kontrollü durdurma; otomatik tekrar yok |
| Ölçülen | perfmon örnekleri (FPS, gecikme bileşenleri, RSS/USS, CPU, GPU); durdurmadan 10/30 sn sonra cihaz belleği; artık süreç sayısı; outbox durum denetimi (bekleyen/ölü/karantina) + sahte ingest'e ulaşmayan olay sayısı |
| Testler | `tools/reliability/test_perfbench_model.py` (9): ortam temizliği, kaynak seçimi, BLOCKED/--execute kapıları (süreç başlatılmaz), CLI varsayılanları, GpuGuard, outbox denetimi, gerçek supervisor + sahte dedektörle uçtan uca (alt sürece kimlik anahtarı geçmez, artık süreç 0, eksik olay 0) |
| Regresyon | tools 69 geçti / 1 atlandı; detector 782 geçti; secret audit PASS |
| Sınır | Gerçek modelle hiç çalıştırılmadı; ölçüm doğruluğu gerçek CUDA koşusunda ayrıca gözden geçirilecek |

## 6c. 07-B.1 — Tek kamera OFFLINE CUDA BENCHMARK (2026-12-07, gerçek model)

Kullanıcı RAM'i boşalttı ve "başlat" dedi. Ön kontrol PASS (kullanılabilir 3609 MB ≥ 2624; GPU 620 MiB, 46 °C).
Komut `perfbench.py model --cams 1 --seconds 630 --execute`; çıktı
`tools/reliability/output/20261207T172426Z_perfB2_model_1cam/` (Git dışı). Kaynak V1 (dosya, gerçek zaman hızı,
döngü) — **gerçek RTSP değildir**. Ayarlar: IMGSZ 640, stride 2, STREAM_WIDTH 640, CONF 0.25, ByteTrack, fifo, CUDA:0.

**Karar: PASS (yeniden puanlama ile).** Koşu `result.json`'da FAIL yazdı: tek başarısız kontrol `cam1_fps_p50 = null`
idi — **araç hatası** (kontrol özet alanını yanlış yoldan okuyordu; ölçüm vardı: 12.56). Kontrol düzeltildi, test
güçlendirildi, AYNI ölçüm verisi yeniden puanlandı (`result.rechecked.json`; orijinal dosya değiştirilmedi). Model
yeniden çalıştırılmadı.

| Ölçüm (30 sn ısınma sonrası, 604.5 sn pencere, 302 örnek) | Değer | Plan kabulü | FAZ 9 |
|---|---|---|---|
| İşlenen FPS p50 (p05 / max) | **12.56** (12.42 / 32.3*) — beklenen 12.5 | ≥ 12.25 ✓ | 12.42 |
| İşlenen kare | 7699 (kaynak 15 398; stride ile atlanan 7699; yük kaynaklı düşme 0, kod çözme hatası 0) | — | — |
| Lag p50 / p95 / max (dosya zaman çizelgesi) | −0.081 / −0.060 / −0.036 sn; eğim +0.06 sn/sa | p95 ≤ 0.5 ✓ | −0.08 |
| `inference_ms` p50 / p95 / p99 / max | 16.9 / **33.5** / 39.0 / 45.2 | p95 ≤ 40 ✓, p99 ≤ 100 ✓ | p95 32.3 |
| `frame_ms` p50 / p95 / p99 / max | 31.5 / **50.8** / 59.9 / 107.9 | p95 ≤ 80 ✓, p99 ≤ 250 ✓ | p95 50.1 |
| Diğer bileşenler p95 (ms) | kaynak bekleme 2.0, ön işleme 5.1, son işleme 3.7, ByteTrack 1.2, karar 0.09, çizim 4.3, gönderim 0.10 | — | — |
| Kamera işçisi RSS p50 / max | 1356 / 1468 MB (USS p50 977 MB) | — | 1.0–1.6 GB |
| Dedektör ana süreç RSS | ~504–520 MB; supervisor 28 MB | — | — |
| Ağaç toplamı RSS / USS / commit (max) | 2025 / 1575 / 3439 MB | — | — |
| Sistem kullanılabilir RAM min / p50 | 1714 / 2742 MB (RamGuard en düşük 1679 MB; taban 1024) | > 1024 ✓ | — |
| CPU (sistem) p50 / p95 | %13.4 / %22.1; dedektör ağacı p50 %71 (~0.7 çekirdek) | — | — |
| GPU kullanım p50 / p95 / max | %26 / %43 / %52; sıcaklık max 50 °C | — | — |
| GPU cihaz belleği | önce 752 → çalışırken max 1007 MiB (**+255 MiB**, cihaz geneli) → durdurmadan 10 sn ve 30 sn sonra 740 MiB | ≤ 3600 ✓; tabana dönüş ✓ | ~215 MB/kamera |
| Toplayıcı yükü | CPU p50 %7, RSS 65 MB | CPU p95 ≤ %5 ✗ (p95 %9.3) | — |
| Süreç temizliği | durdurma sonrası artık süreç **0** | ✓ | — |
| Outbox / teslim | 42 rapor teslim; bekleyen/ölü/karantina 0; sahte ingest geçersiz gövde 0; kare gönderimi 7698 | ✓ | — |
| Teslim gecikmesi (rapor) `delivery_live_ms` p50 / p95 | 3.0 / 13.3 ms (n=42; p99 yetersiz örnek) | p95 ≤ 500 ✓ | — |

\* FPS max 32.3: video döngüsündeki run başlangıcı (tek pencere); p05 12.42 sabit akışı gösterir.

Notlar ve sınırlar:
- **Olay (incident) üretilmedi:** 10 dakikada V1'de olay yok → `event_to_outbox_ms` n=0, olay teslim bütünlüğü bu
  koşuda **NOT_TESTED** (yalnız rapor teslimi doğrulandı). `unevaluated_persons` bayrağı görüldü (kapsam bilgisi).
- **Model yükleme ve ilk çıkarım süresi ayrı ölçülmedi** (ısınma penceresinde kaldı; araç bunu henüz ayrı alan olarak
  kaydetmiyor) → NOT_MEASURED.
- Toplayıcı CPU p95 %9.3, plan önerisi %5'in üstünde (2 sn aralık, GPU sorgusu dahil); ölçümü bozmadı ama raporlanır.
- GPU belleği cihaz genelidir (WDDM); başka uygulamaların (Steam, tarayıcı vb.) payı tabanda (752 MiB) vardır.

## 6d. 07-B.2 — Supervisor ile gerçek CUDA işçi kurtarma (2026-12-07, gerçek model)

Araç: `perfbench.py model --scenario worker_restart` eklendi (bu koşunun supervisor ağacında olduğu `parents()` ile
doğrulanan kamera işçisi `kill` ile sonlandırılır; GPU cihaz belleği 1 sn aralıkla izlenir). Testler: değerlendirme
birim testi (bırakma/büyüme/tüm dedektörün yeniden başlaması/ölçülemeyen değer) + gerçek supervisor ve sahte dedektörle
uçtan uca. Komut: `model --cams 1 --seconds 330 --scenario worker_restart --kill-at 120 --execute` (ön kontrol PASS,
4065 MB). Çıktı `tools/reliability/output/20261207T180838Z_perfB2_model_worker_restart_1cam/`. **Karar: PASS.**

| Ölçüm | Değer | Kabul |
|---|---|---|
| Öldürülen işçi | PID 31356 (sahiplik doğrulandı), süreç çıkışı doğrulandı | ✓ |
| Yeni işçi süreci görünme süresi | **12.3 sn** (PID 2884) | ≤ 30 sn ✓ |
| Dedektör ana süreci | öncesi = sonrası (27172, 35988) — yalnız kamera işçisi yeniden başladı | ✓ |
| GPU cihaz belleği | çalışma tabanı 774 → işçi çalışırken 998 MiB → öldürmeden ~2 sn sonra **776 MiB** (≤ taban + 50) | serbest bırakıldı ✓ |
| Model yeniden yükleme | cihaz belleği öldürmeden ~27 sn sonra artmaya başladı (871 → 929 → 951 → ~994 MiB) | — |
| Yeniden başlatma sonrası | en yüksek 993.6 MiB (öldürme öncesi 998.3) | büyüme yok ✓ (±50) |
| Süreç örnekleri | 2 ayrı seri (`instances`=2), sayaçlar birleşmedi; FPS p50 12.60 / 12.60; inference p95 34.0 / 35.0 ms; işçi RSS max 1461 / 1463 MB | ✓ |
| Normal kapanış | durdurmadan 10 sn ve 30 sn sonra GPU 776 / 775 MiB; artık süreç 0; kapanışta yeniden başlatma yok | ✓ |
| Outbox | 19 rapor teslim, bekleyen/ölü/karantina 0 | ✓ |
| Sistem RAM en düşük | 2578 MB | > 1024 ✓ |

Sınırlar: GPU bırakma kanıtı süreç çıkışı + NVIDIA cihaz geneli ölçüm birlikte (Python referansı / `empty_cache`
kullanılmadı). Yeniden başlatma sonrası **ilk işlenen karenin** zamanı ayrı ölçülmedi (yeni süreç 12.3 sn, model
yüklemesi ~27 sn'de başlıyor; ilk kare ≈ 30–40 sn, tahmin). Bu koşuda olay üretilmedi → olay replay/tekrar NOT_TESTED.
Dedektör ana sürecinin ve supervisor'ın çökmesi (plan S5) bu koşuda yok → NOT_RUN.

## 6e. S5 — Dedektör ana süreci ve supervisor çökmesi (2026-12-07, gerçek model)

Araç: `--scenario detector_crash` (supervisor ağacındaki en derin `detector.py` yorumlayıcısı öldürülür; supervisor
kendisi yeniden başlatır) ve `--scenario supervisor_restart` (bu koşunun supervisor yorumlayıcısı öldürülür; Job
Object'in ağacı kapattığı 10 sn içinde doğrulanır; ardından test supervisor'ı elle yeniden başlatır, toplayıcı yeni
köke bağlanır). Her ikisi 1 kamera, 330 sn, 120. sn'de; kendi ön kontrolleri PASS. Çıktılar
`…/20261207T183143Z_perfB2_model_detector_crash_1cam/` ve `…/20261207T183756Z_perfB2_model_supervisor_restart_1cam/`.
**Karar: ikisi de PASS.**

| Ölçüm | (a) dedektör ana süreci | (b) supervisor |
|---|---|---|
| Öldürülen (sahiplik doğrulandı) | `detector_main` PID 3664 | supervisor PID 24380 |
| Eski ağaç 10 sn içinde kapandı | 3 eski süreç → 0 canlı ✓ | 4 eski süreç (supervisor, 2 ana, işçi) → 0 canlı ✓ (Job Object) |
| Yeni kamera işçisi görünme süresi | **10.2 sn** (≤ 60 ✓) | **5.2 sn** (yeni supervisor başlatıldıktan sonra; ≤ 60 ✓) |
| Supervisor | değişmedi (19292) ✓ | yeni (8464) ✓ |
| Dedektör ana süreci | yenilendi (3664/31720 → 31164/37160) ✓ | yenilendi ✓ |
| GPU cihaz belleği öldürme öncesi → 10 sn içinde | 1018.5 → **809 MiB** ✓ | 1019 → **808 MiB** (koşu tabanı 808) ✓ |
| Model yeniden yükleme | ~17 sn sonra artış (905 → 985 MiB) | ~10 sn sonra artış (906 → 986 MiB) |
| Yeniden başlatmadan 60+ sn sonra en yüksek | 1033 MiB (öncesi 1018.5; ±50 içinde ✓) | 1033 MiB (öncesi 1019; ±50 içinde ✓) |
| Kapanış sonrası 10 / 30 sn GPU | 809 / 808 MiB | 809 / 808 MiB |
| FPS p50 / inference p95 / frame p95 | 12.62 / 35.5 / 61.1 ms | 12.65 / 28.9 / 50.3 ms |
| Süreç örnekleri (`instances`) | 3 seri (ayrı, birleşmedi) | 3 seri |
| Artık süreç / outbox | 0 / 17 rapor teslim, bekleyen-ölü 0 | 0 / 18 rapor teslim, bekleyen-ölü 0 |
| Sistem RAM en düşük | 1813 MB | 3550 MB |

Gözlem: yeniden yüklemeden sonra cihaz belleği 60 sn boyunca küçük adımlarla arttı (~985 → 1011 MiB). Kabul sınırı
içinde ve tek kamera taban koşusundaki kararlı düzeye (~1003–1007 MiB) denk; CUDA önbellek ısınması ile uyumlu. Kalıcı
sızıntı yargısı için uzun süreli koşu (plan S7) gerekir — sonradan koşuldu: §6g, PASS.
(a) koşusunda başlangıç tabanı 940 MiB'ti (başka bir uygulamanın geçici GPU kullanımı); öldürme sonrası 809 MiB'e
indi — dedektör belleğinin tamamı serbest kaldı.

Süreç notu (dürüstlük): bu senaryoların testleri yazılırken bir düzenleme hatası `test_execute_path_end_to_end` testinde
`--entry` satırını yorum içine aldı; test üç kez ~16 sn **gerçek dedektörü** sahte ön kontrolle (RAM tabanı etkisiz)
çalıştırdı. Yalıtım geçerliydi (yerel video, yerel sahte ingest, geçici klasörler, temizlenmiş ortam); artık süreç
kalmadı. Önlem: test dosyasına, `--entry` olmadan `supervisor.py run` başlatan her testi düşüren otomatik koruma
eklendi.

## 6f. S2 — İki kamera OFFLINE CUDA (2026-12-08, gerçek model)

Kullanıcı Docker Desktop/WSL2 ve Steam'i kapatıp "başlat" dedi. Komut `perfbench.py model --cams 2 --seconds 630
--execute`, yorumlayıcı dedektör venv'i (`ppe-split-main\detector\.venv`, torch 2.14.1+cu126). Ön kontrol PASS
(kullanılabilir 6667 MB ≥ 4224). Kaynaklar V1 (cam1, 25 fps) + V2 (cam2, 23.98 fps), dosya, gerçek zaman hızı; IMGSZ 640,
stride 2. Çıktı `tools/reliability/output/20261207T215547Z_perfB2_model_steady_2cam/` (Git dışı).

**Karar: PASS (yeniden puanlama ile).** `result.json` FAIL yazdı: tek başarısız kontrol `cam2_fps_p50` (11.974 <
12.25). Neden araç hatası: kontrol her kamerada beklenen FPS'i CLI varsayımından (25/2 = 12.5) alıyordu; V2 23.98 fps
olduğundan cam2'nin beklenen değeri **11.99**'dur (telemetrideki `expected_processed`). Düzeltme: `model_checks` artık
kameranın kendi telemetri beklentisini kullanır (`expected_basis`: telemetry / cli_fps), test eklendi. Aynı veri model
yeniden çalıştırılmadan yeniden puanlandı → `result.rescored.json`; özgün `result.json` değiştirilmedi.

| Ölçülen | cam1 (V1) | cam2 (V2) | Plan eşiği |
|---|---|---|---|
| İşlenen FPS p50 / p05 | 12.57 / 12.42 (beklenen 12.5) | 11.97 / 11.89 (beklenen 11.99) | ≥ 0.98 × beklenen ✓ |
| Lag p95 (dosya zaman çizelgesi) | −0.064 sn, eğim 0.06 sn/saat | −0.058 sn, eğim 0.76 sn/saat (0.013 sn/dk) | ≤ 0.5 sn; eğim ≤ 0.1 sn/dk ✓ |
| Inference p50 / p95 / p99 (ms) | 15.0 / 31.3 / 42.0 | 15.2 / 32.7 / 46.9 | p95 ≤ 45 ✓ (FAZ 9: 29.5–30.9) |
| Kare süresi p95 / p99 (ms) | 52.1 / 65.9 | 53.5 / 68.4 | p95 ≤ 80 ✓ |
| Yeniden başlatma | yok (tek `instance_id`) | yok | — |

- Adalet: iki kamera da kendi beklentisinin ~%100'ünde (100.5 % / 99.9 %). GPU paylaşımı inference p50'yi artırmadı
  (S1 16.9 ms → S2 15.0 / 15.2 ms); p95 31–33 ms, S1 (33.5) ile aynı düzeyde.
- Kaynak: cihaz belleği en yüksek 1184 MiB (sınır 3600), durdurmadan 10 sn sonra 625 MiB (öncesi 637); sistem RAM en
  düşük 3425 MB (taban 1024); artık süreç 0.
- Olay teslimi: 104 benzersiz olay sahte ingest'e ulaştı, eksik 0, outbox'ta 172 satır `delivered`, bekleyen/ölü/karantina
  0; 68 rapor, 15 147 kare gönderimi.

Geçersiz ilk deneme (dürüstlük): aynı gece ilk S2 koşusu (`20261207T214119Z_perfB2_model_steady_2cam`) **sistem
python'ı** ile başlatıldı; supervisor dedektörü aynı yorumlayıcıyla açtığından dedektör her denemede 0.5 sn'de
`ModuleNotFoundError: torch` ile çöktü, devre kesici açıldı ve model hiç yüklenmedi (tüm ölçümler `null`). Sonuç S2
için **geçersizdir**, performans verisi değildir. Neden, kayıtları saklayan kısa bir yeniden üretimle doğrulandı
(supervisor olayları + detector.log). Önlem: `perfbench model --execute` artık yorumlayıcıda `torch`/`ultralytics`
yoksa süreç başlatmadan BLOCKED (`interpreter_missing_modules`) döner; test eklendi. Not: perfbench dedektör/supervisor
çıktısını kaydetmiyor ve geçici çalışma klasörünü siliyor — teşhis için bu kayıtların saklanması ileride eklenmeli.

## 6g. S7 — İki kamera 4 saat uzun koşu (2026-12-07/08, gerçek model)

Komut `perfbench.py model --cams 2 --seconds 14400 --interval 5 --scenario longrun --execute`, yorumlayıcı dedektör
venv'i (`missing_modules` boş). Oturumdan bağımsız (WMI ile ayrık) başlatıldı; koşu boyunca Windows boşta uykusu
`SetThreadExecutionState` ile engellendi. Ön kontrol PASS (kullanılabilir 6540 MB ≥ 4224). Kaynaklar/ayarlar S2 ile aynı
(V1 cam1 + V2 cam2, IMGSZ 640, stride 2, dosya döngüde). Süre 22:34Z → 02:34Z, `stop_reason=duration`. Çıktı
`tools/reliability/output/20261207T223412Z_perfB2_model_longrun_2cam/` (Git dışı; 21.5 MB örnek, bozuk satır 0).

**Karar: PASS — 20/20 kontrol.** Eğimler ilk saat (model yükleme/ısınma) dışarıda bırakılarak kalan 10 809 sn
(~3 saat) üzerinden hesaplandı:

| Uzun koşu ölçütü (plan S7) | Değer | Sınır |
|---|---|---|
| İşçi USS eğimi (süreç başına) | +0.24 / +0.88 MB/saat | ≤ 20 ✓ |
| Tanıtıcı (handle) eğimi, ağaç toplamı | −3.4 /saat | ≤ 10 ✓ |
| Cihaz belleği eğimi (cihaz geneli) | −0.27 MB/saat | ≤ 10 ✓ |
| Lag eğimi (kamera örneği başına) | cam1 −0.004, cam2 0.000 sn/saat | ≤ 0.05 ✓ |
| Ölçüm süreci RSS | en çok 77.7 MB, eğim +0.07 MB/saat | < 100, ≤ 5 ✓ |
| İşçi yeniden başlatması | yok (kamera başına 1 `instance_id`) | 0 ✓ |

| Kararlı durum (tüm koşu) | cam1 (V1) | cam2 (V2) | Plan eşiği |
|---|---|---|---|
| İşlenen FPS p50 | 12.55 (beklenen 12.5) | 11.97 (beklenen 11.99) | ≥ 0.98 × beklenen ✓ |
| Lag p95 | −0.055 sn | −0.053 sn | ≤ 0.5 sn ✓ |
| Inference p95 | 26.8 ms | 28.1 ms | ≤ 45 ✓ |
| Kare süresi p95 | 50.4 ms | 45.3 ms | ≤ 80 ✓ |

- Kaynak: cihaz belleği en yüksek 1261 MiB (sınır 3600); durdurmadan 10 ve 30 sn sonra 658 MiB (öncesi 655) — bellek
  tamamen bırakıldı. Artık süreç 0 (görülen süreç ağacı 5).
- Olay teslimi: 2384 benzersiz olay sahte ingest'e ulaştı, yinelenen 0, bozuk gövde 0, eksik 0; 1556 rapor, 349 977 kare
  gönderimi; outbox'ta bekleyen/ölü/karantina 0.
- **RAM payı dar kaldı:** sistem RAM'i en düşük **1207 MB** (koruyucu örneklemesi; perfmon örneklerinde 1388 MB,
  01:16Z) — durdurma tabanı 1024 MB'a ~180 MB. Neden test dışı: koşu sırasında WSL2 (Ubuntu) VM'si ~2.3–2.8 GB'a büyüdü;
  `wsl --shutdown` sonrasında VS Code'un açık WSL terminalleri VM'yi ~2 sn içinde yeniden başlattı. Dedektör süreçlerinin
  kendi belleği bu aralıkta düz kaldı (USS eğimi yukarıda). Sonuç: 2 kamera bu 16 GB dizüstünde ancak WSL/Docker
  kapalıyken güvenli payla çalışır; üretim makinesinde boş RAM izlenmeli.
- Sınır: çevrimdışı dosya kaynağı; gerçek RTSP, ağ kopması ve 24 saatlik/çok günlük davranış bu koşunun kapsamı dışında.

## 6h. S9 gecikme ve S10 olay bütünlüğü — mevcut veriden analiz (2026-12-08, yeni koşu yok)

Kaynak: S1 (`20261207T172426Z…_1cam`), S2 (`20261207T215547Z…_2cam`), S7 (`20261207T223412Z…_longrun_2cam`), S10 için
ayrıca 07-B.2 ve S5 koşuları. Model yeniden çalıştırılmadı.

**Yöntem ve sınırı.** Telemetri ham kare sürelerini saklamaz; her örnekte son **600 karelik** kayan pencerenin
p50/p95/p99/max'ı vardır (~48 sn). `result.json`'daki `latency_ms_last_window` yalnız SON pencereyi gösterir — tüm
koşuyu temsil etmez (S7'nin son penceresinde cam2 inference p99 = 121.6 ms idi). Bu yüzden her kameranın örnekleri,
işlenen kare sayacı ≥ 600 ilerledikçe seçilerek **örtüşmeyen** pencerelere indirildi (S7: cam1 285, cam2 272 pencere).
Tüm koşu yüzdeliği bu pencerelerden kesin sınırla değerlendirildi: X eşiğini aşan kare oranı, penceresinde max ≤ X ise
0, p99 ≤ X < max ise ≤ %1, p95 ≤ X < p99 ise %1–5, p95 > X ise ≥ %5 alınarak alt/üst sınır toplanır. "p99 ≤ X" ancak üst
sınır ≤ %1 ise **kanıtlı**, alt sınır > %1 ise **ihlal**, arada ise **belirsiz** sayılır.

| S9 bileşeni (plan eşiği) | S1 1 kamera | S2 2 kamera | S7 2 kamera 4 saat |
|---|---|---|---|
| `inference_ms` p99 ≤ 100 | ✓ kanıtlı (pencere p99 en çok 41) | ✓ kanıtlı (en çok 54) | cam1 ✓ kanıtlı (aşan ≤ %0.81); **cam2 belirsiz** (aşan %0.08–1.26; pencere p99 medyan 52.7, %90'lık 96.4, en çok 152.7; 272 pencereden 23'ünde > 100) |
| `frame_ms` p99 ≤ 250 | ✓ kanıtlı | ✓ kanıtlı | ✓ kanıtlı (aşan ≤ %0.41 / %0.38; pencere p99 en çok 204) |
| `event_to_outbox_ms` p95 ≤ 30 | olay yok | ✓ cam2 p95 21.1, p99 27.4 (tek pencere, n=104) | ✓ cam2 261 pencerenin hepsinde p95 ≤ 19.4 → kanıtlı; p99 medyan 22.2, en çok 23.7 |
| `delivery_live_ms` p95 ≤ 500 | — (< 100 örnek) | ✓ p95 en çok 27.6 ms | ✓ p95 en çok 31.0 ms (cam1) / 10.1 ms (cam2); p99 en çok 58.8 |
| `delivery_replay_ms` (S4/S5) | — | — | **ölçülmedi** (aşağıda S10) |

Yardımcı: outbox SQLite yazımı (`persist_ms`) p95 ≤ 2.6 ms, p99 ≤ 4.9 ms; tüm koşularda. cam1 (V1) videosu hiç
ihlal olayı üretmedi (`event_to_outbox_ms` n = 0); olay gecikmesi yalnız cam2 (V2) ile ölçüldü.

**Bulgu — S7'de ~15–20. dakikadan sonra kuyruk gecikmesi kalıcı olarak arttı.** `frame_ms` p99 (yarım saatlik
medyan) ilk 30 dk ~72 ms (S1/S2 ile aynı: 66–69), sonra 4 saat boyunca **~105–120 ms**'de kaldı; p95 değişmedi (~48 ms),
FPS ve lag etkilenmedi. Gözlemler:
- Artış iki kamerada da aynı anda başladı ve sıçramalar çoğu kez eşzamanlı (ör. 140. dk 188 / 184 ms; 235. dk 163 /
  166 ms) → süreç içi değil sistem düzeyi bir etki.
- Ölçülen aşamaların p99 toplamı 110 ms'yi açıklamıyor (cam1: ön işleme p99 7 → ~33 ms; cam2: inference p99 ~47 →
  ~55 ms; diğerleri değişmedi) → sürenin bir kısmı zamanlanmayan döngü adımlarında (ör. `tel.frame`, `tel.compact`).
- Hemen öncesinde (~15. dk) iki işçinin USS'si ~1240 → ~680 MB düştü, RSS ~1360 MB'ta kaldı (özel sayfalar paylaşılan
  sayılmaya başladı; Windows sayfa birleştirme / çalışma kümesi işlemleriyle uyumlu). Nedensellik **kanıtlanmadı**;
  `Get-MMAgent` yönetici yetkisi istediği için sayfa birleştirme durumu okunamadı. WSL büyümesiyle ilgisi yok (o aralıkta
  WSL küçüktü).
- S1 ve S2 ~10 dk sürdüğünden bu evreye hiç ulaşmadı; kısa koşular kararlı durum kuyruk gecikmesini olduğundan iyi
  gösteriyor.

**S9 kararı: PASS (bir belirsizlikle).** `frame_ms`, olay→outbox ve canlı teslim eşikleri tüm koşularda kanıtlı.
Tek açık: S7 cam2 `inference_ms` tüm koşu p99 ≤ 100 ms ne kanıtlanabildi ne çürütülebildi (%0.08–1.26 aşım aralığı) —
ham örnek saklanmadığı için. Kesin karar için telemetriye kalıcı histogram (ör. sabit kovalı sayaç) eklenmeli.

→ **Eklendi (2026-12-08):** `perfstats.LatencyHistogram` — süreç ömrü boyunca birikimli, 31 sabit kova; plan
eşikleri (30, 45, 80, 100, 250, 500 ms) kova sınırıdır, bu yüzden "eşiği aşan kare oranı" **kesin** hesaplanır
(yüzdelik ise kova aralığı olarak verilir). Telemetri `frame_ms`, `inference_ms`, `preprocess_ms`,
`event_to_outbox_ms` için bunu sağlık dosyasına yazar (`perf.latency_hist_ms`, kamera başına ~0.6 KB); perfmon şema
ve kova sınırını doğrulayarak örneğe taşır; özet her süreç örneği için ilk (ısınma sonrası) ve son örneğin farkından
`latency_ms_run` üretir (ısınma kareleri dışarıda). perfbench p95 kontrolleri artık tüm koşuyu kullanır
(`basis: run_histogram`; histogram yoksa eski davranış `basis: last_window` olarak etiketlenir) ve S9 p99 kontrolleri
(`*_inference_ms_p99_run` ≤ 100, `*_frame_ms_p99_run` ≤ 250, `*_event_to_outbox_ms_p95_run` ≤ 30) eklendi; yeterli
örnek yoksa kontrol üretilmez. Mevcut S1/S2/S7 verisinde histogram yoktur — bu koşular yeniden puanlanamaz; kesin S9
kararı bir sonraki gerçek koşuda alınır. Testler: dedektör 784 geçti (3 yeni dahil), `tools/reliability` 92 geçti, 1 atlandı.
Dedektör paketindeki `test_outbox.py::test_cli_check_list_requeue_status` bu değişiklikten bağımsız olarak Windows
konsol kod sayfası yüzünden düşüyor (`PYTHONUTF8=1` ile geçiyor; değişiklik öncesi kodla da aynı).

| S10 (plan: eksik 0, ölü 0, karantina 0) | Benzersiz olay | Tekrar | Rapor | Outbox durumları | Eksik |
|---|---|---|---|---|---|
| S1 1 kamera | 0 | 0 | 42 | delivered 42 | 0 |
| 07-B.2 işçi yeniden başlatma | 0 | 0 | 19 | delivered 19 | 0 |
| S5 (a) dedektör çökmesi | 0 | 0 | 17 | delivered 17 | 0 |
| S5 (b) supervisor yeniden başlatma | 0 | 0 | 18 | delivered 18 | 0 |
| S2 2 kamera | 104 | 0 | 68 | delivered 172 | 0 |
| S7 2 kamera 4 saat | 2384 | 0 | 1556 | delivered 987 (+ saklama ile silinenler) | 0 |

**S10 kararı: kararlı durumda PASS; çökme/yeniden başlatmada KANITLANMADI.**
- Kararlı durum (S2, S7): ölü/karantina/bekleyen 0, tekrar 0, bozuk gövde 0, eksik 0.
- **Kapsam açığı 1:** tüm tek kamera koşuları (07-B.2 ve S5 dahil) V1 ile yapıldı ve V1 hiç olay üretmez. Çökme ve
  yeniden başlatma senaryolarında yalnız raporlar akmış; olay replay'i (`delivery_replay_ms`, `replayed`) gerçek
  modelle hiç ölçülmedi. Kapatmak için: olay üreten kaynakla (V2) bir S4/S5 tekrarı.
- **Kapsam açığı 2:** "eksik" yalnız outbox'ta hâlâ duran olay kimlikleriyle karşılaştırılır (S7'de 596 / 2384);
  saklama süresinde silinen satırlar zaten teslim edilmiş olanlardır. Dedektörün ürettiği ama outbox'a hiç yazmadığı
  olay bu yöntemle görülemez; telemetri `events_start/end` sayaçlarının sonuçla karşılaştırılması eklenmeli.

→ Kapsam açığı 1, §6i'deki V2 + dashboard kesintili tekrarla kapatıldı.

## 6i. S4/S5 replay — V2 ile çökme/yeniden başlatma + dashboard kesintisi (2026-12-08, gerçek model)

**Araç değişikliği (perfbench):** `--videos` (tek kamerada V2 seçilebilir; V1 olay üretmez) ve `--outage-before SEC`:
öldürmeden SEC saniye önce sahte ingest her isteğe 503 döner, olaylar outbox'ta `pending` birikir; eski süreçler
öldükten SONRA kesinti biter — böylece bekleyen olayları ancak **yeni süreç** teslim edebilir. Kanıt: eski süreç
öldükten sonra outbox dosyası (+WAL) geçici klasöre kopyalanıp kopyadaki `pending` olay kimlikleri okunur (canlı dosya
açılmaz: dedektör SQLite'ı özel kilitle tutar) ∪ kesintide 503 alan olay kimlikleri. Yeni kontroller:
`replay_pending_events_at_kill` (> 0, yoksa replay sınanmamış sayılır), `replay_old_process_gone_before_outage_end`,
`replay_events_delivered` (öldürme anında bekleyen her olay sahte ingest'e ulaştı), `replay_counted_by_new_instance`
(yeni örneğin `replayed` sayacı > 0). Testler: sahte dedektörle üç senaryonun uçtan uca replay testi, WAL kopyası
okuma, 503 kesintisi; `tools/reliability` 89 geçti, 1 atlandı.

Komut (her senaryo): `perfbench.py model --cams 1 --videos V2 --seconds 240 --scenario <s> --kill-at 120
--outage-before 60 --execute`, dedektör venv'i. Kesinti 60. → 120. sn. Çıktılar
`tools/reliability/output/20261208T1259…_worker_restart_1cam`, `…T1304…_detector_crash_1cam`,
`…T1308…_supervisor_restart_1cam` (Git dışı); günlük `output/replay_v2_20261208_run2.log`.

| Ölçülen | İşçi yeniden başlatma | Dedektör ana süreci çökmesi | Supervisor yeniden başlatma |
|---|---|---|---|
| Karar | **PASS** (19/19) | **PASS** (20/20) | **PASS** (19/19) |
| Öldürme anında bekleyen olay | 9 | 12 | 10 |
| …bunlardan teslim edilmeyen | **0** | **0** | **0** |
| Yeni örneğin `replayed` sayacı (olay + rapor satırı) | 12 | 14 | 12 |
| Replay gecikmesi (oluşturma → teslim) p50 / en çok | 45.0 / 71.5 sn | 40.6 / 72.1 sn | 50.2 / 74.8 sn |
| Koşu toplamı: benzersiz olay / tekrar / eksik | 34 / 0 / 0 | 34 / 0 / 0 | 33 / 0 / 0 |
| Outbox sonu | delivered 43, ölü/karantina/bekleyen 0 | delivered 42, 0 | delivered 41, 0 |
| Toparlanma | yeni işçi 13.0 sn | 10.3 sn | 14.9 sn |
| VRAM tabanı → öldürmeden ≤ 10 sn sonra | 940 → 939 MiB | 947 → 935 MiB | 934 → 930 MiB |
| Artık süreç / RAM en düşük | 0 / 2196 MB | 0 / 2263 MB | 0 / 2421 MB |

Replay gecikmesi, kesinti (60 sn) + toparlanma süresinden oluşur; teslim hızının değil kesinti uzunluğunun ölçüsüdür
(p95 için örnek < 100: "yetersiz örnek").

**İlk tur (geçersiz kanıt, dürüstlük):** aynı gün ilk tur (`replay_v2_20261208.log`) kanıtı yalnız 503 alan istek
gövdelerinden topluyordu. Outbox satırları sırayla gönderir; işçi senaryosunda kuyruk başında bir **rapor** olduğu için
kesinti boyunca yalnız o rapor 503 aldı, olay kimlikleri hiç görülmedi → `replay_pending_events_at_kill = 0`, FAIL
(o koşuda da yeni süreç 13 satır replay etti, 33 olay eksiksiz ulaştı — hata dedektörde değil kanıt yönteminde). İlk
denemedeki canlı outbox okuması da boş dönmüştü (özel kilit). Düzeltme: yukarıdaki kopya okuma; üç senaryo aynı araç
sürümüyle yeniden koşuldu (ikinci tur, tablo).

**S10 kararı (güncel): PASS** — kararlı durumda (S2, S7) ve işçi / ana süreç / supervisor çöküşünde, dashboard
kesintisiyle birlikte, outbox'ta bekleyen her olay yeni süreçle eksiksiz ve tekrarsız teslim edildi. Açık kalan: olay
üretilip outbox'a hiç yazılmadan (bellekte) kaybolan olay bu yöntemle görülemez (telemetri sayaç karşılaştırması).

## 6j. S9 kesin ölçüm — iki kamera 40 dk, tüm koşu histogramıyla (2026-12-08, gerçek model)

Komut `perfbench.py model --cams 2 --seconds 2400 --scenario steady --execute` (dedektör venv'i, V1 cam1 + V2 cam2,
IMGSZ 640, stride 2), histogramlı telemetri (`054a013`). Ön kontrol PASS (6728 MB ≥ 4224). Çıktı
`tools/reliability/output/20261208T142255Z_perfB2_model_steady_2cam/` (Git dışı). Koşu sırasında Steam ve Docker
Desktop arayüzü açıktı (WSL VM ~0.7 GB).

**Karar: PASS — 18/18.** Gecikme kontrolleri ilk kez tüm koşu (30 sn ısınma sonrası) histogramından; eşik aşım
oranları kesin:

| S9 / S2 ölçütü | cam1 (V1, n = 29 389 kare) | cam2 (V2, n = 28 265 kare) | Eşik |
|---|---|---|---|
| `inference_ms` p99 — 100 ms'yi aşan | **%0.27** (p99 ∈ (35, 40] ms) | **%0.67** (p99 ∈ (50, 60] ms) | ≤ %1 ✓ |
| `frame_ms` p99 — 250 ms'yi aşan | %0.07 (p99 ∈ (100, 120] ms) | %0.06 (p99 ∈ (100, 120] ms) | ≤ %1 ✓ |
| `inference_ms` p95 — 45 ms'yi aşan | %0.47 (p95 ≤ 30 ms) | %1.16 (p95 ≤ 30 ms) | ≤ %5 ✓ |
| `frame_ms` p95 — 80 ms'yi aşan | %1.59 (p95 ≤ 50 ms) | %1.45 (p95 ≤ 50 ms) | ≤ %5 ✓ |
| `event_to_outbox_ms` p95 — 30 ms'yi aşan | olay yok | %0 (n = 392; p95 ≤ 20 ms) | ≤ %5 ✓ |
| FPS p50 / lag p95 | 12.55 / −0.056 sn | 11.97 / −0.053 sn | ✓ |

Diğer: VRAM en çok 1198 MiB, durdurmadan 10 sn sonra 668 MiB; RAM en düşük 4218 MB; 396 olay, eksik/tekrar 0,
outbox'ta 655 satır teslim; artık süreç 0; yeniden başlatma yok.

**§6h bulgusunun yeniden değerlendirmesi (15–20. dk sonrası artış).** 5 dakikalık histogram farkları:

| Dakika | 0–5 | 5–10 | 10–15 | 15–20 | 20–25 | 25–30 | 30–35 |
|---|---|---|---|---|---|---|---|
| cam1 `frame_ms` > 100 ms | 1.55 % | 1.39 % | 1.58 % | 1.42 % | 1.34 % | 1.39 % | 1.52 % |
| cam2 `frame_ms` > 100 ms | 1.47 % | 1.34 % | 1.28 % | 1.14 % | 1.09 % | 1.12 % | 1.42 % |
| cam2 `inference_ms` > 100 ms | 0.61 % | 0.75 % | 0.75 % | 0.67 % | 0.45 % | 0.67 % | 0.78 % |

Bu koşuda **zamana bağlı bir artış yok**: > 100 ms kare oranı ilk dakikadan sonuna kadar %1.1–1.6 bandında düz.
Yani S7'deki "15–20. dakikadan sonra" kalıbı koşu süresinin değil, o andaki **sistem durumunun** etkisi olarak
görünüyor (S2 ~%< 1 ile başladı; bu koşu ilk dakikadan ~%1.4 ile — arka planda Steam/Docker arayüzü açıktı). Yaklaşık
her 70 karede bir 100 ms'yi aşan kare, S9 eşiklerinin (frame p99 ≤ 250) çok altında; FPS ve lag etkilenmiyor. Kaynağı
(zamanlanmayan döngü adımları vs. işletim sistemi zamanlaması) hâlâ belirlenmedi; S7 cam2 için §6h'deki "belirsiz"
yargı o koşunun verisi için geçerli kalır, ama aynı yapılandırmada inference p99 ≤ 100 artık kesin olarak ölçüldü.

## 6k. S10 açığı — üretim sayacı ile teslim çapraz kontrolü (2026-12-08 araç, 2026-12-09 gerçek model)

Outbox denetimi (`delivery.missing`) yalnız outbox'a **yazılmış** olay kimliklerini görür. Dedektör bir olayı üretip
outbox'a yazamadan kaybederse (yazım öncesi çökme, bellek yedeğinin dolması) o olay hiçbir listede görünmez. Bu açığı
kapatmak için perfbench'e her model koşusunda çalışan yeni bir kontrol eklendi: `<kamera>_events_produced_vs_delivered`.

- **Üretilen:** dedektör telemetrisinin `events_start` / `events_end` / `events_ongoing` sayaçları. Bunlar olay
  `tel.frame()` içinde sayıldığında, `sender.submit()` (outbox yazımı) çağrılmadan **önce** artar. Sayaçlar health
  dosyasından beyaz listeyle okunur (`perfmon.camera_from_health` → `events_produced`). Süreç başına en büyük değer
  alınır, yeniden başlayan süreçlerin değerleri toplanır.
- **Hesaplanan:** sahte ingest'e ulaşan benzersiz kimlikler ∪ koşu sonunda outbox'ta duran kimlikler. İkisi de kamera
  ve tür bazında tutulur (sink `by_cam_type`, `outbox_audit` → `by_cam_type`).
- **Kontrol:** `start` ve `end` için üretilen ≤ hesaplanan olmalı (`missing_lower_bound = 0`). `ongoing` yalnız
  raporlanır, çünkü outbox dolunca bilinçli olarak atılabilir (FAZ 3 sözleşmesi).
- **Sınır:** kontrol bir **alt sınırdır**. Sert öldürülen bir süreç son sağlık yazımından (`HEALTH_EVERY`, 5 sn) ve son
  örnekten sonra olay ürettiyse, bunlar sayaca yansımamış olabilir ve sayaç düşük kalır; kayıp yine de daha az
  gösterilebilir ama asla uydurulmaz. `protocol.enrich_event` sözleşme hatası yüzünden atılan olaylar da sayaca girmez
  (logda "olay sözleşme dışı" satırıyla görünür). Telemetri başlamadan alınan, sayaçsız ve hiç bağlı olmayan örnek
  grupları yok sayılır. Bağlı olup sayacı okunamayan bir süreç varsa kontrol geçmez.
- **Doğrulama:** sahte dedektöre test amaçlı `lose_every` eklendi. Bu seçenekle her N. olay sayılıyor ama outbox'a hiç
  yazılmıyor. Uçtan uca testte outbox denetimi temiz kalıyor (`missing = 0`), yeni kontrol ise kaybı yakalıyor ve
  karar FAIL oluyor. Kayıpsız uçtan uca koşuda kontrol PASS veriyor.

Eski koşular bu kontrolle yeniden puanlanamaz, çünkü sink o koşularda olayları kamera ve türe göre ayırmıyordu.

**Gerçek model doğrulaması (2026-12-09).** §6i'deki üç replay senaryosu aynı komutla yeniden koşuldu (`--cams 1
--videos V2 --seconds 240 --kill-at 120 --outage-before 60`, dedektör venv'i). Docker Desktop ve WSL kapatıldı, ön
kontrolde boş RAM 3094 MB idi. Çıktılar `tools/reliability/output/20261208T2148…_worker_restart_1cam`,
`…T2153…_detector_crash_1cam`, `…T2158…_supervisor_restart_1cam` (Git dışı); günlük
`output/evcount_replay_v2_20261209.log`.

| Ölçülen | İşçi yeniden başlatma | Dedektör ana süreci çökmesi | Supervisor yeniden başlatma |
|---|---|---|---|
| Karar | **PASS** (22/22) | **PASS** (23/23) | **PASS** (23/23) |
| Süreç örneği (öldürülen + yeni) | 2 | 2 | 2 |
| start: üretilen / ulaşan | 10 / 10 | 10 / 10 | 10 / 10 |
| end: üretilen / ulaşan | 8 / 8 | 9 / 9 | 10 / 10 |
| ongoing: üretilen / ulaşan | 17 / 17 | 19 / 19 | 20 / 20 |
| Öldürmede bekleyen / yeni süreçle replay | 9 / 12 | 11 / 13 | 11 / 13 |
| Eksik / tekrar | 0 / 0 | 0 / 0 | 0 / 0 |

Üç senaryoda da üretilen ve ulaşan sayılar her türde **birebir eşit**: outbox'a yazılmadan kaybolan olay yok. Fark
yok (`extra_over_counter = 0`): öldürülen sürecin sayaçları bu koşularda bayat kalmadı, yani alt sınır burada fiilen
kesin sayım oldu. Bu öldürme anının (kesinti sırasında ~60 sn'lik bekleyen kuyruk) son sağlık yazımından sonra yeni olay
üretmediği anlamına gelir; genel sınır yukarıda yazıldığı gibi geçerli kalır.

## 7. Sonuç tablosu

| Bölüm | Durum |
|---|---|
| 07-B.0 preflight | **BLOCKED** (RAM 1.83 GB < 2.62 GB) — CUDA uyumluluğu PASS |
| Gerçek koşu aracı (`perfbench model --execute`) | HAZIR — sahte yükle doğrulandı; gerçek modelle 07-B.1, 07-B.2 ve S5'te kullanıldı |
| 07-B.1 tek kamera CUDA (OFFLINE) | **PASS** — FPS 12.56, inference p95 33.5 ms, frame p95 50.8 ms, VRAM +255 MiB, artık süreç 0 (araç kontrol hatası düzeltildi, aynı veri yeniden puanlandı) |
| 07-B.2 supervisor GPU recovery (işçi) | **PASS** — yeni işçi 12.3 sn, ana süreç değişmedi, VRAM 998 → 776 MiB bırakıldı, yeniden yüklemede büyüme yok, artık süreç 0 |
| 07-B.2 ana süreç / supervisor çökmesi (S5) | **PASS** — (a) yeni işçi 10.2 sn, supervisor değişmedi; (b) Job Object eski ağacı kapattı, yeni supervisor ile işçi 5.2 sn; her ikisinde VRAM ~1019 → 808 MiB, artık süreç 0 |
| 07-B.3 S2 iki kamera (OFFLINE) | **PASS** — cam1 FPS 12.57 / cam2 11.97 (kendi beklentilerinin ~%100'ü), inference p95 31.3 / 32.7 ms, frame p95 52.1 / 53.5 ms, VRAM en çok 1184 MiB, olay eksik 0, artık süreç 0 (araç kontrol hatası düzeltildi, aynı veri yeniden puanlandı; sistem python'ı ile yapılan ilk deneme geçersiz) |
| 07-B.3 S7 iki kamera 4 saat (OFFLINE) | **PASS** — 20/20; ilk saat sonrası USS +0.88 MB/saat, handle −3.4/saat, VRAM −0.27 MB/saat, lag eğimi ~0, yeniden başlatma yok; FPS 12.55 / 11.97, inference p95 26.8 / 28.1 ms; olay eksik 0; RAM en düşük 1207 MB (WSL kaynaklı, taban 1024) |
| S9 P95/P99 gecikme | **PASS** — §6j (40 dk, 2 kamera, tüm koşu histogramı, kesin): inference > 100 ms %0.27 / %0.67, frame > 250 ms %0.07 / %0.06, olay→outbox p95 ≤ 20 ms; canlı teslim p95 ≤ 31 ms (§6h). S7 cam2 p99 o koşu için belirsiz kalır (histogram yoktu). Frame > 100 ms ~%1.4 kuyruk: zamana bağlı değil, sistem durumuna bağlı görünüyor; kaynağı açık |
| S10 outbox bütünlüğü | **PASS** — kararlı durumda eksik/ölü/karantina/tekrar 0 (S7 2384 olay); S4/S5 replay (§6i, V2 + 60 sn dashboard kesintisi): işçi / ana süreç / supervisor öldürmede bekleyen 9 / 12 / 10 olayın tamamı yeni süreçle teslim, tekrar 0. Üretim sayacı çapraz kontrolü (§6k): üç çökme senaryosunda gerçek modelle start/end/ongoing üretilen = ulaşan (10/10, 8–10/8–10, 17–20/17–20), outbox'a yazılmadan kaybolan olay 0 |
| 07-B.3 S3 dört kamera | NOT_RUN (≥ 7.4 GB boş RAM gerekir) |
| FIFO/fresh gerçek RTSP | BLOCKED (RTSP kamera erişimi yok) |
| Detection safety (E-01–E-04) | NOT_RUN |
| Production GO/NO-GO | Değerlendirilmedi — gerçek ölçüm yok |
