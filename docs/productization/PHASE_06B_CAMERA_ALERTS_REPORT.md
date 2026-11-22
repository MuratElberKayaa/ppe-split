# FAZ 06-B — Kamera Durum Geçmişi ve Panel İçi Uyarılar Raporu

| | |
|---|---|
| **Sonuç** | **TAMAM (izole ortamda, sahte dedektör/supervisor ile).** Dashboard, kullanıcı isteğinden bağımsız olarak arka planda 2 sn'de bir tüm kameraları değerlendiriyor. Durum geçişlerini (kamera başına son 50) ve panel içi uyarıları tutuyor: sekme rozeti, diğer ekranlarda üst şerit, sağlık ekranında uyarı listesi ve kart başına "Durum geçmişi". Kısa kesintiler uyarı üretmiyor; bilgi kaybı çözüm sayılmıyor; supervisor düşünce kamera başına uyarı yağmuru yerine tek uyarı açılıyor. **Dış kanal (e-posta) yok, DB'ye yazma yok, migration yok, yeni yazma ucu yok. Üretimde hiçbir şey değiştirilmedi** |
| Taban | `integration/faz-01` @ `95c5ed1` (FAZ 06-A), çalışma ağacı temizdi |
| Kapsam (kullanıcı kararı, 2026-11-22) | Panel içi uyarılar + kısa durum geçmişi. Çok bilgisayarlı aktarım ve dış bildirim kanalı **sonraya** bırakıldı. Canlı ekran rozeti ve kamera arşivleme bu fazda seçilmedi |
| Değişmeyenler (`git diff` boş) | Tüm `detector/` kodu, `dashboard/ingest/*`, `db/models.py`, Alembic, auth modeli, FAZ 06-A sözleşmesi `ppe.supervisor-health/1` |

## 0. Kabul özeti

| Ölçüt | Sonuç | Kanıt |
|---|---|---|
| Durum geçmişi (geçiş zamanı, önceki durum ve süresi) | **PASS** | §4, birim + API + tarayıcı |
| Panel içi uyarı: rozet, şerit, liste, kart satırı | **PASS** | Edge E2E 20/20 (4 yeni uyarı kontrolü) |
| Kısa kesinti uyarı üretmiyor (bekleme süresi) | **PASS** | `test_short_flap_produces_history_but_no_alert`, `test_dwell_per_state` |
| Yalnız durum değişiminde uyarı; epizot başına tek uyarı | **PASS** | `test_information_loss_is_not_resolution_and_same_alert_continues` |
| Susturulabilir ("Gördüm") | **PASS** | Tarayıcıda kalıcı (yenileme sonrası), kullanıcıya özel |
| Kamera kapsamı / rol | **PASS** | Kapsam dışı kamera uyarısı ve geçmişi görünmüyor; geçmiş ucu kapsam dışında 404 |
| Sınırlı bellek, DB'ye yazmama | **PASS** | §6, `test_alert_payloads_hold_no_secrets_and_reads_write_nothing` |
| Gerileme yok | **PASS** | Dedektör 591, dashboard 556, tarayıcı 42/42 + 153/153 (bir gerileme bulundu ve düzeltildi, §8) |
| Gerçek CUDA / 4 kamera | **BLOCKED** (RAM; ölçümde 0,3–1,2 GB boş) | FAZ 05-B B1 açık |

## 1. Tasarım kararları

| Konu | Karar | Neden |
|---|---|---|
| Değerlendirme nerede? | Dashboard içinde arka plan iş parçacığı (`health-tracker`, `HEALTH_TRACK_SEC=2`) | İstek anında hesaplasaydı geçiş zamanları ancak biri ekranı açtığında "görülürdü"; uyarı kimse bakmazken de oluşmalı |
| Girdi | FAZ 06-A'nın aynı saf değerlendiricisi (`camhealth.build`), kapsamsız; canlı ingest + supervisor belgesi | Tek doğruluk kaynağı; ekranla uyarı arasında çelişki olmaz. DB okunmaz (yalnız envanterde olan, veri gelmeyen kamera zaten uyarı üretmez) |
| Saklama | Yalnız bellek, sınırlı: kamera başına 50 geçiş, en çok 512 kamera (+ süreç gözetimi), 200 uyarı kaydı | "Sınırsız telemetri tablosu yok" ilkesi; dashboard yeniden başlayınca sıfırlanır (`tracking_since` ekranda yazılı) |
| Uyarı modeli | Bir durum epizodu; kural süresi dolunca açılır, varlık başka **bilinen** duruma geçince çözülür | Tekrar tekrar uyarı yok; yalnız durum değişiminde |
| Bilgi kaybı | UNKNOWN'a geçiş açık uyarıyı **kapatmaz** (ekranda "Şu an: Bilgi alınamıyor") | "Denemeler tükendi" ardından supervisor susarsa sorun çözülmüş sayılmamalı |
| Uyarı yağmuru | Süreç düzeyi sorun (dedektör çalışmıyor / supervisor bilgisi yok) kamera uyarısı açmaz; tek "Dedektör süreç gözetimi" uyarısı | 8 kameralı kurulumda supervisor düşünce 9 değil 1 uyarı |
| Susturma | "Gördüm" yalnız tarayıcıda (`localStorage`, kullanıcı adına göre, en çok 200 kimlik) | Sunucuda yazma ucu/CSRF/denetim kaydı gerektirmez; uyarıyı kapatmaz, diğer kullanıcıları etkilemez. Ortak "üstlenme" FAZ önerisi (§10) |
| Dış kanal | Yok (kullanıcı kararı) | SMTP parolası/alıcı listesi gerekmez |

## 2. Uyarı kuralları (varsayılan; `HEALTH_ALERT_<DURUM>_SEC` ile ayarlanır)

| Durum | Önem | Bekleme | Not |
|---|---|---|---|
| FATAL (Müdahale gerekli / Denemeler tükendi) | Kritik | 0 sn | |
| DISCONNECTED (Bağlantı yok) | Uyarı | 60 sn | Kamera ağ/kablo kısa kopmaları uyarı üretmez |
| UNKNOWN (Bilgi alınamıyor) | Uyarı | 60 sn | Sessiz nedenler hariç: `stopped`, `analysis_ended`, `no_data`, `not_configured` |
| RESTARTING (Yeniden başlatılıyor / Başlatılıyor) | Uyarı | 300 sn | Model yüklenemiyorsa "Başlatılıyor" da 5 dk sonra uyarır |
| DEGRADED (Analiz sorunlu) | Uyarı | 300 sn | Kamera düzeyinde `supervisor_unavailable` sessiz (supervisor uyarısı taşır) |
| Süreç gözetimi UNKNOWN / RESTARTING / FATAL | Uyarı / Uyarı / Kritik | 60 / 300 / 0 sn | Yapılandırılmamışsa (`disabled`) ve bilinçli durdurmada (`stopped`) uyarı yok; dashboard açılışındaki doğrulanmamış ilk saniyeler 60 sn beklemeye takılır (yanlış alarm yok) |

Olay (ihlal) sayısı hiçbir kuralda girdi değildir (FAZ 06-A ilkesi korunur).

## 3. Backend

- `camhealth.HealthTracker` (stdlib, kilitli, saat dışarıdan): `observe(report, now, now_wall)`, `alerts_view(camera_ok)`,
  `open_alert`, `history`, `stats_view`.
- `app._track_once()` / `_track_loop()`: her turda kapsamsız değerlendirme + `observe`; tur hatası yutulur, iş parçacığı ölmez
  (`test_background_loop_survives_errors`). `HEALTH_TRACK_SEC=0` kapatır (testlerde varsayılan kapalı; testler elle besler).
- `GET /api/health/alerts` (viewer+): `open` (kritik önce), `recent` (son 24 sa çözülenler, en çok 50), `counts`,
  `tracking_since`, `poll_after_sec: 30`. DB'siz.
- `GET /api/health/cameras/{id}/history` (viewer+): en yeni üstte geçişler (`at`, `state`, `reason`, `prev_state`,
  `prev_duration_sec`); kapsam dışı/bilinmeyen/geçersiz kimlik aynı 404.
- `GET /api/health/cameras`: kamera başına `alert` (açık uyarı: önem, durum, başlangıç, süre — sunucu saatine göre),
  supervisor bloğunda `alert`, kapsamlı `alerts` sayacı.
- `/api/ops/metrics` (admin): `supervisor_health.tracker` (varlık/kamera/geçmiş/uyarı sayıları, tur süresi).

## 4. Arayüz (`static/index.html`; framework yok)

- **Sekme rozeti** "Kamera Sağlığı" üzerinde: görülmemiş açık uyarı sayısı (kritik varsa kırmızı); erişilebilir ad
  "Kamera Sağlığı, N görülmemiş uyarı". 90 sn güncellenemezse "?" (kesik kenarlı, "uyarı bilgisi güncellenemiyor").
- **Üst şerit** (diğer tüm ekranlarda; sağlık ekranında gizli): "✕ Kritik: N açık kamera uyarısı", ilk 3 uyarı + "… ve N
  uyarı daha", "Kamera Sağlığı'nı aç", "Gördüm (sustur)". `role="status"`; yalnız içerik değişince yeniden yazılır (ekran
  okuyucu her yoklamada tekrar okumaz).
- **Sağlık ekranı:** "Açık uyarılar" listesi (Kritik/Uyarı etiketi metinle, süre, "Şu an: …", "Gördüm"/"Görüldü"), "Son 24
  saatte çözülen uyarılar", kuralların açıklaması; kartta "Kritik uyarı açık: …, X süredir"; **"Durum geçmişi"** açılır
  bölümü (son 20 geçiş, önceki durum ve süresi; 10 sn'lik yenilemede açık kalır).
- Yoklama: uyarılar her ekranda 30 sn'de bir (sekme görünürken), sağlık ekranında 10 sn'de bir. Çıkışta şerit, rozet,
  liste ve zamanlayıcılar temizlenir.

## 5. Davranış ve testler

| Senaryo | Beklenen | Test |
|---|---|---|
| 50 sn kopuk / 10 sn bağlı, 10 dk boyunca | Geçmişte görünür, uyarı yok | `test_short_flap_produces_history_but_no_alert` |
| Kopukluk 61 sn | Uyarı; başlangıç = kopukluğun başladığı an | `test_fatal_alerts_immediately_disconnected_only_after_dwell` |
| FATAL → UNKNOWN → FATAL → DISCONNECTED | Aynı uyarı sürer; ikinci UNKNOWN uyarısı açılmaz; DISCONNECTED'da çözülür | `test_information_loss_…` |
| Supervisor fatal, 8 kamera dedektör çalışmıyor | 1 kritik supervisor uyarısı | `test_process_level_problem_raises_one_supervisor_alert_not_a_storm` |
| Supervisor susuyor, kameralar yalnız supervisor'dan biliniyor | 1 supervisor uyarısı | aynı test |
| Dedektör çalışırken tek kamera restart_storm | Kamera uyarısı açılır | `test_camera_level_fatal_while_detector_runs_still_alerts` |
| Supervisor yapılandırılmamış / bilinçli durdurulmuş | Uyarı yok | `test_supervisor_disabled_never_alerts_and_stopped_is_quiet` |
| Dashboard açılışı (feed doğrulanmamış) | 60 sn içinde uyarı yok | `test_supervisor_unavailable_alerts_after_dwell` |
| Sınırlar | 512 kamera / 50 geçiş / 200 kayıt; aşanlar sayılır | `test_history_and_entities_and_alerts_are_bounded` |
| Gerçek ingest + supervisor belgesi → arka plan turu → API | 2 açık uyarı, kartta uyarı, geçmiş | `test_tracker_fed_from_real_ingest_and_supervisor_doc`, `test_resolution_flows_through_api` |
| Kapsam | viewer/supervisor yalnız kendi kamerası (+ süreç gözetimi uyarısı), diğerleri 404 | `test_scoped_roles_see_only_their_alerts_and_history` |
| Tarayıcı | 4 uyarı (kritik önce, cam_unk/sağlıklı yok); rozet "4" kırmızı + şerit diğer ekranda; "Gördüm" → susar, yenilemede kalıcı, listede "Görüldü"; geçmiş açılır ve yenilemede açık kalır; supervisor durunca yalnız 1 yeni uyarı + kritik uyarı "Şu an: Bilgi alınamıyor"; kullanıcı rolü kendi uyarısını görülmemiş görür; izleyicide "Açık uyarı yok"; çıkışta temizlik | `ui_check_health.mjs` 20/20 |

## 6. Performans ve kaynak (izole container, süreç içi istemci; gerçek model sonucu DEĞİLDİR)

| Ölçüm | Sonuç |
|---|---|
| Arka plan turu, 255 kamera (`_track_once`) | p50 5,8 ms, p95 11,7 ms; 2 sn'de bir → ≈ %0,3 tek çekirdek (4 kamerada çok daha az) |
| `GET /api/health/alerts` (255 kamera ortamı) | p50 5,5 ms, p95 8,4 ms; uyarısızken 178 bayt |
| `GET /api/health/cameras/{id}/history` | p50 12,0 ms (sağlık raporunu da kurar; kapsam doğrulaması için) |
| Tam dolu izleyici (512 kamera × 50 geçiş, 200 kayıt, 512 açık uyarı) | ≈ 8,0 MB (tracemalloc), tur ≤ 27 ms (tracemalloc altında) |
| Arayüz yükü | Her açık sekme: uyarılar 2 istek/dk (+ sağlık ekranındayken 6+6/dk). Gizli sekmede 0 |
| DB | Yeni sorgu/yazma yok (`audit_log` dahil sayımlar değişmedi) |

## 7. Güvenlik

- Uyarı ve geçmiş yanıtlarında yalnız durum/neden kategorisi, kamera kimliği/adı ve zamanlar; teknik blok, oturum/örnek
  kimliği, kaynak adresi, parola, token yok (kanarya testi).
- Kapsam süzmesi sunucuda; supervisor uyarısı yalnız süreç durumunu taşır (başka kamera kimliği içermez).
- Yazma ucu eklenmedi; "Gördüm" tarayıcıda. `localStorage` erişimi try/catch ile; kapalıysa susturma yalnız bellekte.
- Gizli bilgi denetimi: **PASS** (255 izlenen + 1 aday dosya, 9,18 MB geçmiş: 0 eşleşme).

## 8. Bulunan ve düzeltilen gerileme

Geçmiş/inceleme tarayıcı paketi (`ui_check.mjs`) ilk koşuda "İhlal Geçmişi" ekranında takıldı (iki kez tekrarlandı, RAM
kaynaklı değil). Neden: kamera geçmişi için eklenen `loadHistory(cid, d)` fonksiyonu, ihlal geçmişinin mevcut
`loadHistory(append)` fonksiyonuyla aynı adı taşıyordu; JavaScript'te sonraki bildirim öncekini sessizce ezer. Düzeltme:
`loadCamHistory`. Kalıcı koruma: `test_index_script_has_no_duplicate_function_declarations` (satır içi betikte yinelenen
fonksiyon/const adı yok). Düzeltmeden sonra 42/42.

## 9. Test sonuçları (hepsi bu fazda, son kod üzerinde)

| Paket | Sonuç |
|---|---|
| Dashboard pytest (izole PostgreSQL 17.11, Linux) | **556 PASS** (524 → 556; yeni `test_camera_alerts.py` 32) |
| Edge E2E — kamera sağlığı + uyarılar (`ui_check_health.mjs`) | **20/20 PASS** (16 → 20) |
| Edge E2E — geçmiş/inceleme (`ui_check.mjs`) | **42/42 PASS** (düzeltme sonrası, §8) |
| Edge E2E — canlı izleme/rol (`ui_check_10a7.py`) | **153/153 PASS** |
| Dedektör paketi | **591 PASS** (dedektör kodu değişmedi; yine de koşuldu) |
| Gizli bilgi denetimi | **PASS** |
| macOS | NOT_TESTED |
| Gerçek CUDA / 4 kamera kabul | **BLOCKED** (RAM) |

## 10. Kalan riskler ve öneriler

| ID | Öncelik | Risk | Öneri |
|---|---|---|---|
| R1 | **P0** | Gerçek dedektör (CUDA) hiç koşulmadı (FAZ 05-B B1) | Üretim öncesi zorunlu duman; uyarıların gerçek koşuda gözle doğrulanması |
| R2 | P1 | Uyarılar yalnız biri paneli açıkken görülür (dış kanal yok — bilinçli karar) | Gerektiğinde e-posta/mesaj (ayrı faz; SMTP yapılandırması kullanıcıda) |
| R3 | P1 | Geçmiş/uyarılar dashboard yeniden başlayınca sıfırlanır | Kabul edildi (sınırsız tablo yok); gerekirse günlük tek satırlık erişilebilirlik özeti |
| R4 | P2 | "Gördüm" kişisel ve tarayıcıya özel; ekip içinde "kim ilgileniyor" görünmüyor | Sunucu tarafı "üstlendim" (supervisor+, CSRF, denetim kaydı) |
| R5 | P2 | Bekleme süreleri saha için doğrulanmadı (60/300 sn) | İSG ile pilotta ayarlanmalı (`HEALTH_ALERT_*_SEC`) |
| — | — | FAZ 06-A R2–R7, FAZ 05/05-B açık riskleri | Değişmedi |

**Production GO/NO-GO: NO-GO** — FAZ 06-A ile aynı engeller (R1 BLOCKED, supervisor üretimde etkin değil, dashboard imajı
yeniden sürümlenmedi). Bu fazın kendisi migration ve supervisor gerektirmez; yeni imajla supervisor'sız da (yalnız ingest
verisiyle) çalışır.

## 11. Üretim ve Git

- Üretime dokunulmadı: ana PostgreSQL, `ppe-split` compose projesi, `ppe-dashboard:latest`/RC etiketleri, gerçek kamera
  yapılandırması, `best.pt`, Görev Zamanlayıcı, başka projelerin container'ları. Testler yalnız `ppe-review-*` etiketli
  geçici container/ağ kullandı; geride kalan yok.
- Branch `integration/faz-01`, taban `95c5ed1`; **tek commit** (kod + testler + `DEPLOYMENT.md` + bu rapor). Push/PR/merge
  yapılmadı. `ppe-split-main` değiştirilmedi. Ekran görüntüleri Git dışında (oturum geçici klasörü).
