# FAZ 07-A.2 — Akış zamanlama bütünlüğü ve tespit güvenliği

Tarih: 2026-11-23 · Dal: `integration/faz-01` (başlangıç `286e529`) · Ortam: aynı dizüstü (Windows 11, Python 3.12.6,
OpenCV 4.10.0 + FFmpeg, Ultralytics 8.4.183, ffmpeg CLI 9.0.2 (gyan.dev, winget; yalnız benzetim kaynağı)). **Gerçek YOLO/CUDA ve gerçek RTSP çalıştırılmadı.**

**Özet.** Bu fazda yeni performans mimarisi kurulmadı; canlı tazelik ölçümünün yanıltıcı güvenlik sonucu
üretme yolları kapatıldı. Yedi zaman kavramı ayrıldı ve belgelendi; **kamera çekim anı hiçbir kaynakta bilinmediği için
çekim→analiz gecikmesi her yerde açıkça `unknown`** (telemetri, API, ekran). Gerçek PTS'li H.264 benzetiminde host'un
ölçtüğü kare yaşı **21 ms** iken gerçek çekim→sonuç yaşı **704 ms** (kodlama/akış tamponu), sabit 1.5 sn ağ
gecikmesinde **2204 ms** idi — host yaşı hiçbirini görmez. Kaynak PTS'i (OpenCV `CAP_PROP_POS_MSEC`) yalnız doğrulanırsa
**göreli** varış gecikmesi için kullanılır: 2 sn ağ takılmasını gerçek değere **≤ 4 ms** hatayla ölçtü ve `stale_frames`
ile kamerayı DEGRADED yapar; sabit gecikmeyi göremediği açıkça belirtilir. Kaynak tarafı kare kaybı PTS boşluğundan
alt sınır olarak sayılır (100 atlamanın 98'i). Gerçek kod çözücü yoklaması: kesik/bozuk JPEG ve bozuk H.264 paketleri
**hata vermeden** çözülüyor (canlı bozulmada 981 karenin 157'si görsel bozuk, `decode_failures = 0`) — görsel bozulma
algılandığı iddia edilmedi; tespit edilebilenler (çözünürlük değişimi, PTS sıçraması/boşluğu, donmuş tekrar, kopma)
güvenli ele alındı. Sağlık ekranı bağlantı / analiz / host tazeliği / çekim gecikmesi kanıtını ayrı gösteriyor
("Ölçüm kapsamı"); yeni bayraklar supervisor yeniden başlatmasını tetiklemez. Model olmadan tracker/incident güvenlik
testleri geçti (kimlik değişiminde kanıt taşınmıyor, ağır düşmede kişi ANALIZ kalıyor, negatif süre yok). Testler:
dedektör **782**, araçlar 60+1 atlanan, dashboard **667**, UI 22/42/17/153, Profil A 3/3 PASS, secret audit PASS.
Varsayılanlar (`LIVE_FRAME_POLICY=fifo`) değişmedi. **Gerçek RTSP/CUDA BLOCKED; üretimde `fresh` NO-GO.**

---

## 1. Başlangıç durumu

- HEAD `286e529` (FAZ 07-A.1), çalışma ağacı temiz; `ppe-split-main` (github-main `2cfdf06`, kullanıcının 8 WIP dosyası)
  dokunulmadı.
- 07-A.1'in raporladığı sayılar (dedektör 747, dashboard 657) eski kanıt kabul edildi; bu fazın sonuçları §7'de yeniden
  koşulmuş testlerdir.
- 07-A.1'de açık bırakılanlar: host okuma yaşı ağ/kamera gecikmesini görmez (`netburst`); bozuk kare algılanmaz;
  FIFO canlıda kare yaşı ölçülemez; kimlik değişimi/mükerrer incident gerçek modelle ölçülmedi.

## 2. Zaman damgası mimarisi

Yedi zaman kavramı ve sistemdeki karşılığı (hiçbiri diğerinin yerine kullanılmaz):

| # | Kavram | Sistemde | Saat | Güvenilirlik |
|---|---|---|---|---|
| 1 | Kamera sensörünün gerçek çekim anı | **YOK** — `capture_time = None`, `capture_time_basis = unknown_no_device_timestamp` | — | **UNKNOWN** (hiçbir desteklenen kaynak vermez) |
| 2 | Kaynağın doğrulanabilir zaman damgası | `src_pts_ms` = OpenCV `CAP_PROP_POS_MSEC` (akış PTS'i; RTSP'de RTP zaman damgasından). **Göreli** medya zamanı, duvar saati değil | kaynağın medya saati | Yalnız doğrulanırsa (`SourceClock`: sonlu, 0 ≤ PTS < 1e10 ms, artan, host'tan > 2 sn hızlı sıçramıyor; 10 ardışık geçerli → `source_pts`). MJPEG'de OpenCV ≈ −7.7e15 döndürür → `unavailable` |
| 3 | Host'un kareyi aldığı an | `read_mono` (süre hesabı), `read_wall` (yalnız olay tarihi) | `perf_counter` / `time.time` | Ölçüldü; kamera + ağ + kodlama/çözme tamponu **dahil değil** |
| 4 | Kuyrukta bekleme | `deq_mono − read_mono` (`age_at_dequeue_sec`) | `perf_counter` | Ölçüldü (fresh); FIFO'da yalnız kuyruk derinliği → birikmenin **alt sınırı** (`queue_backlog_min_sec`) |
| 5 | Çıkarım | `r.speed` (preprocess/inference/postprocess), ByteTrack sarmalayıcı | `perf_counter` | Ölçüldü (07-A) |
| 6 | Incident kararı | PPEMonitor `t` (fresh: host okuma zamanı, run başına göre, **monoton** — §5); olay `occurred_at` | `perf_counter` / UTC | `occurred_at` fresh'te gözlem (host okuma) anı, FIFO'da işlenme anı — ikisi de **çekim anı değil** |
| 7 | Outbox yazımı / dashboard alımı | outbox `created_at` (UTC), `persist_ms`/`ack_ms`/`delivery_*` (07-A), dashboard `ingested_at` | UTC / `perf_counter` | Ölçüldü; dedektör ve dashboard saatleri birbirinden çıkarılmaz |

Kural: **süreler** her zaman tek bir monoton saatle (`perf_counter`), **olay tarihleri** UTC duvar saatiyle. Duvar
saati değişirse süreler etkilenmez, `occurred_at` duvar saatini izler (`test_wall_clock_jump_changes_observation_time_but_not_ages`).
Worker yeniden başlarsa yeni okuyucu, yeni PTS tabanı ve yeni `instance_id` ile başlar; eski kareler/sayaçlar taşınmaz.

**API/sözleşme:** olay şeması ve `occurred_at` biçimi değişmedi. Dashboard rapor `end_reason` değerlerini sabit
sözlükle doğruladığı için (yeni değer → 4xx → rapor kalıcı düşer) biçim değişimi gibi yeni nedenler **yeni değer
olarak gönderilmedi** (§4). Rapor satırında `last < first` 422 ile reddedildiği için karar saati savunma amaçlı
monoton tutuldu (`t = max(t, önceki t)`; `perf_counter` monoton olduğundan normalde etkisiz).

## 3. Ağ gecikmesi belirsizliği

`SourceClock` (framesource.py): `d = host_okuma − pts`; **göreli varış gecikmesi** `arrival_excess = d − min(d, son 30 sn)`.
Bu, karelerin son 30 sn'deki en hızlı teslime göre ne kadar **ek** gecikmeyle geldiğidir. Ölçemediği:

- **Sabit** gecikme (kamera kodlama, ağ, demux tamponu) görünmez → mutlak çekim→analiz gecikmesi her zaman
  **UNKNOWN** (`capture_latency: "unknown"` — telemetri, API, ekran).
- Kodlayıcıdan önceki gecikme (sensör→kodlayıcı) PTS'e dahildir, görünmez.
- Kaynak saat kayması pencere başına `kayma × 30 sn` kadar sahte ek gecikme üretir (100 ppm → 3 ms; %1 → 0.3 sn).
- PTS geri giderse/tekrarlarsa/host'tan > 2 sn hızlı ilerlerse taban sıfırlanır (`pts_resets`); negatif/NaN/aşırı
  değer geçersizdir.

Kullanım: (1) telemetri `perf.freshness.source_timing` ve dashboard "ağ/kamera kaynaklı ek gecikme"; (2) **`stale_frames`
bayrağı**: host yaşı + göreli varış gecikmesi > `LIVE_MAX_FRAME_AGE_SEC` ise; (3) geçerli PTS'te PTS boşlukları yukarı
akış kaybının **alt sınırı** (`upstream_drops`, dayanak `source_pts_gaps_lower_bound`; PTS yoksa None).
**Bilinçli olarak yapılmayan:** göreli gecikmeye göre kareyi çıkarımdan önce atmak. Hatalı/kayan PTS'li gerçek bir
kamerada bu, tüm analizi durdurabilir (kör nokta). Bayrak kamerayı DEGRADED yapar ama analiz sürer; çıkarım kapısı
olarak kullanım gerçek RTSP ile doğrulanmadan (07-B) önerilmez. `occurred_at` tahmini çekim zamanına **kaydırılmaz**.

## 4. Health state semantiği

Bağlantı, analiz ve görüntü tazeliği kanıtı ayrıldı. API (`/api/health/cameras[/{id}]`, rol/kamera kapsamı aynı) kamera
başına:

```json
"evidence": {"connection": "connected|lost|starting|unknown", "analysis": "running|degraded|not_running|unknown",
             "host_freshness": "measured|stale|not_observable|not_applicable|unavailable",
             "capture_latency": "unknown", "telemetry_age_sec": 0.4},
"frame_freshness": {..., "capture_latency": "unknown", "arrival_delay_sec": 0.0|null,
                    "arrival_quality": "source_pts_relative|unavailable", "queue_backlog_min_sec": 1.2|null}
```

- `evidence` genel durumu (HEALTHY/DEGRADED/…) **değiştirmez**; yalnız ne bilindiğini ayrı gösterir. Örnek: bağlantı var,
  analiz çalışıyor, host tazeliği ölçüldü, çekim gecikmesi bilinmiyor → kamera HEALTHY kalabilir (çekim zamanı
  bilinmediği için tüm kameralar DEGRADED yapılmaz).
- Bağlı ama işlenen kare eski (host yaşı veya PTS'e göre geç geliş) → `stale_frames` → DEGRADED; kapasite yetmiyor →
  `frames_dropped` → DEGRADED (07-A.1); FIFO'da kuyruk birikmesinin alt sınırı gösterilir, kare yaşı "ölçülemiyor".
- Telemetri tazeliği: `telemetry_age_sec` (dashboard'un kendi saatiyle son veri yaşı); eski veri → `unknown`.
- Supervisor: yeni bayraklar yalnız `severity=degraded`; **yeniden başlatma tetiklemez**, diğer kameraları etkilemez
  (`test_freshness_flags_never_trigger_restart_or_affect_other_camera`).
- Ekran (Kamera Sağlığı kartı): yeni tek satır **"Ölçüm kapsamı"**: "Bağlantı: var · Analiz: çalışıyor · Kare
  tazeliği: bu bilgisayarda ölçüldü · Kameradan analize gecikme: bilinmiyor". "Kare tazeliği" satırına geçerli PTS
  varsa "ağ/kamera kaynaklı ek gecikme X sn", FIFO'da "kuyrukta en az X sn birikme" eklendi.

## 5. Bozuk kare değerlendirmesi

Gerçek kod çözücü yoklaması (`freshbench.py decoderprobe`, OpenCV 4.10 + FFmpeg):

| Durum | Kod çözücünün davranışı | Tespit edilebilir mi? | Bu fazda |
|---|---|---|---|
| Tamamen çözülemeyen veri (MJPEG çöp) | Kare **sessizce atlanır**; hata yok | Yalnız geçerli PTS'li akışta boşluk olarak | PTS boşluğu sayılır (`upstream_drops`, alt sınır); PTS yoksa gözlenemez |
| Kesik JPEG (1/3) | "Başarılı" çözülür, kısmi görüntü | **Hayır** | Başarı iddia edilmez; kapsam dışı (NOT_TESTED) |
| Sonu sıfırlanmış JPEG | "Başarılı", kısmi görüntü | **Hayır** | aynı |
| H.264/TS'de 4 KB bozulma (dosya) | 75/75 kare, damgalar okunur | **Hayır** | aynı |
| H.264/TS canlı, her 40. parçada 1 TS paketi sıfır | 981 karenin **157'si görsel bozuk** (damga okunamadı), `decode_failures = 0`; 2 PTS sıçraması | Görsel bozulma **hayır**; PTS sıçraması evet | PTS tabanı sıfırlandı (`pts_resets=2`), sahte gecikme üretilmedi |
| Çözünürlük değişimi (640×360 → 1280×720) | Kareler yeni boyutla gelir | **Evet** | fresh: run biter (`format_changes`), yeniden bağlanmada boyut yeniden okunur; **dashboard `end_reason` sözlüğü sabit** olduğundan rapor `source_lost` ile gider; FIFO: yalnız sayılır (davranış aynı) |
| Aynı görüntü tekrarı | Birebir aynı kareler | **Evet** (07-A `frozen`, ≥ 10 sn) | DEGRADED; supervisor yeniden başlatmaz. **Risk:** PPE kararları donmuş görüntüden sürer (karar mantığı değişmedi) |
| Bağlantı kaybı | `grab` False | Evet | fresh okuyucu biter, siyah kare üretmez (07-A.1) |
| Büyük zaman boşluğu | — | Evet | `discontinuities`, PPEMonitor pencereleri gerçek zamanda boşalır (07-A.1) |

Sonuç: yalnız **gerçekten tespit edilebilen** durumlar ele alındı (biçim değişimi, PTS sıçraması/boşluğu, tekrar,
kopma). Görsel bozulma (kısmi/yeşil/gri bloklar) OpenCV üzerinden hiçbir sinyal vermez; bulanık/karanlık/örtülü geçerli
görüntüler bozuk sayılmadı. Bunların model doğruluğuna etkisi veri/model değerlendirme fazına bırakıldı.

## 6. Tracker ve incident güvenlik testleri (model yok)

| Durum | Test | Sonuç |
|---|---|---|
| Kare atlama (her 3. kare) | gerçek BYTETracker (07-A.1) | Kimlik korunur — PASS |
| Uzun süreksizlik | PPEMonitor gerçek zaman pencereleri (07-A.1) | Eski kanıt düşer, yeni MIN_OBS şart — PASS |
| Kısa kaybolma (< STALE_SEC) | `test_short_disappearance_keeps_same_incident_long_gap_closes_without_fake_end` | Aynı incident sürer; uzun kaybolmada sahte `end` yok, `stale` — PASS |
| Kimlik değişimi | `test_id_change_does_not_carry_ppe_evidence_to_new_identity` | Eski kimliğin baret kanıtı yeni kimliğe taşınmaz; yeni kimlik ANALIZ'den başlar — PASS |
| Büyük sıçramada yeni kimlik | gerçek BYTETracker (07-A.1) | Yeni kimlik → aynı kişi için 2. incident **mümkün** — belgelenmiş risk |
| Tekrarlayan aynı görüntü | `test_repeated_identical_frames_flag_frozen` | `frozen` → DEGRADED — PASS (kararlar sürer: risk) |
| Kopma ve yeniden bağlanma | `test_reconnect_starts_new_run_scoped_incident…` | Yeni run = yeni incident; önceki `run_end` ile kapanır, sahte end yok — PASS (bilinen sınır: aynı ihlal iki incident) |
| Biçim değişimi | `test_run_once_format_change_ends_run_with_enum_safe_reason`, FIFO sayacı | PASS |
| Worker restart | Profil A `worker_restart` (fresh) | Ayrı `instance_id` serisi, eksik olay 0 — §7 |
| Eski heartbeat / kare meta'sı | mevcut supervisor (yabancı/eski sağlık dosyası reddi) ve dashboard (`stale` ingest) testleri | PASS (tam paketlerde) |
| Aynı olayın tekrar teslimi | mevcut `test_duplicate_submission_is_ignored`, `test_process_kill_after_commit_replays_same_event_ids` (outbox), `test_exact_replay_creates_no_new_row_and_no_new_alert` (dashboard) | PASS (tam paketlerde) |
| Sıra dışı zaman | `test_out_of_order_time_never_crashes_or_creates_events`, `test_negative_durations_are_clamped_and_not_counted`, karar saati monotonluğu | Negatif süre/sahte olay yok — PASS |
| Atlanan kare = değerlendirilmiş değil | `test_heavy_drops_leave_person_unevaluated_never_compliant` | ~1.6 kare/sn'de kişi ANALIZ kalır; karar yalnız son 4 sn'de ≥ 8 işlenmiş kare varken görülür; rapor gözlem sayısı ≤ işlenen kare; olay yok — PASS |

**Ölçülmeyen (PASS gösterilmez):** gerçek modelle kimlik değişimi oranı, gerçek ihlal recall'u, `fresh`'in
FIFO'ya göre mükerrer incident farkı — **NOT_TESTED**, FAZ 07-B koşulu. PPE eşikleri, ByteTrack ayarı ve
PPEMonitor/IncidentTracker karar mantığı **değişmedi**.

## 7. Ölçülen sonuçlar

### 7.1 Gerçek PTS'li H.264 kaynak + ağ benzetimi (`freshbench.py ts`)

Kaynak: ayrı süreçte kamera → ham kare (çekim anı piksellerde) → ffmpeg libx264 (ultrafast, zerolatency,
crf 18, GOP 25, PTS = ffmpeg'in kareyi aldığı duvar saati, isteğe bağlı `-itsscale` saat kayması) → MPEG-TS → TCP
aktarıcı (sabit gecikme / takılma / bozulma / kopma) → OpenCV `tcp://` → `framesource.LiveFrameReader` (fresh, kapasite 2,
sınır 1.0 sn) → bilinen 'çıkarım' (uyku). 640×360, 25 fps, 40 sn, ilk 3 sn hariç. Gerçek değer: piksel damgası.
"Gerçek ek taşıma" = (host okuma − çekim) − 1. yüzdelik taban; "tahmin" = `arrival_excess`.

| Profil | Benzetim | İşlenen | Gerçek çekim→sonuç yaşı ms p50 / p95 / max | Host yaşı ms p95 / max | Gerçek ek taşıma max ms | Tahmin max ms | Tahmin hatası ms p95 / max | PTS / boşluk / sıfırlama |
|---|---|---|---|---|---|---|---|---|
| ts_normal | — | 954 | 704 / 705 / 973 | 21 / 53 | 271 | 271 | 0 / 1 | source_pts / 0 / 0 |
| ts_netdelay | sabit +1.5 sn ağ | 921 | **2204 / 2205 / 2215** | **21 / 23** | 13 | 13 | 1 / 2 | source_pts / 0 / 0 — **sabit gecikme görünmez (UNKNOWN)** |
| ts_netburst | ağ 15–17. sn takılır | 923 | 704 / 705 / **2704** | 21 / 51 | **2003** | **2003** | 0 / 4 | source_pts / 0 / 0 |
| ts_drop | kaynak her 10. kareyi atar (100) | 877 | 783 / 785 / 1017 | 21 / 59 | 274 | 275 | 1 / 2 | source_pts / **98** / 0 |
| ts_skew | kaynak saati %1 yavaş | 970 | 704 / 705 / 980 | 21 / 59 | 278 | 324 | **320 / 321** (= kayma × 30 sn sınırı) | source_pts / 0 / 0 |
| ts_corrupt | her 40. TS parçasında 1 paket sıfır | 981 (**157 görsel bozuk**) | 704 / 705 / 3062* | 21 / 22 | 2360* | 4 | 0 / 2359* | source_pts / 0 / 0 (önceki koşuda 2 sıfırlama) |
| ts_disconnect | 20. sn'de kopma | 483 | 703 / 705 / 707 | 21 / 60 | 4 | 4 | 1 / 636** | source_pts / 0 / 0 |
| ts_slow | çıkarım 60 ms (aşırı yük) | 639 | 805 / 823 / 826 | 140 / 144 | 4 | 4 | 0 / 1 | source_pts / 0 / 0 |

\* Tek kare: hata gizleme (error concealment) eski referans karenin piksellerini — damga dahil — kopyaladığı için
görüntü **eski içerik** taşıyor; PTS bunu göremez. "Başarıyla çözülmüş" bozuk karenin eski görüntü parçası taşıyabileceğinin
kanıtı. \*\* Tek kare, bağlantı kapanışında piksel damgası tutarsız (gerçek değer güvenilmez); p95 hata 1 ms.

Okuma: (1) **Host yaşı tüm profillerde ~21 ms, gerçek yaş 704–2204 ms** → host ölçümü "uçtan uca tazelik" değildir;
ekran ve API bunu "Kameradan analize gecikme: bilinmiyor" diye gösterir. (2) PTS göreli tahmini değişimleri (takılma,
kaynak kaybı sonrası) gerçek değere ≤ 4 ms yakın ölçer; sabit gecikmeyi ölçmez; %1 saat kaymasında 0.32 sn sahte ek
gecikme (1.0 sn sınırının altında; > %3.3 kayma sahte `stale_frames` üretir — gerçek kamerada ppm düzeyi beklenir,
doğrulanmadı). (3) Kaynak kaybı PTS boşluğundan %98 doğrulukla sayıldı (2 kare bağlantı öncesi/sonrası).
(4) Bozulmada kod çözücü hata vermedi; 157 kare görsel bozuk, 0 çözme hatası.

### 7.2 Profil A (gerçek supervisor + telemetri + outbox, sahte işçi)

| Senaryo | Kamera | Pencere FPS p50 | Yaş p99 / max (sn) | Taşma | `upstream_drops` | Bayraklar | Olay yazılan / ulaşan / eksik | Sonuç |
|---|---|---|---|---|---|---|---|---|
| overload (60 ms, stride 1), fresh | 1 | 16.45 | 0.143 / 0.173 | 340 | None (sahte kaynakta PTS yok → gözlenemez, 0 değil) | `frames_dropped` | 26 / 26 / 0 | PASS |
| worker_restart, fresh | 2 | 12.44–12.46 | 0.026 / 0.031 | 0 | None | yok | 58 / 58 / 0 | PASS (cam1: 2 ayrı `instance_id`) |
| steady, fresh | 2 | 12.44 | 0.026 / 0.039 | 0 | None | yok | 40 / 40 / 0 | PASS |

07-A.1'in diğer Profil A senaryoları (detector_crash, supervisor_restart, 4 kamera) bu fazda yeniden koşulmadı; kod yolu
değişikliği yalnız telemetriye alan ekledi ve yukarıdaki üç senaryo + tam birim/entegrasyon paketleri geçti.

### 7.3 Bellek / CPU

| Kalem | Ölçüm |
|---|---|
| `SourceClock.observe` | **~1.0 µs/kare** (200 000 çağrı; pencere minimumu monoton deque, O(1)) |
| PTS okuma | kare başına 1 `cap.get(CAP_PROP_POS_MSEC)` (OpenCV önbellekli alan) |
| Bellek | pencere en fazla 30 sn × fps giriş (25 fps'te ≤ 750 küçük demet, sabit artışta 1); telemetri `arrival` deque 600 |
| Sahte işçi RSS (Profil A) | 46.3–47.4 MB (07-A.1: 46.3–47.8 MB) — değişmedi |
| Tüketici CPU (`ts`, 640×360 H.264 çözme dahil) | 1.7–3.2 CPU-sn/dakika (çözme baskın; yeni kodun payı ölçüm gürültüsünün altında) |

## 8. PASS / FAIL / BLOCKED / NOT_TESTED

| Kalem | Durum | Kanıt |
|---|---|---|
| Zaman damgası semantiği belgelendi (7 kavram) | **PASS** | §2, `FramePacket.meta()`, telemetri `capture_latency` |
| Ağ gecikmesi ≠ host yaşı (test edildi) | **PASS** | `ts_netdelay` (gerçek 2204 ms, host 21 ms), `test_constant_network_delay_is_invisible_lower_bound_only` |
| Gerçek çekim gecikmesi UNKNOWN gösterilir | **PASS** | telemetri/API/ekran; `test_capture_latency_is_always_unknown` (dedektör + dashboard), UI kontrolü |
| Sağlık ekranı bağlantı / tazelik kanıtını ayırır | **PASS** | `evidence`, "Ölçüm kapsamı", `--ui-health` 22/22 (ekran görüntüsü incelendi) |
| Tespit edilebilir bozuk kare durumları | **PASS** (biçim değişimi, PTS sıçraması/boşluğu, tekrar, kopma) | §5, `test_resolution_change_…`, `test_run_once_format_change_…`, `ts_corrupt`, `ts_drop` |
| Görsel bozulma algılama | **NOT_TESTED / tespit edilemez** | kod çözücü sinyal vermiyor (§5) — başarı iddia edilmedi |
| Süreksizlik ve yeniden başlatma testleri | **PASS** | §6, Profil A `worker_restart` |
| Outbox / incident bütünlüğü | **PASS** | Profil A eksik olay 0; mevcut tekrar teslim testleri; end_reason sözlüğü korunur |
| FIFO / fresh varsayılanları değişmedi | **PASS** | `test_detector_default_config_is_fifo`, `test_run_once_fifo_default_path_unchanged` |
| Dedektör pytest (tam) | **PASS 782** (önce 747; +35) | bu fazda koşuldu |
| `tools/reliability` testleri | **PASS 60, 1 atlandı** | bu fazda koşuldu |
| Dashboard pytest (izole PostgreSQL) | **PASS 667** (önce 657; +10) | bu fazda koşuldu |
| UI `--ui-health` / `--ui` / `--ui-cams` / `--ui-live` | **22/22, 42/42, 17/17, 153/153 PASS** | bu fazda koşuldu |
| Profil A (3 senaryo) | **PASS** | §7.2 |
| `freshbench ts` (8 profil) ve `decoderprobe` | **Tamamlandı** (ölçüm; eşik denetimi değil) | §7.1, §5 |
| Secret audit | **PASS** | izli 288 dosya + geçmiş, kanıt çıktıları 142 dosya |
| Gerçek RTSP kamera | **BLOCKED** | cihaz yok |
| Gerçek YOLO/CUDA | **BLOCKED** | RAM / 07-B kapısı; başlatılmadı |
| Gerçek modelle kimlik değişimi, mükerrer incident, ihlal recall | **NOT_TESTED** | model gerekir |
| Gerçek kamerada PTS kalitesi / saat kayması | **NOT_TESTED** | yalnız ffmpeg benzetimi |
| 24 saatlik soak | **NOT_TESTED** (başlatılmadı) | kapsam dışı |

## 9. Değiştirilen dosyalar

| Dosya | Değişiklik |
|---|---|
| `detector/framesource.py` | `SourceClock` (PTS doğrulama, göreli varış gecikmesi, PTS boşluğu/sıfırlama); okuyucu PTS'i okur, biçim değişiminde run'ı bitirir; paket `src_pts_ms`, `arrival_excess`, `capture_time=None` |
| `detector/detector.py` | Okuyucuya kaynak fps; biçim değişimi uyarısı (end_reason sözlüğü korunur); FIFO'da biçim değişimi sayacı; karar saati savunma amaçlı monoton |
| `detector/telemetry.py` | `source_timing`, `capture_latency: unknown`, PTS tabanlı `upstream_drops` (alt sınır), `format_changes`, geç geliş → `stale_frames`, compact +3 alan (`arrival_delay_sec`, `source_timestamp`, `queue_backlog_min_sec`), kuyruk `depth_last` |
| `dashboard/observability.py`, `camhealth.py`, `static/index.html` | Beyaz liste +3; `frame_freshness` zaman alanları; `evidence`; "Ölçüm kapsamı" satırı |
| `tools/reliability/freshbench.py` | `decoderprobe`; `ts` (gerçek PTS'li H.264 kamera, sabit gecikme/takılma/kaynak kare atma/saat kayması/bozulma/kopma) |
| Testler | `detector/tests/test_timing_integrity.py` (yeni), `test_telemetry.py` (compact sözleşmesi); `dashboard/tests/test_frame_freshness_health.py`; `tests/ui/serve_health_fixture.py`, `ui_check_health.mjs` |

## 10. Kalan riskler

1. **Mutlak gecikme bilinmez.** Host yaşı küçükken gerçek görüntü saniyelerce eski olabilir (benzetimde 0.7–2.2 sn).
   Göreli PTS ölçüsü yalnız artışı görür. Ekran bunu "bilinmiyor" diye söyler; operatör eğitimi/İSG değerlendirmesi gerekir.
2. **Görsel bozulma** (kısmi/eski içerikli kare) algılanmaz; hata gizleme eski görüntü parçası gösterebilir. Model bu
   karelerde yanlış karar verebilir (yanlış alarm veya kaçırma) — veri/model fazı.
3. **Donmuş görüntü**: `frozen` ≥ 10 sn sonra DEGRADED, ancak PPE kararları donmuş kareden sürer (karar mantığı
   değiştirilmedi). İlk 10 sn'de fark edilmez.
4. **Yeniden bağlanma ve kimlik değişimi** aynı ihlal için ikinci incident üretebilir (run'a özel incident; ByteTrack yeni
   kimlik). Gerçek oranı ölçülmedi.
5. **PTS güvenilirliği**: kayan/hatalı PTS sahte `stale_frames` (DEGRADED) üretebilir; çıkarım kapısı olarak kullanılmadığı
   için analiz durmaz. > %3.3 saat kayması 1.0 sn sınırını aşar.
6. FIFO canlıda kare yaşı yine ölçülemez; yalnız kuyruk alt sınırı ve tahmini `lagging`.
7. Biçim değişiminde run `source_lost` olarak raporlanır (dashboard sözlüğü sabit); gerçek neden yalnız telemetri/logda.

## 11. Production GO / NO-GO

| Karar | Gerekçe |
|---|---|
| **GO** — kodun `integration/faz-01`'e alınması | Varsayılanlar aynı; yeni alanlar FIFO/dosyada None veya `unknown`; olay şeması, `end_reason` sözlüğü ve incident tarihleri değişmedi; tüm regresyonlar geçti. |
| **NO-GO** — üretimde `LIVE_FRAME_POLICY=fresh` | Gerçek RTSP + gerçek model ile gecikme, PTS kalitesi, kimlik değişimi ve mükerrer incident karşılaştırması yok (BLOCKED / NOT_TESTED). |
| **NO-GO** — göreli varış gecikmesinin çıkarım kapısı olarak kullanımı | Gerçek kamerada PTS doğrulanmadı; kör nokta riski. |
| Eşikler | `LIVE_MAX_FRAME_AGE_SEC=1.0`, 30 sn PTS penceresi, 2 sn sıfırlama payı, 10 karelik geçerlilik serisi test ortamı başlangıç değerleridir; İSG onayı yok. |

Değişmeyenler: `best.pt`, güven eşikleri, ByteTrack yapılandırması, PPEMonitor/IncidentTracker karar mantığı,
`LIVE_FRAME_POLICY` varsayılanı, kimlik bilgisi deposu, ana PostgreSQL/migration'lar, üretim dashboard'u, snapshot
retention, gerçek kamera ayarları, supervisor üretim etkinleştirmesi.

## 12. Git

Dal `integration/faz-01`, başlangıç `286e529`. Kod + test + rapor **tek commit** (SHA:
`git log -1 --format=%H -- docs/productization/PHASE_07A2_TIMING_INTEGRITY_REPORT.md`). Push/PR/merge yok; geçmiş
yeniden yazılmadı. Ham ölçüm verisi Git dışı (`tools/reliability/output/`). `ppe-split-main` WIP dosyaları korunuyor.

## 13. FAZ 07-B'ye geçiş koşulları

FAZ 07-B **başlatılmadı** (kullanıcı onayı + RAM kapısı: 1 kamera ≥ 2.6 GB boş RAM). Geçiş için:

1. Gerçek RTSP kamera (TCP ve UDP): `CAP_PROP_POS_MSEC` gerçekten geçerli PTS veriyor mu (`pts_quality`), saat kayması
   (ppm), sıfırlama sıklığı; ekran-saati yöntemiyle **mutlak** çekim→sonuç gecikmesi (host yaşıyla farkı).
2. Gerçek YOLO ile `fifo` ↔ `fresh`: işlenen fps, `age_at_result` p95/p99, `frames_dropped` oranı, `model.track` kare başı
   ek yükü.
3. Etiketli video ile kimlik değişimi sayısı, aynı kişi için mükerrer `start`, ANALIZ süresi, yanlış alarm ve kaçırma
   (recall) — FIFO'ya göre kötüleşme olmamalı.
4. Bozuk/kesik akışta modelin davranışı (yanlış alarm üretimi) — veri/model değerlendirme fazıyla birlikte.
5. Bunlar sağlanmadan `fresh` üretimde açılmaz; eşikler İSG/işletme onayına sunulur.
