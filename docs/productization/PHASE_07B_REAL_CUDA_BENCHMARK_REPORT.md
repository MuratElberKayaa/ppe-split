# FAZ 07-B — Gerçek CUDA ve kamera kapasitesi doğrulaması

Durum: **07-B.0 PREFLIGHT = BLOCKED (RAM)**. 07-B.1–07-B.3 ve FIFO/fresh karşılaştırması **NOT_RUN**: kullanıcı onayı
ve kaynak koşulu bekleniyor. Bu belgede hiçbir gerçek model sonucu yoktur; sahte yük ile tamamlanmış gösterilmemiştir.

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

## 7. Sonuç tablosu

| Bölüm | Durum |
|---|---|
| 07-B.0 preflight | **BLOCKED** (RAM 1.83 GB < 2.62 GB) — CUDA uyumluluğu PASS |
| Gerçek koşu aracı (`perfbench model --execute`) | HAZIR — sahte yükle doğrulandı, modelle çalıştırılmadı |
| 07-B.1 tek kamera CUDA | NOT_RUN (BLOCKED: RAM 898 MB < 2624 MB) |
| 07-B.2 supervisor GPU recovery | NOT_RUN |
| 07-B.3 1/2/4 kamera ölçekleme | NOT_RUN |
| FIFO/fresh gerçek RTSP | BLOCKED (RTSP kamera erişimi yok) |
| Detection safety (E-01–E-04) | NOT_RUN |
| Production GO/NO-GO | Değerlendirilmedi — gerçek ölçüm yok |
