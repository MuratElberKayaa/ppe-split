# FAZ 06-A — Kamera ve Supervisor Gözlemlenebilirliği Raporu

| | |
|---|---|
| **Sonuç** | **Teknik kısım TAMAM (sahte dedektörle, izole ortamda).** Dashboard'da her rolde açılan **Kamera Sağlığı** ekranı; yetkili kameraları 6 durumla (Sağlıklı / Analiz sorunlu / Bağlantı yok / Yeniden başlatılıyor / Müdahale gerekli / Bilgi alınamıyor) gösteriyor. Supervisor bilgisi Windows host'tan dashboard container'ına **salt okunur dosya bağlamasıyla** geliyor (ağ, token, yeni servis, kuyruk, tablo veya migration yok). Supervisor durunca/öldürülünce eski "sağlıklı" bilgisi ≤ 15 sn içinde geçersizleşiyor (ölçüldü: 14,2 sn). **Gerçek CUDA dumanı BLOCKED (RAM), macOS NOT_TESTED. Üretimde hiçbir şey değiştirilmedi** |
| Taban | `integration/faz-01` @ `339b484` (FAZ 05-B) — doğrulandı, çalışma ağacı temizdi |
| Kapsam dışı | Üretime alma, uzaktan yeniden başlatma/kontrol ucu, çok host'lu aktarım, gerçek model yükü, Görev Zamanlayıcı |
| Korunanlar (değişmedi, `git diff` boş) | `detector.py`, `camwatch.py`, `outbox.py`, `protocol.py`, `runstate.py`, `telemetry.py`, `ppe_core.py`, `best.pt`/modeller, YOLO/ByteTrack/PPEMonitor/IncidentTracker kararları, `dashboard/ingest/*`, `db/models.py`, Alembic migration'ları (0007 dahil), snapshot imha politikası, ana PostgreSQL, üretim dashboard'u ve imajı, gerçek kamera yapılandırması |

## 0. Kabul ölçütleri

| # | Ölçüt | Sonuç | Kanıt |
|---|---|---|---|
| 1 | Sağlık veri sözleşmesi | **PASS** | `ppe.supervisor-health/1` (§3), altın dosya iki tarafta birebir sınanıyor |
| 2 | Windows dedektör ↔ dashboard güvenli iletişim | **PASS** (tek host) | Salt okunur bind mount; gerçek supervisor → Docker Desktop → Linux container uçtan uca (§7.3) |
| 3 | Tazelik denetimi | **PASS** | Dashboard'un kendi monotonic saatiyle seq ilerlemesi; saat atlaması/zaman damgası yanıltmıyor (§5) |
| 4 | Kamera bazlı yetkilendirme | **PASS** | API + tarayıcı: viewer/supervisor yalnız kapsamdaki kameralar, kapsam dışı 404 (§6) |
| 5 | Dashboard'da kamera sağlığı | **PASS** | Edge E2E 16/16, ekran görüntüleri (§4.2) |
| 6 | Stale/unknown doğru gösterim | **PASS** | Bilinmeyen asla yeşil değil (kesik gri), test edildi |
| 7 | Supervisor kapanınca eski sağlıklı durum kullanılmıyor | **PASS** | Durdurma, ÖLDÜRME (dosya "healthy" kalır) ve geri yüklenmiş eski dosya senaryoları (§5) |
| 8 | Telemetri hatası dedektörü bozmuyor | **PASS** | Dışa aktarım yalnız supervisor'da, hatası yutulur/sayılır; dedektör kodu değişmedi (§2.3) |
| 9 | Güvenlik ve regresyon testleri | **PASS** | §8 (dedektör, dashboard, 3 tarayıcı paketi, gizli bilgi denetimi) |
| 10 | Ek kaynak tüketimi ölçüldü | **PASS (sahte yük)** / **BLOCKED (gerçek model)** | §7 |
| 11 | Üretim değiştirilmedi | **PASS** | §10 |

## 1. Mevcut sistem analizi (`339b484`)

| Soru | Yanıt (koddan doğrulandı) |
|---|---|
| 1. Supervisor bilgisi nerede? | Supervisor süreci belleğinde; 2 sn'de bir `detector/run/supervisor.status.json` (şema 2) ve `supervisor.events.jsonl`. Kamera ayrıntısı supervisor'ın okuduğu `<OUTBOX_DIR>/<kamera>.health.json` + `.status.json` + `detector/run/detector.state.json` (manifest) dosyalarından türetiliyor. Supervisor `.env`/token **okumuyor** ve ağ kodu yok (FAZ 05 kararı). |
| 2. Hangi biçimde? | JSON dosyası (atomik `tmp` + `os.replace`) ve `supervisor.py status [--json]`. Durum dosyası PID, `health_file` mutlak yolları (manifest), olay geçmişi ve kaynak ölçümleri içeriyor → olduğu gibi dışarı açılmaya uygun değil. |
| 3. Docker'daki dashboard nasıl güvenle ulaşır? | Tek host varsayımı kodda ve belgede açık (`docker-compose.lan.yml`: "Dedektör aynı makinede 127.0.0.1:8000'e gönderir"). En dar yol: supervisor'ın **ayrı, beyaz listeli** bir dışa aktarım dosyası yazması ve yalnız o klasörün container'a salt okunur bağlanması (§2). |
| 4. Yeniden kullanılabilir API'ler | `/ingest/frame` meta'sı (FAZ 9) zaten kamera işçisinden saniyede bir `health` (`state`, `flags`, `last_frame_age_sec`) ve `outbox` özetini INGEST_TOKEN ile taşıyor; `observability.sanitize_health/outbox` beyaz listeleri; `AuthCtx.camera_ok`, `technical`; `require()`; `ops.Cached`. Hepsi yeniden kullanıldı. |
| 5. Kamera kimliği eşleşmesi | Aynı `camera_id` (`^[A-Za-z0-9_-]{1,40}$`) manifest/supervisor durumu, ingest `cam`, olay `camera_id`, `cameras.id` ve kullanıcı `camera_scope` içinde kullanılıyor → doğrudan eşleşir. |
| 6. Dedektör kapanırsa dashboard nasıl anlar? | Bugün yalnız canlı karonun "waiting_for_detector" durumu (5 sn). Yeni: supervisor açıksa `backoff/circuit_open/fatal` durumları kamera bazında görünür; supervisor yoksa ingest 20 sn gelmezse kamera "Bilgi alınamıyor". |
| 7. Eski kalp atışı sağlıklı görünmesin | Dosyadaki zamana güvenilmez; tazelik dashboard'un `(instance_id, seq)` ilerlemesini **kendi monotonic saatiyle** gözlemesidir. Yeni örnek ikinci yazımla doğrulanır, seq gerilemesi reddedilir (§5). |

Ek bulgu: dashboard'da 4 rol değil 3 rol var (`viewer < supervisor(=user) < admin`); "supervisor rolü" süreç supervisor'ından farklıdır, raporda ikisi ayrı yazıldı.

## 2. Seçilen mimari

```
Windows host                                                     Docker (dashboard container, read_only, uid 10001)
supervisor.py ──(2 sn, atomik)──► detector/run/export/supervisor.health.json ══ro bind══► /run/ppe-supervisor/…
   ▲ manifest, health.json, status.json (değişmedi)                                     │ SupervisorFeed (1 sn yoklama)
detector.py ── kamera işçileri ──/ingest/frame (INGEST_TOKEN, değişmedi)──► app.py ──► camhealth.build ──► /api/health/cameras
                                                                    cameras tablosu (yalnız id/ad, 30 sn önbellek) ┘
```

### 2.1 Değerlendirilen seçenekler

| Seçenek | Değerlendirme | Karar |
|---|---|---|
| A. Mevcut ingest kanalından gönderim (dedektör ana süreci) | Dedektör ölüyken/geri çekilmedeyken/fatal iken kimse göndermez: "denemeler tükendi" tam da görülmesi gereken anda kaybolur. INGEST_TOKEN olay yazma yetkili, gereğinden geniş. | **Yalnız kamera düzeyi için yeniden kullanıldı** (zaten var olan kare meta'sı) |
| **B. Yerel sağlık dosyasının kontrollü okunması** | Supervisor ağ/token istemez (FAZ 05 kararı korunur), dashboard kapalıyken supervisor etkilenmez, kuyruk yok (yalnız son durum), yazma yetkisi yok. Sınır: aynı host. | **Seçildi** (ayrı beyaz listeli dosya + yalnız o klasör) |
| C. Ayrı telemetri ucu (`/ingest/ops/supervisor`, yeni token) | Supervisor'a gizli bilgi + HTTP istemcisi + yeniden deneme/sınır gerekir; yeni kimlik doğrulama yüzeyi; tek host için kazanç yok. | Reddedildi (çok host'ta FAZ 06-B adayı) |

**Neden mevcut durum dosyası değil de ayrı dosya?** `run/` klasörü `detector.log`, olay geçmişi ve mutlak yollar içeren manifest barındırıyor; tümünü container'a açmak en az yetki ilkesine aykırı. Dışa aktarım klasöründe **yalnız** `supervisor.health.json` bulunur (testte sabitlendi).

### 2.2 Docker Desktop doğrulaması (ön deney, Git dışı)

Host 4 Hz atomik yazım, container (`--network none --read-only --user 10001 --cap-drop ALL`, 64 MB) 20 Hz okuma, 200 yazım,
ACL kısıtlı klasör: container okuyabildi (uid 10001), görünürlük gidiş-dönüş p50 **56 ms**, p95 84 ms, en çok 96 ms;
host `os.replace` hatası **0**; container okumalarının ~%3'ü `os.replace` anında geçici hata (→ ayrıştırıcı bunu "değişim
yok" sayar, durumu bozmaz). **Bulgu:** Docker Desktop (Windows) eksik bind kaynağını `--mount`/`create_host_path: false`
olsa bile **boş klasör olarak oluşturuyor**; supervisor bu nedenle boş/yalnız kendi dosyasını içeren mevcut klasörü de
kısıtlıyor (§3.3) ve overlay açıklaması buna göre yazıldı.

### 2.3 Dedektörü bozmama garantileri

- Dedektör/işçi kodu **değişmedi**; çıkarım döngüsüne tek satır eklenmedi. Dışa aktarım yalnız supervisor'ın mevcut
  durum yazımının devamıdır; istisnası yakalanır, `export.failed` sayılır (`test_export_write_failure_never_affects_supervision`).
- Dashboard dosyayı yalnız okur; dashboard kapalı/yavaşken supervisor ve dedektör etkilenmez (ağ bağlantısı yok).
- Dashboard bağlantı kaybı dedektörü yeniden başlatmaz: teslim sorunları FAZ 05'ten beri yalnız `degraded` bayrağıdır
  (`test_delivery_problems_are_visible_but_never_restart`, değişmeden geçiyor).
- Olay/incident yolu (`/ingest/events`, `/ingest/frame` olayları, outbox) değişmedi; sağlık verisi DB'ye yazılmaz.

## 3. Telemetri veri sözleşmesi — `ppe.supervisor-health/1`

Örnek: `dashboard/tests/fixtures/supervisor_health_v1.json` (supervisor çıktısıyla birebir; `test_output_matches_dashboard_golden_fixture`).

| Alan | Anlam / kural |
|---|---|
| `schema` | `"ppe.supervisor-health/1"`; farklı → belge reddi |
| `instance_id` | Supervisor süreci başına rastgele 16 hex (her başlatmada yeni) |
| `seq` | Örnek içinde her yazımda +1 (boşluk olabilir, gerileyemez) |
| `generated_at` | Host duvar saati — **yalnız bilgi + saat farkı denetimi**, tazelik için kullanılmaz |
| `interval_sec` | Yazım aralığı; bayatlık sınırı `max(stale_sec, min(120, 5×interval))` |
| `supervisor` | `state` (starting/running/backoff/circuit_open/waiting_memory/restarting/fatal/stopping/stopped/completed), `reason` (kod), `health` + `health_reason` (genel etiket, yalnız admin), `uptime_sec`, `breaker {state, trips, consecutive_failures}`, `next_start_in_sec`, `memory_gate {blocked, available_mb, required_mb}`, `last_critical {reason, age_sec}`, `camera_restart` |
| `detector` | `session_id` (supervisor'ın dedektör başlatması başına oturum), `state`, `uptime_sec`, `starts`, `restarts`, `last_restart_age_sec`, `last_exit {class, reason, age_sec, forced}`, `main_loop {state, heartbeat_age_sec}` |
| `cameras.<id>` | `health` (FAZ 05-B etiketi), `state`/`reason`/`severity` (ayrıntı), `flags`, `heartbeat_age_sec` (son kalp atışı), `last_frame_age_sec` (son işlenen kare), `reconnects`, `restarts`, `last_restart_age_sec`, `last_exit`, `breaker`, `next_start_in_sec`, `memory_blocked`, `delivery {state, pending, oldest_pending_age_sec, dead_letters, quarantine, warnings}` |

**Saat kayması:** tüm zamanlar **yaş (sn)** olarak, aynı host saatiyle hesaplanır; dashboard bunlara "gözlemden bu yana geçen
süre"yi (kendi monotonic saati) ekler. Arayüz de yanıtın alınmasından bu yana geçeni ekler → host, Docker VM ve tarayıcı
saatleri farklı olsa da "x sn önce" doğru kalır. Mutlak saatler (`*_at`) dashboard saatinden türetilir.

**Dedektör çalışmıyorken:** son oturumun kameraları süreç durumundan etiket alır (`backoff/circuit_open/waiting_memory` →
`restarting`, `fatal` → `fatal`, `stopped` → `stopped`); eski oturumun kare/kalp atışı yaşları **taşınmaz**.

**İçermedikleri:** PID, dosya yolu, olay geçmişi, uygulama ayrıntı listeleri, kaynak adresi/kullanıcı/parola/token, serbest
metin hata mesajı. Kodlar `^[A-Za-z0-9_:,.\-]{1,80}$` dışındaysa yazılmaz; kamera kimliği desen dışıysa atlanır.

### 3.1 Dashboard doğrulaması (fail-closed)
Tür, aralık, sözlük ve şema denetimi; **tek** geçersiz alan tüm belgeyi reddeder (`invalid`, durum UNKNOWN, yalnız kod
loglanır). Sınırlar: belge ≤ 512 KB, ≤ 256 kamera, liste ≤ 16. Yarım JSON geçici hata sayılır.

### 3.2 API durum eşlemesi

| API | Supervisor kamerası | Yalnız ingest (supervisor yok/kamera dışarıda) |
|---|---|---|
| HEALTHY | `healthy` **ve** dashboard'a 20 sn içinde kare gelmiş | taze kare + `connected` + sinyal/teslim bayrağı yok |
| DEGRADED | `degraded` (frozen/no_signal/lagging/stalled/teslim/donma-kapalı), `healthy` ama panele veri gelmiyor (`dashboard_not_receiving`) | sinyal bayrağı, teslim sorunu; **supervisor yapılandırılmış ama güncel değilse** (`supervisor_unavailable`) |
| DISCONNECTED | `disconnected` (kamera kaynağı yeniden bağlanıyor) | `reconnecting`/`disconnected` |
| RESTARTING | `restarting` (işçi çöktü, devre açık, bellek bekleme, donma), `starting` | `starting` |
| FATAL | `fatal` (restart_storm, yapılandırma, model, outbox, çakışma, kilit) | — (bilinemez) |
| UNKNOWN | `unknown`, `stopped`, geçersiz/bayat veri | 20 sn veri yok, sağlık özeti yok, analiz bitti; yalnız DB'de bilinen kamera |

Kurallar: kaynaklar yalnız **kötüleştirir** (supervisor "healthy" + taze ingest "bağlantı yok" → DISCONNECTED; tersi hiç
iyileştirmez); olay sayısı hiçbir kuralda girdi değildir; bağlantı kopması (DISCONNECTED) ile görüntünün işlenememesi
(DEGRADED: no_signal/frozen/stalled) ayrıdır; bilinmeyen hiçbir şey HEALTHY olmaz. Kapsam notları (`unevaluated_*`)
sağlık arızası sayılmaz (FAZ 9 tanımı).

### 3.3 Klasör izinleri
Supervisor dışa aktarım klasörünü oluşturursa yalnız kullanıcı + SYSTEM + Administrators (yeni `run/` içinde ise devralır;
ölçüm: `(I)` ile yalnız bu üç hesap). Klasör zaten varsa ama boşsa veya yalnız kendi dosyasını içeriyorsa (Docker Desktop'ın
oluşturduğu durum) da kısıtlar; başka dosya içeren klasöre dokunmaz.

## 4. Geliştirmeler

### 4.1 Backend (`dashboard/camhealth.py` yeni, `app.py`, `db/history.py`, `auth/routes.py`)
- `SupervisorFeed`: arka plan iş parçacığı dosyayı 1 sn'de bir okur (istek yolunda dosya okunmaz → seyrek istek "şimdi
  değişti" yanılgısı yaratmaz); yalnız son geçerli belge bellekte.
- `GET /api/health/cameras` (viewer+): kapsamdaki kameralar = `cameras` tablosu ∪ canlı ingest ∪ dışa aktarımdaki kimlikler;
  önce sorunlular sıralı; `counts`, `supervisor` bloğu, `inventory` (DB okunamazsa `unavailable`, canlı veriyle sürer),
  `poll_after_sec: 10`.
- `GET /api/health/cameras/{camera_id}` (viewer+): tek kamera; kapsam dışı/bilinmeyen/geçersiz kimlik aynı **404**.
- `/api/ops/metrics` (admin): `supervisor_health` (tazelik, saat farkı, okuma/geçersiz/tekrar sayaçları).
- `/api/auth/me`: `permissions.camera_health`.
- `history.camera_inventory`: yalnız id/ad/son görülme (alt sorgu yok), 30 sn önbellek.
- **Kontrol/yeniden başlatma ucu yok**; sağlık verisi DB'ye yazılmaz; migration yok.

### 4.2 Frontend (`static/index.html`; yeni framework yok)
"Kamera Sağlığı" sekmesi (tüm roller): süreç gözetimi şeridi, 6 durum sayacı, kamera kartları (ad, kimlik, rozet, Türkçe
açıklama, son sinyal, son başarılı görüntü işleme, son yeniden başlatma + sayı, sonraki deneme, devre kesici, veri
güncelliği, DB'deki son kayıt). Rozet = **simge + metin + renk** (beyaz metinli dolgular iki temada ≥ 4,5:1);
"Bilgi alınamıyor" şeffaf zemin + kesik gri kenarlık (asla yeşil). Yükleniyor / boş / hata durumları; yoklama yalnız ekran
açık ve sekme görünürken 10 sn'de bir; 25 sn güncellenemezse son bilinen durum, tazelik ve ileriye dönük tahminler
gösterilmez ("Bilgi alınamıyor"). Admin'e katlanmış "Teknik ayrıntı". Çıkışta veriler DOM'dan silinir, yoklama durur.
Tüm değerler `textContent` ile yazılır (XSS testi). Canlı izleme ekranı değiştirilmedi.

Ekran görüntüleri (Git dışı, oturum klasörü): admin genel görünüm, supervisor durdu, 390 px mobil, koyu tema, API hatası,
kapsamlı kullanıcı, izleyici.

### 4.3 Supervisor (`detector/supervisor.py`)
`health_export()` (saf, beyaz liste), örnek kimliği + seq, `--export-dir` / `SUPERVISOR_EXPORT_DIR`, `--export-health 0|1`,
durum dosyasında `export {enabled, seq, written, failed}`. `docker-compose.observability.yml` (isteğe bağlı overlay, salt
okunur bağlama). `docs/DEPLOYMENT.md` bölümü.

## 5. Durum / tazelik davranışları (hepsi testli)

| Senaryo | Davranış | Test |
|---|---|---|
| Dashboard yeni açıldı, dosya var | İlk görülen örnek doğrulanmamış (`stale`) → seq ilerleyince `fresh` (~2 sn) | `test_first_sight_is_unconfirmed_until_seq_advances` |
| Supervisor kontrollü durdu | Son belge `stopped`, ardından yazım yok → 15 sn'de `stale`, UNKNOWN | `test_real_supervisor_fresh_then_stop_makes_data_unusable` |
| Supervisor **öldürüldü** (dosya "healthy" kalır) | `stale`; kamera hiçbir koşulda HEALTHY değil; taze kare varsa DEGRADED `supervisor_unavailable` | `test_killed_supervisor_last_healthy_file_is_never_shown_healthy`, bind-mount aracı (14,2 sn) |
| Aynı seq, yeni `generated_at` | Değişim sayılmaz → bayatlar | `test_freshness_uses_observed_change_not_file_timestamps` |
| Dashboard duvar saati 3 gün ileri atladı | Tazelik etkilenmez (monotonic) | `test_wall_clock_jump_on_dashboard_does_not_change_freshness` |
| Host ↔ container saat farkı > 300 sn | Belge güvenilmez (`clock_skew`), UNKNOWN | `test_large_clock_skew_rejects_…`; gerçek dosyada da yakalandı |
| Aynı örnekte seq geriledi (geri yüklenmiş dosya) | Reddedilir (`seq_regressed`) | `test_seq_regression_same_instance_is_rejected_as_replay` |
| Başka örneğin eski dosyası (büyük seq) | Hiç `fresh` olmaz | `test_old_file_from_other_instance_never_becomes_fresh` |
| Yeni supervisor / yeni dedektör oturumu | Eski durumu devralmaz; önce doğrulanır | `test_new_instance_and_session_do_not_inherit_previous_state`, gerçek süreçli eşi |
| Kamera işçisi çöktü | RESTARTING (`worker_crash`) → HEALTHY, `restarts=1`, diğer kamera hep HEALTHY | `test_camera_crash_is_restarting_then_healthy_with_restart_info` |
| Bozuk belge | Tamamı reddedilir, yalnız kod loglanır | 17 parametreli + `test_invalid_document_is_fail_closed…` |
| Yarım okuma / paylaşım ihlali | Durum değişmez, sayılır | `test_transient_read_errors_and_missing_file` |
| Supervisor kapalı (yapılandırılmamış) | Yalnız ingest; şerit "Bağlı değil" | `test_feed_disabled_uses_ingest_only` |

## 6. Yetkilendirme

| Rol | Görür | Görmez |
|---|---|---|
| viewer | Kapsamdaki kameraların durum, neden kategorisi, yaşlar/zamanlar, yeniden başlatma sayısı, devre kesici; süreç gözetimi durumu | Teknik blok, oturum/örnek kimliği, genel sağlık nedeni (diğer kameraları sızdırabilir), ham kodlar |
| supervisor (user) | viewer ile aynı (sağlık operasyonel veridir; görüntü/kişisel veri içermez) | aynı |
| admin | + teknik blok: ham durum/neden/bayrak, teslim kuyruğu, oturum/örnek kimliği, saat farkı, feed sayaçları, son bilinen durum | PID, dosya yolu, kaynak adresi, token (hiçbir rolde yok) |

Testler: oturumsuz 401; kapsamlı viewer/supervisor yalnız kendi kamerası, başka kamera 404 (var/yok sızmıyor), yanıtta
başka kamera kimliği yok; admin tümü + teknik; tüm rollerde parola/kaynak/token/yol/PID yok (kanarya); sağlık
istekleri DB'ye yazmıyor, `audit_log` değişmiyor, incident yaşam döngüsü aynı.

## 7. Performans ve kaynak (sahte süreçler; gerçek model/GPU sonucu DEĞİLDİR)

### 7.1 Supervisor ve dashboard işleme (`tools/reliability/health_probe.py`, Windows, Python 3.12)

| Kamera | Dışa aktarım üret + yaz p50 / p95 | Dosya | Dashboard okuma+ayrıştırma p50 | Belge belleği | Değerlendirme p50 |
|---|---|---|---|---|---|
| 4 | 1,33 / 1,86 ms | 3,4 KB | 0,29 ms | 12 KB | 0,05 ms |
| 16 | 1,81 / 2,46 ms | 10,9 KB | 0,28 ms | 32 KB | 0,18 ms |
| 64 | 3,55 / 4,25 ms | 41 KB | 0,72 ms | 144 KB | 0,75 ms |
| 256 | 11,2 / 19,4 ms | 161 KB | 2,46 ms | 623 KB | 3,43 ms |

Gerçek supervisor süreci (sahte dedektör, 2 kamera, 60 sn × 2 tekrar, ölçülen süreç venv başlatıcısı değil asıl yorumlayıcı):

| | Dışa aktarım KAPALI | AÇIK |
|---|---|---|
| Supervisor RSS medyan | 26,96 / 27,18 MB | 26,98 / 27,06 MB (fark gürültü içinde, < 0,2 MB) |
| Supervisor CPU | 0,17 / 0,27 sn/dk | 0,30 / 0,31 sn/dk (≈ +0,1 sn/dk ≈ çekirdeğin %0,2'si) |
| Yazım / hata | — | 33 / 0, 32 / 0 |
| Dışa aktarım klasörü | — | **1 dosya, 1 939 bayt** (sabit) |

### 7.2 API (`dashboard/tests/perf_health.py`, izole PostgreSQL 17, süreç içi istemci — ağ yok)

| Kamera | Admin p50 / p95 | Kapsamlı viewer (4) p50 | Kamera listesi önbellek dışı p50 | Admin yanıtı | 10 sn yoklamada admin/dk |
|---|---|---|---|---|---|
| 4 | 5,1 / 7,1 ms | 4,6 ms | 6,7 ms | 5,1 KB | 30 KB |
| 16 | 5,4 / 6,7 ms | 4,7 ms | 7,3 ms | 16 KB | 98 KB |
| 64 | 7,3 / 10,4 ms | 4,8 ms | 9,0 ms | 61 KB | 367 KB |
| 255 | 13,2 / 14,7 ms | 5,0 ms | 16,7 ms | 240 KB | 1,4 MB |

Arayüz yükü: açık ekran başına 6 istek/dk (gizli sekmede ve başka ekranda 0 — tarayıcıda ölçüldü); kamera listesi DB
sorgusu en çok 30 sn'de bir (tüm kullanıcılar için ortak).

### 7.3 Uçtan uca aktarım (`tools/reliability/health_bindmount_check.py`)
Gerçek supervisor (host, ACL'li klasör) → Docker Desktop salt okunur bind mount → `ppe-dashboard:faz9-rel` container'ı
(ağ yok, salt okunur kök, uid 10001, 128 MB) içinde gerçek `SupervisorFeed`: ilk `fresh` + 2 kamera `healthy` 1,5 sn;
container klasöre **yazamadı**; supervisor öldürüldü (dosya "healthy" kaldı) → **14,2 sn** sonra `stale` (sınır 15 sn);
yeni örnek önce doğrulanmamış, ~2 sn sonra `fresh`; okuma hatası 0; artık süreç 0.

### 7.4 Kopukluk sırasında biriken iş
Yok (tasarım gereği): dosya her yazımda üzerine yazılır (tek dosya, ~2 KB), dashboard yalnız son belgeyi tutar, kuyruk/arşiv
yok. Dashboard kapalıyken supervisor tarafında bellek/ağ birikimi yoktur (ölçüm §7.1: klasör sabit 1 dosya).

### 7.5 BLOCKED
Gerçek CUDA dumanı ve 4 kameralı kabul testi **başlatılmadı** (kullanılabilir RAM ~1,2 GB; 4 kamera ≥ 3,5 GB kararlı /
~6,4 GB başlangıç gerekir). Yukarıdaki sayılar gerçek model/GPU performansına genellenmez; dışa aktarım çıkarım
sürecine hiç girmediği için çıkarım gecikmesine etkisi yapısal olarak sıfırdır, ancak ölçülmemiştir.

## 8. Test sonuçları (hepsi bu fazda, son kod üzerinde koşuldu)

| Paket | Sonuç | Not |
|---|---|---|
| Dedektör paketi (Windows, Python 3.12.6, `DETECTOR_ENV_FILE=none`, `PYTHONUTF8=1`) | **591 PASS** (0 başarısız) | 572 → 591; yeni `test_health_export.py` (19) |
| — değişen test | `test_supervisor_outbox`: "supervisor yalnız kendi dosyaları" listesine `export/` eklendi + klasörde yalnız `supervisor.health.json` olduğu sınandı | Davranış sözleşmesi genişledi, gevşetilmedi |
| Dashboard pytest (izole PostgreSQL 17.11, Linux container, Python 3.11) | **524 PASS** (0 başarısız) | 443 → 524; yeni `test_camera_health.py` (81) |
| — değişen test | `test_role_visibility`: `/api/auth/me` izin sözlüğüne `camera_health` | Bilinçli sözleşme ekleme |
| Edge E2E — kamera sağlığı (`ui_check_health.mjs`, yeni) | **16/16 PASS** | 6 durum, ayırt edilebilirlik, bilinmeyen≠yeşil, XSS, gizli bilgi, yoklama sınırı, supervisor durdu/geri geldi, 390 px, koyu tema, API hatası, kapsamlı roller, çıkış |
| Edge E2E — geçmiş/inceleme (`ui_check.mjs`) | **42/42 PASS** | Gerileme yok |
| Edge E2E — canlı izleme/rol (`ui_check_10a7.py`, 7 genişlik) | **153/153 PASS** | Gerileme yok |
| Uçtan uca bind mount (`health_bindmount_check.py`) | **PASS** | §7.3 |
| Gizli bilgi denetimi (`secret_audit.py --prod-root ppe-split-main`) | **PASS** | 253 izlenen + 10 aday dosya, 8,98 MB geçmiş, 10 test container'ı, kanıt klasörü: 0 eşleşme |
| Compose overlay | **PASS** (`docker compose config`, yalnız render) | Uygulanmadı |
| Docker proje izolasyonu | **PASS** | Yalnız `ppe-review-*` etiketli test container/ağ ve `ppe-obs-*` geçici container'ları; `ppe-split` projesi ve başka projelerin container'larına komut yok |
| Linux | Dashboard tarafı **PASS** (Linux container); supervisor dışa aktarımının Linux'ta yazılması **NOT_TESTED** (pytest yok imajda; FAZ 05-B ile aynı sınır) | |
| macOS | **NOT_TESTED** | |
| Gerçek CUDA / 4 kamera kabul | **BLOCKED** (RAM) | |

## 9. Kalan riskler

| ID | Öncelik | Risk | Öneri |
|---|---|---|---|
| R1 | **P0** | Gerçek dedektör (torch/CUDA) supervisor altında hiç koşulmadı (FAZ 05-B B1 açık) | Üretim öncesi zorunlu duman; sağlık ekranı o koşuda gözle de doğrulanmalı |
| R2 | P1 | Yalnız tek host: dedektör başka makinedeyse supervisor bilgisi gelmez (ekran "Süreç gözetimi bilgisi alınamıyor" gösterir — yanıltmaz ama eksik) | FAZ 06-B: imzalı, ayrı yetkili telemetri ucu |
| R3 | P1 | Docker Desktop eksik bind kaynağını oluşturuyor (`create_host_path: false` etkisiz) | Belgelendi; supervisor boş klasörü kısıtlıyor; overlay'i supervisor'dan sonra açın |
| R4 | P1 | WSL2 saat kayması > 300 sn olursa supervisor verisi reddedilir (güvenli taraf, ama UNKNOWN) | Gözlemlenirse `SUPERVISOR_HEALTH_MAX_SKEW_SEC` artırılabilir; skew admin metriklerinde |
| R5 | P2 | `cameras` tablosunda "devre dışı" bayrağı yok: eski test kameraları listede "Bilgi alınamıyor" kalır | Envanter yönetimi (kamera arşivleme) |
| R6 | P2 | 255 kamerada admin yanıtı 240 KB/istek | Gerekirse sayfalama/ETag; bugünkü 4 kamerada 5 KB |
| R7 | P2 | Uyarı/bildirim yok: sorun ancak ekran açıkken görülür | FAZ 06-B |
| — | — | FAZ 05/05-B açık riskleri (B2–B6, R4–R12) | Değişmedi |

## 10. Production GO / NO-GO

**NO-GO (üretime alma için)** — bu faz üretim kapsamı dışında; teknik kısım hazır ama:
1. R1 (gerçek dedektör dumanı) BLOCKED; supervisor hâlâ üretimde etkin değil (FAZ 05 §10 engelleri geçerli).
2. Dashboard imajı yeniden oluşturulmadı/sürümlenmedi (`scripts/build_image.py --release` + RC süreci gerekir).
3. Overlay açılmadan önce supervisor'ın üretim makinesinde en az bir kez çalışıp klasörü oluşturması gerekir.

Overlay olmadan yeni imaj dağıtılırsa ekran yalnız ingest verisiyle çalışır ("Süreç gözetimi bağlı değil") — bu yol
supervisor gerektirmez ve migration içermez; ayrı bir karar olarak daha erken alınabilir.

Bu fazda üretime dokunulmadı: ana PostgreSQL başlatılmadı/okunmadı, `ppe-split` compose projesine komut verilmedi (yalnız
`config` render'ı), `ppe-dashboard:latest` ve RC etiketleri değişmedi, gerçek `.env` değerleri test süreçlerine aktarılmadı
(gizli bilgi denetimi yalnız karşılaştırma için okudu), `%LOCALAPPDATA%\PPE-Detector\camera-locks` kullanılmadı, Görev
Zamanlayıcı yok, `best.pt` ve kamera yapılandırması değişmedi, başka projelerin (career-agent) container'larına dokunulmadı.

## 11. Git durumu

- Çalışma alanı `C:\Users\PC\Desktop\ppe-split-integration`, branch `integration/faz-01`, taban `339b484`.
- Ayrı branch açılmadı: değişiklik eklemeli (yeni salt-okunur uçlar, yeni sekme, supervisor'da ek dosya yazımı); şema,
  kimlik doğrulama modeli, dedektör karar/teslim yolu değişmedi.
- **Tek commit:** kod + testler + araçlar + overlay + `DEPLOYMENT.md` + bu rapor. SHA teslim mesajında / `git log -1`.
- Push / PR / merge **yapılmadı**. `ppe-split-main` (`github-main`, kullanıcının bekleyen değişiklikleri) değiştirilmedi.
- Ham ölçüm çıktıları, ekran görüntüleri ve ön deney betiği Git dışında (oturum geçici klasörü).

## 12. FAZ 06-B önerileri

1. **Bildirim:** FATAL / uzun DISCONNECTED / supervisor bilgisi yok durumlarında e-posta veya mesaj (eşik + susturma +
   yalnız durum değişiminde; kişisel veri yok).
2. **Çok host:** dedektör başka makinedeyse ayrı, yalnız "sağlık yazma" yetkili token ile imzalı `/ingest/health`
   (HMAC + örnek/seq + boyut sınırı + hız sınırı), bu fazdaki aynı doğrulayıcı ve tazelik kuralları.
3. **Kısa geçmiş:** kamera başına son N durum değişimi (bellekte, sınırlı) veya günlük erişilebilirlik özeti (tek satır/gün
   — sınırsız telemetri tablosu değil).
4. **Envanter:** kamerayı "arşivle/devre dışı" işaretleme (eski kameralar ekranı kirletmesin).
5. **Gerçek dumanın parçası olarak** ekranın gerçek CUDA koşusunda gözle doğrulanması (R1).
6. Canlı izleme karolarına sağlık rozetinin (aynı API) küçük bir göstergesi — canlı ekran yeniden tasarlanmadan.
