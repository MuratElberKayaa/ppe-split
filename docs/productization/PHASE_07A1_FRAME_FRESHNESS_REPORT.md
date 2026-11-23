# FAZ 07-A.1 — Canlı kare tazeliği ve geri basınç (backpressure) güvenliği

Tarih: 2026-11-23 · Dal: `integration/faz-01` (başlangıç `d122b22`) · Ortam: aynı ASUS dizüstü (Windows 11 26200,
Ryzen 7 6800HS, 15.3 GB RAM, Python 3.12.6, OpenCV 4.10.0, Ultralytics 8.4.183). **Gerçek YOLO/CUDA çalıştırılmadı.**

**Özet.** Kök neden gerçek kodda doğrulandı: üretim varsayılanı `BUFFER=1`'de Ultralytics `LoadStreams` 30 karelik
FIFO listesi dolunca **kaynağı okumayı bırakır**; canlı itme kaynağında kareler ağ/FFmpeg/kamera tamponunda birikir ve
işlenen kare kaynak−kapasite farkıyla doğrusal eskir; olay zamanı (`occurred_at`) işlenme anıdır. Kurulu okuyucu
kodunun birebir kopyasıyla ve gerçek zamanlı sahte ağ kamerasıyla ölçüldü: aynı aşırı yükte (25 fps kaynak, 16.7 fps
kapasite, 40 sn) FIFO'da çekim→sonuç yaşı **13.9 sn**'ye çıktı (07-A sentetik: 14.5 sn); yeni **`fresh`** politikasında
(sınırlı kuyruk + en eskiyi at + yaş kapısı + kare başına host okuma zamanı) **en fazla 0.15 sn** kaldı; 4 kamerada
21.2 sn → 0.23 sn; ani yük sonrası toparlanma 8 sn → < 1 sn. İşlenen kare hızı aynı (kare atmak kapasiteyi
artırmaz). Kare muhasebesi (bilinçli stride / kuyruk taşması / bayat / çözme hatası / gözlenemeyen yukarı akış
düşmesi) ayrı sayılır; bağlı ama eski kare işleyen veya kare atan kamera **HEALTHY gösterilmez** (`stale_frames`,
`frames_dropped`); Kamera Sağlığı kartına "Kare tazeliği" satırı eklendi. `fresh` **varsayılan kapalıdır**
(`LIVE_FRAME_POLICY=fifo`), yalnız rtsp/webcam'e uygulanır; dosya/YouTube/http ve çevrimdışı değerlendirme değişmedi.
Testler: dedektör 747, araçlar 60+1 atlanan, dashboard 657, UI 42/153/17/22 PASS; secret audit PASS. **Üretimde
etkinleştirme NO-GO** (gerçek RTSP + gerçek model ile takip/incident karşılaştırması yok — FAZ 07-B).

---

## 1. FIFO gecikme probleminin kök nedeni

### 1.1 Kod incelemesi (kurulu Ultralytics 8.4.183, `ultralytics/data/loaders.py` `LoadStreams`)

```
update() [okuyucu thread]                         __next__() [çıkarım döngüsü]
while running and cap.isOpened():                 buffer=True : images.append(x.pop(0))   # FIFO, en eski
    if len(imgs) < 30:                            buffer=False: x.pop(-1); x.clear()      # yalnız son
        cap.grab(); (stride) cap.retrieve()       liste boşsa: time.sleep(1/min(fps))     # yoklama
        buffer ? imgs.append(im) : imgs=[im]
    else:
        time.sleep(0.01)      # <-- liste doluysa KAYNAK OKUNMAZ
```

Kök neden iki parçalıdır:

1. **`BUFFER=1` (üretim varsayılanı) FIFO'dur ve dolunca okuyucu kaynağı okumayı bırakır.** 30 karelik liste dolunca
   `grab()` çağrılmaz. Canlı **itme** kaynağında (RTSP/IP kamera) kamera kare üretmeye devam eder; okunmayan kareler
   FFmpeg demuxer'ı, işletim sistemi soket tamponu (TCP) ve kameranın gönderim tamponunda birikir. Çıkarım kaynak
   hızına yetişemedikçe her işlenen kare bir öncekinden daha eskidir: birikme hızı = (kaynak hızı − işleme hızı) /
   kaynak hızı. 25 fps kaynak, 16.67 fps kapasitede 0.333 sn/sn → 40 sn'de ~13.3 sn (+ liste) — FAZ 07-A'daki 14.5 sn ile
   aynı mertebe. Üst sınırı yalnız ağ/kamera tamponlarının (bilinmeyen) boyutu belirler; UDP RTSP'de taşan paketler
   düşer (bozuk kare), TCP'de kamera ya bekler ya kendi tamponundan atar — ikisi de dedektörden **gözlenemez**.
2. **Zaman damgası yok.** Kare, kaynaktan okunduğu anı taşımaz; dedektör karar saati `t = idx × stride / fps`
   (işlenen kare sayısı) ve olay zamanı `occurred_at = işlenme anı` (`protocol.enrich_event` → `utc_now_iso()`).
   Bu yüzden gecikmiş kareden üretilen olay "şimdi oldu" diye kaydedilir; gecikme yalnız tahmini `lag_sec` ile görülür.

`BUFFER=0` (mevcut seçenek) birikmeyi önler ama (a) atılan kareleri **saymaz**, (b) `t` hâlâ işlenen kare sayısından
türetildiği için kare atıldıkça karar saati gerçek zamanın gerisinde kalır (bkz. §6.2 — eski PPE kanıtı gerçek zamanda
çok daha uzun süre pencerede kalır), (c) 07-A tahmini `lag_sec` kare atıldığında yanlış "gecikme" gösterir.

Dosya kaynağı (`LoadImagesAndVideos`) senkron okur ve gerçek zamana sabitlenir (`wall0 + t`); kuyruk ve kare kaybı
yoktur. YouTube/HLS ve http(s) kaynaklar **çekme (pull)** kaynaklarıdır: FIFO'da yavaş okunur, içerik canlı kenarın
gerisine düşer (VOD'da sorun değildir).

### 1.2 Ölçümle doğrulama (gerçek okuyucu kodu, sahte çıkarım)

`tools/reliability/freshbench.py`: ayrı süreçte sahte ağ kamerası (HTTP multipart MJPEG, 640×360, 25 fps). Her karenin
**çekim anı** (`time.perf_counter` — Windows'ta sistem geneli QPC; süreçler arası tutarlılık `clockcheck` ile
doğrulandı) ve sıra numarası piksellere blok olarak yazılır; tüketici yükleyiciye güvenmeden **çekim → sonuç** yaşını
ölçer. Ultralytics yolu, kurulu `LoadStreams` sınıfının kaynağı AST ile **birebir** alınarak çalıştırıldı (torch
içe aktarılmadı; tek değişiklik `torch.backends.cudnn.benchmark` atamasının hedefinin saplanması; sınıf SHA-256
`de68764a…5366f47`). "Çıkarım" = bilinen süre uyku.

| Profil (40 sn) | Politika | İşlenen fps | Yaş ms p50 / p95 / p99 / max |
|---|---|---|---|
| slow (25 fps, çıkarım 60 ms; 20 sn ön koşu) | ul_fifo (üretim) | 16.25 | 4006 / 6638 / 6873 / **6931** |
| slow, 40 sn, kamera tamponu sınırsız | ul_fifo (üretim) | 16.30 | 7477 / 13227 / 13739 / **13866** |
| | ul_latest (`BUFFER=0`) | 16.32 | 86 / 104 / 106 / 106 |
| | fresh (bu faz) | 16.35 | 125 / 143 / 145 / **146** |
| slow, 40 sn, kamera tamponu 25 kare (dolunca kamera atar) | ul_fifo | 16.35 | 3424 / 3476 / 3483 / **3491** (kamera 283 kare attı) |
| | fresh | 16.32 | 126 / 144 / 146 / 147 |

Sonuç: **kök neden gerçek okuyucu kodunda doğrulandı** — FIFO'da gecikme, kaynak hızı ile işleme hızı farkıyla
doğrusal büyür (20 sn'de 6.9 sn, 40 sn'de 13.9 sn = 0.34 sn/sn; teorik 0.333) ve FAZ 07-A'nın 14.5 sn'lik sentetik
taban çizgisini yeniden üretir. Kamera tamponu sınırlıysa birikme tampon boyutunda (burada ~3.5 sn) **durur ama
yine saniyeler mertebesindedir** ve kameranın attığı kareler dedektörden görünmez. İşlenen fps üç politikada aynıdır:
kare atmak **kapasiteyi artırmaz**, yalnız hangi karenin işleneceğini değiştirir.

## 2. Mevcut capture / decode / inference mimarisi

| # | Soru | Yanıt |
|---|---|---|
| 1 | Kuyruk nerede? | Kamera işçi sürecinde (`detector.stream_worker`, mp spawn, kamera başına 1 süreç), Ultralytics `LoadStreams` nesnesinin **okuyucu daemon thread'i** (`update`) ile **ana thread** (`model.track(stream=True)` üreteci → `__next__`) arasında, Python listesi `imgs[0]` (≤ 30 kare). |
| 2 | Dolunca? | **Üretici bekler** (`sleep(0.01)`, `grab()` çağrılmaz). Liste düzeyinde kare atılmaz; birikme kaynak/ağ/FFmpeg tamponuna kayar. `BUFFER=0`'da üretici eski kareyi yenisiyle değiştirir (sayaç yok). |
| 3 | Kaynak türüne göre politika? | Yalnız dosya/canlı ayrımı: dosya → senkron (kuyruk yok, gerçek zamana sabit); diğer her şey (RTSP, webcam, YouTube/HLS, http) → aynı `LoadStreams` + `BUFFER`. Bu fazdan önce kaynak türüne özel okuma politikası yoktu. |
| 4 | Zamanlar ölçülebiliyor mu? | Hayır: kare okuma/kuyruğa giriş/çıkış zamanı tutulmuyordu. 07-A yalnız `source_wait_ms` (üreteç bekleme − model aşamaları) ve tahmini `lag_sec` ekledi. |
| 5 | Gecikme neden artıyor? | §1.1: dolu FIFO'da okuma durur, fark birikir; FIFO her zaman en eskiyi verir. |
| 6 | ByteTrack etkisi? | FIFO ardışık kareleri verir (takip için ideal) ama kararlar **eski** sahne üzerindedir. §6. |
| 7 | Olay zamanı / outbox doğru mu? | `occurred_at` = işlenme anı → gecikme kadar **geç** damgalanır (14.5 sn birikmede 14.5 sn hata). Outbox teslim süresi (07-A `delivery_*`) doğru ölçülür ama `created_at` de işlenme anıdır; gözlem→teslim süresi gecikmeyi içermez. |
| 8 | Sağlık yanlışlıkla HEALTHY? | Sürekli aşırı yükte hayır: tahmini `lag_sec` ≥ 2 sn → `lagging` → DEGRADED. Ancak (a) birikme 2 sn'ye ulaşana kadar (25/16.7 fps'te ~6 sn) HEALTHY görünür; (b) `lag_sec` canlıda nominal FPS varsayımına dayalı tahmindir; kamera tarafında kare düşerse yanlış olur; (c) kısa ani yük sonrası FIFO kuyruğu boşalırken eski kare işlenir ama lag ölçüsü buna göre değil işlenen kare sayısına göredir. Kare yaşı ölçülmediği için "bağlı ama işlenen kare eski" durumu doğrudan görülemiyordu. |

Akış (bu faz sonrası):

```
kaynak ─┬─ dosya / YouTube / http / (fresh istenmemiş)  → Ultralytics yükleyici (DEĞİŞMEDİ)  → model.track(stream)
        └─ rtsp / webcam  VE  LIVE_FRAME_POLICY=fresh   → framesource.LiveFrameReader (thread, bekletmez)
                                                           → FreshFrameQueue(kapasite, en eskiyi at, yaş kapısı)
                                                           → model.track(kare, persist=True)  [aynı ByteTrack]
→ eşleştirme + PPEMonitor (karar mantığı DEĞİŞMEDİ) → IncidentTracker → outbox → dashboard
```

## 3. Seçilen backpressure politikası

| Seçenek | Tazelik | Bellek (1080p) | CPU | Kare sürekliliği | Gözlemlenebilirlik | Karar |
|---|---|---|---|---|---|---|
| Mevcut FIFO (`BUFFER=1`) | **Sınırsız** birikme | liste ≤30 × 6.2 MB ≈ 187 MB/kamera + ağ tamponu | kod çözme = işleme hızı (birikme ağda) | Tam (ardışık) | Düşme yok sanılır; yaş ölçülemez | Canlıda güvensiz; dosya/VOD için doğru |
| Yalnız son kare (`BUFFER=0`) | ≤ 1 kare + çıkarım | 1 kare | tüm kareler çözülür | Seyrek | Düşme **sayılmaz**; `t` gerçek zamandan kopar | Tek başına yetersiz |
| Sınırlı kuyruk + en eskiyi at | ≤ kapasite/fps + çıkarım | kapasite kare | tüm kareler çözülür | Kapasite kadar tampon (titreşimi emer) | Sayılır | **Seçildi** |
| Yaş kapısı (tüketimde) | Kaynak donup kuyruk eskirse eski kareyi çıkarıma göndermez | — | ihmal | — | Sayılır | **Seçildi (ek güvenlik)** |

**Seçim: `fresh` = sınırlı kuyruk (varsayılan kapasite 2) + en eskiyi at + yaş kapısı (`LIVE_MAX_FRAME_AGE_SEC`,
varsayılan 1.0 sn) + kare başına host okuma zamanı.** Okuyucu kaynağı hiç bekletmez (birikme ağ/FFmpeg tamponuna
kaymaz). Kapasite 2, normal yükte titreşimi kayıpsız emer (normal profilde 0 düşme) ve aşırı yükte yaşı ~2 kare
süresiyle sınırlar. En küçük güvenli değişiklik olarak Ultralytics'in **yerine değil yanına** eklendi; karar mantığı,
model, eşikler ve tracker ayarları aynı.

Yapılandırma (detector/.env; **varsayılanlar üretim davranışını değiştirmez**):

| Anahtar | Varsayılan | Anlam |
|---|---|---|
| `LIVE_FRAME_POLICY` | `fifo` | `fresh` yalnız açıkça verilirse; geçersiz değer → `fifo` (sessizce agresif moda geçilmez) |
| `LIVE_QUEUE_CAPACITY` | 2 (1–30) | fresh kuyruk kapasitesi |
| `LIVE_MAX_FRAME_AGE_SEC` | 1.0 (0.05–30) | bu yaştan eski kare çıkarıma gönderilmez (bayat) |
| `LIVE_GAP_WARN_SEC` | 1.0 | işlenen iki kare arası host okuma boşluğu bu süreyi aşarsa "süreksizlik" sayılır |
| `FRESH_WINDOW_SEC`, `DROP_WARN_RATIO` | 10 sn, 0.10 | son 10 sn'de yük düşmesi oranı ≥ %10 → `frames_dropped` |

## 4. Live / offline kaynak ayrımı

`framesource.effective_policy`: `fresh` **yalnız** `LIVE_FRAME_POLICY=fresh` VE `protocol.source_kind` ∈ {`rtsp`,
`webcam`} ise. Dosya (`file_source_keeps_all_frames`), YouTube ve diğer http(s) (`source_kind_not_certainly_live` —
VOD veya dosya olabilir) her zaman mevcut sıralı yoldadır. Uygulanmadığında kamera logu bir kez bilgi verir; telemetri
`requested`/`effective`/`reason` alanlarını taşır. Testler: `test_fresh_only_for_certainly_live_sources` (6 tür),
`test_run_once_fresh_not_used_for_file_even_if_configured`, `test_run_once_fifo_default_path_unchanged`,
`test_detector_default_config_is_fifo`. Çevrimdışı değerlendirme (`detector/evaluation/`) dosya yolunu kullanır →
etkilenmez (evaluation testleri tam pakette geçti, §11).

Not: üretim yapılandırması (06-D.1 bulgusu) 2 dosya + 2 YouTube kaynağıdır; `fresh` açılsa bile bu kaynaklara
**uygulanmaz**. Gerçek RTSP kamerası olmadığından politika bu makinede yalnız sahte canlı kaynaklarla sınandı.

## 5. Frame freshness veri sözleşmesi

`framesource.FramePacket` (görüntü + meta):

| Alan | Anlam | Saat |
|---|---|---|
| `camera_id`, `session_id` (= run_id), `instance_id` (telemetri süreç örneği) | Sahiplik | — |
| `seq` | Run içinde kaynaktan okunan kare sırası (stride ile atlananlar dahil) | — |
| `read_mono` | Karenin kaynaktan **okunup çözüldüğü** an (host) — **kamera çekim zamanı DEĞİL** | `time.perf_counter` (QPC, 0.1 µs) |
| `read_wall` | Aynı an, duvar saati — yalnız olayın `occurred_at` değeri için | `time.time` |
| `enq_mono`, `deq_mono`, `depth_at_deq` | Kuyruğa giriş/çıkış, çıkıştaki bekleyen kare | `perf_counter` |
| `source_kind`, `clock = host_monotonic_read` | Ölçüm dayanağı | — |

Neden `perf_counter`: bu Python'da `time.monotonic` = GetTickCount64 (15.6 ms çözünürlük); kare yaşı için yetersiz.
Monotonic ve duvar saati **birbirinden çıkarılmaz**. Telemetri kendi pencere hesapları için ayrı saatini kullanır.

Telemetri `perf.freshness` (`ppe.frame-freshness/1`): `requested/effective/reason`, `max_age_sec`, `queue_capacity`,
`age_at_result_sec` (okuma → karar bitti; n/p50/p95/p99/max, en az örnek kuralı 07-A ile aynı), `age_at_dequeue_sec`,
`current_age_sec`, `last_valid_analysis_at`, `late_results` (sonuç yaşı > sınır), `discontinuities`, `max_gap_sec`,
`window` (son 10 sn düşme oranı, bayat artışı). `fresh` dışı kaynakta tüm yaş alanları **None** (0 değil).

**Bayat kare davranışı:** tüketici kuyruktan alırken yaşı `LIVE_MAX_FRAME_AGE_SEC`'i aşan kareyi çıkarıma göndermeden
atar (`stale_drops`, en büyük bayat yaş). Çıkarım uzun sürdüğü için sonuç anında sınırı aşan kare **atılmaz** (olayı
gizlemek yanlış güvenlik sonucu olurdu); `late_results` sayılır ve `stale_frames` bayrağı kamerayı DEGRADED yapar;
olay gözlem anıyla (`occurred_at = read_wall`) damgalanır, "güncel" iddia edilmez.

**Sınır (dürüstlük):** host okuma yaşı kamera ve ağ tamponunda geçen süreyi **içermez**. `netburst` profilinde
(ağ 2 sn takıldı, sonra kareler topluca geldi) çekim→sonuç yaşı tek karede 1982 ms'ye çıktı, host yaşı ise küçük
kaldı; kapasite 2 kuyruk patlamanın 46 karesini attı ve 1 sn içinde güncel kareye dönüldü. Gerçek çekim yaşı ancak
kamera zaman damgası (RTSP RTCP/NTP eşlemesi) veya ekran-saati yöntemiyle (07-B §5) ölçülebilir — **NOT_TESTED**.

## 6. Tracking ve PPE karar güvenliği

### 6.1 Analiz (kod)

| Soru | Bulgu |
|---|---|
| Atlanan kareler takip kimliğini etkiliyor mu? | ByteTrack kayıp izi `track_buffer=30` **işlenen kare** boyunca tutar (zaman değil). Kare atıldığında iki işlenen kare arası hareket büyür; IoU eşleşmesi yürüme hızında korunur (gerçek ByteTrack testi: her kare ve her 3. kare → tek kimlik). Büyük sıçramada (uzun kesinti + hızlı hareket) yeni kimlik verilir — FIFO'da da örtmede olan davranış. |
| Kare-sayısı süreleri gerçek zamanla uyumsuz mu? | **Evet, kare atılırsa.** PPEMonitor `WINDOW_SEC=4`, `MIN_SPAN_SEC=2`, `REALERT_SEC=3`, `STALE_SEC=10` saniyedir ama `t` işlenen kare sayısından türetilirse kare atıldıkça "saniye" uzar. `fresh`'te `t` = host okuma zamanı (run başına göre) → pencereler gerçek zamanda. |
| Eski PPE kanıtı yeni kareye taşınabilir mi? | Kare-sayısı saatiyle **evet** (5 fps işlenen akışta 4 sn'lik pencere gerçekte 20 sn). Test `test_old_evidence_expires_in_real_time_with_host_time_base`: baret 6. sn'de çıkarılınca host saatiyle ihlal ~9.2 sn'de başlar; aynı karelerle sayaç saati ~22 sn'de başlatırdı. `fresh` bunu önler. |
| Kısa gecikmede yanlış "baretsiz"? | Karar kuralı değişmedi: `MIN_OBS=8` güvenilir gözlem + `MIN_SPAN` + `ENTER_RATE`. Atlanan kareler gözlem sayılmaz (`test_flicker_not_amplified_by_drops_min_obs_enforced`); daha az gözlemle karar **verilmez** (ANALIZ kalır), yani kapsam düşer, kesinlik düşmez. |
| Büyük zaman boşluğu? | Pencere gerçek zamanda boşalır; yeni `MIN_OBS` gözlem olmadan olay üretilmez (`test_gap_longer_than_window_needs_fresh_evidence…`). **Kalan risk:** kişinin gösterilen durumu (UYGUN/İHLAL) yeni kanıt gelene kadar önceki kararı gösterir (mevcut davranış; olay üretmez). Telemetri süreksizliği sayar (`discontinuities`, `max_gap_sec`). Tracker sıfırlanmaz: sıfırlamak kimliği kesin değiştirir (mükerrer incident riski artar). |
| Örtme / kısmi görünürlük ağırlaşır mı? | İşlenen kare hızı düşerse (kapasite yetersiz) aynı gerçek sürede daha az gözlem → ANALIZ süresi uzar. Bu FIFO'da da aynı işleme hızında olur; fark, `fresh`'in eski kareleri değil güncel kareleri değerlendirmesidir. |
| Aynı ihlal iki kez? | Yeni kimlik → yeni pid → PPEMonitor yeni kişi → yeni incident mümkün (eski incident `stale` ile **end üretilmeden** kapanır). FIFO'da da örtme ile olur; `fresh` hızlı harekette sıklaştırabilir. Gerçek modelle ölçülmedi → **NOT_TESTED**, FAZ 07-B'ye kabul ölçütü olarak eklendi. Çözümü (yeniden tanıma / incident birleştirme) tracker/incident mimarisi değişikliğidir → bu fazda yapılmadı. |

### 6.2 Uygulanan güvenli kontroller (karar mantığı değişmedi)

1. `fresh`'te karar saati `t` = host okuma zamanı (FIFO/dosyada değişmedi).
2. `occurred_at` = gözlem anı (`read_wall`) yalnız `fresh`'te; FIFO'da işlenme anı (önceki gibi).
3. Bayat kare çıkarıma gitmez; geç sonuç gizlenmez, işaretlenir.
4. Süreksizlik sayılır; tracker/monitor sıfırlanmaz (gerekçe yukarıda).
5. Snapshot, kararın verildiği aynı kareden alınır (`test_run_once_fresh_event_occurred_at_is_observation_time_and_snapshot_matches`).

**BLOCKED değil, NOT_TESTED:** gerçek model + gerçek hareketle kimlik değişimi/mükerrer incident oranı (FIFO ↔ fresh)
FAZ 07-B'de ölçülmeli; karşılaştırma yapılmadan üretimde `fresh` açılmamalı.

## 7. Frame accounting

`perf.accounting` (yalnız sayılar, süreç örneğine ait; yeniden bağlanmada aynı örnekte birikir, yeniden başlatmada
yeni `instance_id` ile sıfırdan başlar — eski/yeni süreç birleştirilmez):

| Alan | fresh | FIFO canlı | Dosya |
|---|---|---|---|
| `source_frames_observed` (= `frames_decoded`: FFmpeg `grab` paket okur ve çözer) | sayılır | None | türetilir |
| `frames_retrieved` (BGR'ye dönüştürülen, stride sonrası) | sayılır | None | = işlenen |
| `stride_skips` (bilinçli) | sayılır | None (07-A tahmini `skipped_stride` ayrı) | türetilir |
| `queue_overflow_drops` / `stale_drops` (yük) | sayılır | **None** (gözlenemez) | 0 |
| `submitted_to_inference` / `processed_ok` | sayılır | = işlenen | = işlenen |
| `decode_failures` | sayılır | None | None |
| `upstream_drops` (FFmpeg/soket/kamera) | **None + `not_observable_ffmpeg_socket_camera`** | None | 0 |
| `queue_depth_now`, `backpressure_sec`, `backpressure_active` | sayılır | None | None |

Denge: `frames_retrieved = submitted + overflow + stale + (kuyrukta/işlemde ≤ kapasite+1)` — testli ve Profil A'da
denetlenir. Geri basınç süresi = ardışık düşmeler arası ≤ 1 sn olan aralıkların toplamı (spike profilinde 10.0 sn =
yük artışının süresi). Kare yaşı p50/p95/p99 ve kuyruk derinliği 07-A en az örnek kuralıyla.

## 8. Health / dashboard entegrasyonu

Yeni bayraklar (yalnız `fresh` canlı kaynakta, `state=connected` iken):

| Bayrak | Koşul | Supervisor | Dashboard |
|---|---|---|---|
| `stale_frames` | Son 10 sn'de bayat kare atıldı **veya** son sonucun yaşı `LIVE_MAX_FRAME_AGE_SEC`'i aştı | `ok` + severity `degraded` → etiket **degraded** | DEGRADED, "Kamera bağlı ancak işlenen görüntüler çok eski; eski kareler analiz edilmeden atlandı. Bu sürede ihlal tespiti güncel değil." |
| `frames_dropped` | Son 10 sn'de yük düşmesi / çıkarılan kare ≥ %10 | aynı | DEGRADED, "…analiz kapasitesi görüntü hızına yetişmiyor; karelerin bir kısmı değerlendirilmeden atlanıyor (izleme kapsamı düştü)." |
| `lagging` (mevcut) | `fresh`'te **ölçülen** sonuç yaşı ≥ `LAG_WARN_SEC` (2 sn) | aynı | mevcut metin |

Durum ayrımı: güncel analiz → HEALTHY; bağlı ama gecikiyor → DEGRADED/`lagging`; bağlı ama işlenen kareler eski →
DEGRADED/`stale_frames`; bağlı ama kapsam düştü → DEGRADED/`frames_dropped`; bağlantı koptu → DISCONNECTED; işçi yeniden
başlıyor → RESTARTING; ölçüm alınamıyor → UNKNOWN / "Ölçüm yok" (FAZ 06-A/B). Öncelik: no_signal > frozen > stalled >
stale_frames > lagging > frames_dropped.

Kamera Sağlığı kartına tek satır eklendi — **"Kare tazeliği"**: `kare yaşı 0.18 sn (p95 0.24) · atlanan kare %34
(son 10 sn) · 2 eski kare atıldı · Ölçüldü (3 sn önce)`. FIFO canlıda "Ölçülemiyor (sıralı işleme kuyruğu; işlenen
karenin yaşı bilinmiyor)", dosyada "Kayıtlı video (canlı görüntü değil)", veri yokken "Ölçüm yok" — 0 veya "güncel"
gösterilmez. "Son başarılı görüntü işleme" satırı (mevcut) son analizin zamanıdır; `fresh`'te işlenen her kare yaş
kapısından geçmiştir. Canlı izleme karosu durum metnine "eski kareler analiz edilmeden atlandı" / "karelerin %X'i
atlanıyor" eklendi. API: `/api/health/cameras[/{id}]` kamera başına `frame_freshness` (viewer/supervisor/admin, kamera
kapsamı aynı; teknik ayrıntı yalnız admin). Beyaz liste: `observability.sanitize_health` yalnız 4 sayı + 1 sabit sözlük
alanı (`frame_policy`) + 2 bayrak kabul eder.

## 9. Eski / yeni performans karşılaştırması

**Fiziksel kapasite değişmedi.** Tüm profillerde işlenen kare/sn politikalar arasında aynıdır (±%1). `fresh` yalnız
işlenen karenin **güncel** olmasını sağlar; kapasite yetmezse kareler değerlendirilmeden atlanır, sayılır ve kamera
DEGRADED (`frames_dropped`) görünür. Gerçek kamera ve CUDA performansı hakkında çıkarım YAPILMAZ.

### 9.1 freshbench — gerçek okuyucu kodu, çekim→sonuç yaşı (ms), 640×360 MJPEG, 40 sn (ısınma 3 sn hariç)

Kamera tamponu sınırsız (cb=0) aksi belirtilmedikçe. fresh: kapasite 2, yaş sınırı 1.0 sn.

| Profil | Yük | Politika | İşlenen fps (kamera başı) | Yaş p50 / p95 / p99 / max | fresh: taşma / bayat / çözme hatası |
|---|---|---|---|---|---|
| normal | çıkarım 20 ms | ul_fifo | 25.0 | 46 / 64 / 66 / 67 | gözlenemez |
| | | ul_latest | 24.3 | 45 / 63 / 65 / 139 | gözlenemez |
| | | **fresh** | 25.0 | **25 / 26 / 27 / 34** | 0 / 0 / 0 |
| slow | 60 ms | ul_fifo | 16.3 | 7477 / 13227 / 13739 / 13866 | — |
| | | **fresh** | 16.35 | **125 / 143 / 145 / 146** | 346 / 0 / 0 |
| slow_stride2 | stride 2, 100 ms | ul_fifo | 9.88 | 4590 / 8053 / 8362 / 8439 | — |
| | | **fresh** | 9.88 | **225 / 261 / 265 / 266** | 104 / 0 / 0 |
| multi2 | 2 kamera, paylaşılan "GPU" 30 ms | ul_fifo | 16.0 | 7663–7807 / 13681–13711 / … / 14342–14373 | — |
| | | **fresh** | 16.0 | **127 / 145 / 147 / 153–161** | 357–360 / 0 / 0 |
| multi4 | 4 kamera, paylaşılan "GPU" 20 ms | ul_fifo | 11.7–11.9 | 11251–11460 / ~20100 / ~20900 / **20967–21186** | — |
| | | ul_latest | 11.8 | 109 / 127 / 129 / 162–191 | — |
| | | **fresh** | 11.7–11.9 | **149 / 167 / 169 / 169–219** | 524–528 / 0 / 0 |
| multi4, cb=25 | aynı | ul_fifo | 11.8 | ~4370 / ~4490 / … / 4516–4615 (kamera ~460 kare attı) | — |
| | | **fresh** | 11.8 | 149 / 167 / 169 / 169–231 | 526 / 0 / 0 |
| spike | 20 ms → 150 ms (10–20. sn) → 20 ms | ul_fifo | 24.98 | 66 / 6651 / 7257 / 7412; **toparlanma 8 sn** | — |
| | | ul_latest | 19.8 | 47 / 174 / 191 / 195; toparlanma < 1 sn | — |
| | | **fresh** | 20.4 | 25 / 214 / 231 / 236; **toparlanma < 1 sn**, geri basınç 10.0 sn | 185 / 0 / 0 |
| freeze | kamera 15–18. sn donar | üçü | 22.3–23.2 | normal ile aynı; sıra boşluğu 76 kare (donma) | 0 / 0 / 0 |
| stall_slow | 14.5. sn'de 1.5 sn çıkarım + kamera donar | ul_fifo | 22.85 | 46 / 64 / 66 / 1531 | — |
| | | **fresh** | 22.85 | 25 / 26 / 26 / 1505 (geç sonuç; işaretlenir) | 0 / **1** / 0 |
| netburst | ağ 15–17. sn takılır, sonra topluca | ul_fifo | 24.98 | 48 / 1140 / 1845 / 2021 | — |
| | | ul_latest | 23.1 | 45 / 63 / 64 / 414 | — |
| | | **fresh** | 23.85 | 25 / 26 / 27 / **1982** (§5 sınır: host yaşı ağ gecikmesini görmez) | 46 / 0 / 0 |
| corrupt | her 50. JPEG'in 2/3'ü bozuk | üçü | 24.3–25.0 | normal ile aynı | 0 / 0 / **0** |
| disconnect | 20. sn'de kamera kapanır | ul_fifo / ul_latest | 12.2–12.5 | normal; **1 siyah kare** üretildi ve işlendi | — |
| | | **fresh** | 12.5 | normal; siyah kare yok, okuyucu `read_failed` ile biter | 0 / 0 / 0 |
| long (300 sn) | 60 ms | **fresh** | 16.33 | 126 / 144 / 145 / 147 (sabit) | 2600 / 0 / 0 |

Notlar: (1) Normal yükte de `fresh` ~20 ms daha taze: Ultralytics `__next__` liste boşken `1/fps` uyuyarak yoklar;
`fresh` koşul değişkeniyle hemen uyanır. (2) `corrupt`: FFmpeg MJPEG çözücüsü yarısı bozuk JPEG'den de kare
üretir (gri bölge); hiçbir politika bunu "çözme hatası" olarak göremez — bozuk/yarım kare algılama **NOT_TESTED /
kapsam dışı** (07-A `no_signal`/`frozen` yalnız tek renk ve donmuş kareyi yakalar). (3) `stall_slow`: işlenmekte olan
karenin sonucu 1.5 sn gecikti (gizlenmez, `late_results` + `stale_frames`); kuyrukta bekleyen eski kare çıkarıma
**gönderilmedi** (bayat = 1). (4) `ul_latest` yaş olarak `fresh`'ten ~40 ms iyidir (kapasite 1 ↔ 2) ama düşmeleri
saymaz ve dedektörde `t`'yi bozar (§1.1) — bu nedenle tek başına seçilmedi.

### 9.2 Profil A — gerçek supervisor + camwatch + telemetri + outbox + DurableSender (sahte işçi, origin=synthetic)

25 fps kaynak, olay 25 karede bir, sahte ingest 127.0.0.1. `fresh` = gerçek `framesource.LiveFrameReader`.

| Senaryo | Kamera | Politika | Pencere FPS p50 | Gecikme / yaş (sn) | Muhasebe (çıkarılan / işlenen / taşma / bayat) | Bayraklar | Olay yazılan / ulaşan / eksik | Sonuç |
|---|---|---|---|---|---|---|---|---|
| overload (stride 1, 60 ms) — **07-A taban çizgisi** | 1 | fifo | 16.45 | **lag 12.35 (son örnek, artıyor)** tahmini zaman çizelgesi | gözlenemez / 660 / — / — | `lagging` | 26 / 26 / 0 | PASS (yeniden üretildi) |
| overload | 1 | **fresh** | 16.45 | yaş p50 0.121, p95 0.140, p99 0.144, **max 0.170** (ölçüldü) | 1003 / 663 / 339 / 0; geri basınç 39.8 sn | `frames_dropped` | 26 / 26 / 0 | PASS |
| overload | 4 | **fresh** | 16.47–16.49 | max 0.144–0.150 | ~1000 / 660 / 337 / 0 (her kamera) | `frames_dropped` | 104 / 104 / 0 | PASS |
| steady (stride 2, 20 ms) | 1 / 2 / 4 | **fresh** | 12.44–12.46 | p95 0.025, max ≤ 0.055 | çıkarılan = işlenen, taşma 0 | yok (HEALTHY) | 9 / 40 / 80, eksik 0 | PASS |
| worker_restart (cam1 20. sn) | 2 | **fresh** | 12.43–12.46 | p95 0.025 | cam1: 2 ayrı örnek (240 + 488), cam2: 1 örnek | yok | 59 / 59 / 0 | PASS |
| detector_crash (30. sn) | 2 | **fresh** | 12.43–12.44 | p95 0.025 | her kamera 2 örnek, sayaçlar ayrı | yok | 56 / 56 / 0 | PASS |
| supervisor_restart (30. sn) | 2 | **fresh** | 12.42–12.46 | p95 0.025 | her kamera 2 örnek | yok | 56 / 56 / 0 | PASS |

Profil A denetimleri (`perfbench.fresh_checks`): muhasebe dengesi (çıkarılan − işlenen − taşma − bayat ∈ [0,
kapasite+2]), yukarı akış düşmesi iddia edilmiyor (None), yaş ≤ sınır + çıkarım + 0.1 sn, aşırı yükte `frames_dropped`
(HEALTHY değil), normal yükte bayrak yok, gecikme dayanağı `host_frame_age`. Hepsi PASS. Yeniden başlatmalarda eski ve
yeni süreç sayaçları ayrı `instance_id` serileri olarak raporlandı (birleştirilmedi). Ham veri:
`tools/reliability/output/20261123T01*_perfA_*`, `*_fresh_*` (Git dışı).

**Kabul gerekçesi.** Hedef rastgele bir sayı değil: `fresh`'te beklenen tavan = kuyruk kapasitesi × kare aralığı +
bir çıkarım süresi + döngü yükü (overload: 2 × 40 + 60 + ~10 ≈ 150 ms) — ölçülen p99 145 ms, max 146–170 ms bununla
uyumlu. FIFO'da beklenen = süre × (1 − kapasite/kaynak) → 40 sn'de ~13.3 sn; ölçülen 13.9 sn. Azalma ~95 kat; kare
atma bedeli açıkça raporlanır (overload'da çıkarılan karelerin %34'ü değerlendirilmedi).

## 10. RAM / CPU maliyeti

| Kalem | FIFO (`BUFFER=1`) | fresh | Kaynak |
|---|---|---|---|
| Kare tamponu (aşırı yükte) | liste 30 kare: 640×360'da ~21 MB/kamera (ölçülen fark: 1 kamera 70.9 ↔ 52.6 MB, 4 kamera 136.6 ↔ 65.9 MB RSS); **1080p'de ~187 MB/kamera** (30 × 6.2 MB, hesap) | kapasite 2 + işlenen 1 → 1080p'de ~19 MB | freshbench RSS + hesap |
| Ağ/kamera tamponu | sınırsız birikme (kameraya bağlı; gözlenemez) | yok (okuyucu bekletmez) | §1 |
| Kod çözme CPU | aşırı yükte işleme hızında çözer, fazlası ağda bekler | **her kareyi çözer** (atılacak olsa da) → aşırı yükte daha fazla: 25 vs 16.7 kare/sn = +%50 çözme; 1080p25'te ~0.35 → ~0.23 çekirdek (B1) yerine 0.35 (≈ **+0.12 çekirdek/kamera**, hesap) | 07-A B1 |
| Süreç CPU (ölçülen) | 3.1–9.4 % | 3.1–15.6 % | psutil, 0.5 sn örnek; Windows süreç zamanı 15.6 ms tıkla nicemlenir → fark çözünürlük içinde, **kesin değil** |
| Telemetri | — | kare başına 1 deque ekleme + sayaç örneği; okuyucu sayacı kilit altında | 07-A kare başı < 1 ms testi geçti |
| 300 sn uzun koşu | — | RSS 52.6 MB sabit, yaş sabit | long |
| GPU çıkarım yükü | aynı (işlenen kare sayısı aynı) | aynı | §9 |

## 11. Test sonuçları

| Paket | Sonuç | Yeni / değişen |
|---|---|---|
| `detector` pytest (tam) | **747 passed** (önce 714) | `tests/test_frame_freshness.py` (32): kuyruk taşması/en eskiyi at, bayat kapısı, kapanış, geri basınç süresi, okuyucu stride/çözme hatası/bitiş (siyah kare yok), monotonic okuma, yavaş tüketicide okuyucu bloke olmaz, politika varsayılanı + geçersiz değer, kaynak türü yalıtımı (6), dedektör varsayılanı fifo, muhasebe dengesi + yeniden bağlanmada birikim + yeni örnekte sıfır, FIFO'da gözlenemez (0 değil), düşme/bayat bayrakları, süreksizlik, gizli bilgi yok, run_once fresh (aşırı yük, sıra/tekrar yok, muhasebe, yaş sınırı), karar saati gerçek zaman, `occurred_at` = gözlem anı + snapshot aynı kareden, dosyada fresh uygulanmaz, varsayılan FIFO yolu değişmedi, PPE: eski kanıt gerçek zamanda düşer / boşlukta yeni kanıt şart / MIN_OBS korunur, **gerçek ByteTrack**: kare atlamada kimlik korunur, büyük sıçramada yeni kimlik (belgelenmiş risk). `test_supervisor_health.py` +1 (yeni bayraklar → degraded). `test_telemetry.py` compact sözleşmesi +5 alan. |
| `tools/reliability` (perfmon, soak_stop, rel_image, steelbench, freshbench) | **60 passed, 1 skipped** | `test_freshbench.py` (5): piksel damgası, LoadStreams birebir alma, kurtarma süresi, perfmon beyaz listesi, perfbench fresh denetimleri |
| `dashboard` pytest (izole PostgreSQL) | **657 passed** (önce 639) | `tests/test_frame_freshness_health.py` (18): beyaz liste, DEGRADED eşlemesi (ingest + supervisor), satır nitelikleri, rol kapsamlı API + gizli bilgi |
| UI `--ui-health` (Edge) | **22/22 PASS** (ekran görüntüleri incelendi: masaüstü + 390 px) | +1 kontrol: "Kare tazeliği" |
| UI `--ui`, `--ui-live`, `--ui-cams` | **42/42, 153/153, 17/17 PASS** | regresyon |
| Profil A (gerçek supervisor) | **8/8 PASS** | §9.2 |
| freshbench | 13 profil koşusu tamamlandı; ilk koşuda 4 profil RAM nedeniyle **BLOCKED** (kullanılabilir RAM < 500 MB, koruma çalıştı), RAM boşalınca yeniden koşuldu | §9.1 |
| `secret_audit.py --prod-root ppe-split-main` | **PASS** (izli 286 dosya + geçmiş, kanıt çıktıları, test container'ları) | — |

İstenen regresyon kalemleri: FIFO baseline (Profil A + freshbench), queue overflow, drop-oldest, frame age,
monotonic timestamp, source type isolation, offline video integrity (dosya yolu + evaluation testleri tam pakette),
stride, worker restart, session isolation (instance_id), heartbeat freshness / camera health mapping (supervisor +
dashboard), ByteTrack discontinuity (gerçek BYTETracker), PPE decision safety, incident deduplication (mevcut
`test_run_once` + IncidentTracker testleri değişmeden geçti; yeni kimlik riski §6), outbox delivery (Profil A eksik 0),
snapshot bütünlüğü, secret audit, çoklu kamera yükü — hepsi yukarıdaki paketlerde.

Ana PostgreSQL'e bağlanılmadı (dashboard testleri yalnız `isolated_dashboard_tests.py` ile geçici küme); üretim
`.env`/outbox/DB/container'lara dokunulmadı; başka projelerin süreç ve container'ları durdurulmadı.

## 12. BLOCKED / NOT_TESTED

| Madde | Durum | Neden / ne gerekir |
|---|---|---|
| Gerçek RTSP kamerayla `fresh` | **BLOCKED** | Cihaz yok. Sahte HTTP-MJPEG ve sahte canlı kaynak kullanıldı; RTSP/UDP paket kaybı, H.264 GOP ve kamera tamponu davranışı farklı olabilir. |
| Gerçek YOLO/CUDA ile `fresh` (çıkarım süresi, `model.track` kare başı ek yükü) | **BLOCKED** | RAM (07-B kapısı). Kare başı `model.track(ndarray)` çağrısının akış moduna göre ek yükü ölçülmedi. |
| Gerçek hareketle kimlik değişimi / mükerrer incident oranı (FIFO ↔ fresh) | **NOT_TESTED** | Gerçek model + etiketli video gerekir (07-B kabul ölçütü). |
| Kamera çekim anına göre gerçek yaş (RTCP/NTP, ekran-saati) | **NOT_TESTED** | Host okuma yaşı ağ/kamera tamponunu görmez (netburst bulgusu). |
| Bozuk/yarım kare algılama | **NOT_TESTED / kapsam dışı** | FFmpeg bozuk JPEG'den de kare üretir; çözme hatası sayılmaz. |
| YouTube canlı yayın (HLS) için `fresh` | **Bilerek uygulanmadı** | Tür VOD/canlı ayırt edilemiyor; agresif kare atmaya otomatik geçilmez. |
| Kod çözme CPU farkının ölçümü | **Tahmini** | Süreç CPU örneklemesi 15.6 ms tıkla nicemlenmiş; fark hesapla verildi (§10). |
| 24 saatlik soak, macOS/Linux | **NOT_TESTED** | Kapsam dışı; başlatılmadı. |
| FIFO'da kare yaşı | **Ölçülemez (tasarım)** | FIFO canlı kamerada yaş "Ölçülemiyor"; kamera HEALTHY görünebilir (yalnız tahmini `lagging` ≥ 2 sn DEGRADED yapar) — 07-A davranışı, değişmedi. |

## 13. Production GO / NO-GO

| Karar | Gerekçe |
|---|---|
| **GO** — kodun `integration/faz-01`'e alınması | Varsayılan `fifo`; varsayılan yol testlerle aynı (`test_run_once_fifo_default_path_unchanged`, mevcut 714 test); yeni alanlar FIFO'da None; sağlık bayrakları yalnız `fresh`'te üretilir. |
| **NO-GO** — üretimde `LIVE_FRAME_POLICY=fresh` | §12: gerçek RTSP + gerçek model ile gecikme, kimlik değişimi ve mükerrer incident karşılaştırması yok. Ayrıca üretim kaynakları (2 dosya + 2 YouTube) zaten `fresh` kapsamında değil. |
| **NO-GO** — eşiklerin üretim standardı sayılması | `LIVE_MAX_FRAME_AGE_SEC=1.0`, kapasite 2, `DROP_WARN_RATIO=0.10`, `LIVE_GAP_WARN_SEC=1.0` **test ortamı başlangıç değerleridir** (normal yükte 0 düşme, aşırı yükte p99 ~145 ms ölçüldü). İSG/işletme onayı yok. |

Değişmeyenler: `best.pt`, `CONF`/IMGSZ, model mimarisi, ByteTrack ayarları, PPEMonitor eşikleri ve kuralı,
IncidentTracker, kimlik bilgisi deposu, migration 0007/0008, snapshot retention, üretim dashboard'u/DB/`.env`, gerçek
kamera yapılandırması, supervisor üretim etkinleştirmesi (yok).

## 14. Git

Dal `integration/faz-01`, başlangıç `d122b22`. Ayrı dal değerlendirmesi: değişiklik varsayılan kapalı, eklemeli ve
karar mantığını değiştirmiyor (yalnız açıkça etkinleştirildiğinde karar saati ve `occurred_at` kaynağı); kullanıcı
talimatı gereği mevcut dalda, kod + test + rapor **tek commit** (SHA: `git log -1 --format=%H --
docs/productization/PHASE_07A1_FRAME_FRESHNESS_REPORT.md`). Push/PR/merge yok. Ham ölçüm verisi Git dışı
(`tools/reliability/output/`).

| Dosya | Değişiklik |
|---|---|
| `detector/framesource.py` (yeni) | Politika yapılandırması, kaynak türü kapısı, `FramePacket`, `FreshFrameQueue`, `LiveFrameReader` |
| `detector/detector.py` | `LIVE_CFG`; `run_once` politika seçimi, `open_live_reader`, `fresh_track`; `_process` karar saati / gözlem anı / tazelik ölçümü (yalnız fresh) |
| `detector/protocol.py` | `enrich_event(observed_at=None)`, `utc_iso` (varsayılan davranış aynı) |
| `detector/telemetry.py` | `perf.freshness`, `perf.accounting`, `stale_frames`/`frames_dropped` bayrakları, compact +5 alan |
| `detector/supervisor.py` | `SIGNAL_FLAGS` +2 |
| `dashboard/observability.py`, `camhealth.py`, `static/index.html` | Beyaz liste, eşleme/kategoriler, `frame_freshness`, "Kare tazeliği" satırı, Türkçe metinler |
| `tools/reliability/freshbench.py` (yeni), `perfbench.py`, `perfmon.py` | Karşılaştırma aracı; Profil A `--policy fresh` + denetimler; beyaz liste |
| Testler | `detector/tests/test_frame_freshness.py`, `fake_detector.py` (fresh modu), `conftest.py`, `test_supervisor_health.py`, `test_telemetry.py`; `dashboard/tests/test_frame_freshness_health.py`, `tests/ui/*`; `tools/reliability/test_freshbench.py` |

## 15. FAZ 07-B hazırlık durumu

07-B **başlatılmadı** (onay gerekir; RAM kapısı: 1 kamera ≥ 2.6 GB boş RAM). 07-B planına eklenmesi önerilen ölçütler
(plan dosyası bu fazda değiştirilmedi):

1. Aynı gerçek video/RTSP akışında `fifo` ↔ `fresh` (kapasite 2, sınır 1.0 sn): işlenen fps, `age_at_result` p95/p99,
   `frames_dropped` oranı, `model.track` kare başı ek yükü (akış moduna göre).
2. Kimlik değişimi sayısı ve aynı kişi için mükerrer `start` (incident) oranı; ANALIZ süresi; baretsiz olay sayısı
   (yanlış alarm artışı olmamalı).
3. Ekran-saati yöntemiyle gerçek çekim→sonuç yaşı (host okuma yaşıyla farkı = kamera/ağ tamponu).
4. Gerçek RTSP (TCP ve UDP) ile kamera tamponu davranışı; bozuk kare oranı.
5. Ancak bunlar geçerse üretim için `LIVE_FRAME_POLICY=fresh` önerisi ve İSG onaylı eşikler.
