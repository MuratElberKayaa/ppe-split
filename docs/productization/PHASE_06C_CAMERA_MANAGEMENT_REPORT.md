# FAZ 06-C — Kamera Yönetimi ve Güvenli Yapılandırma Raporu

| | |
|---|---|
| **Sonuç** | **KISMEN TAMAM (güvenle uygulanabilen kısım tamam; kimlik bilgisi yönetimi BLOCKED).** Dashboard'da **Kameralar** sekmesi: yönetici kamera ekler, ad/saha/adres düzenler, SSRF korumalı bağlantı testi yapar, pasifleştirir/etkinleştirir, `.env` ile tanımlı mevcut kamerayı **aynı kimlikle** yönetime alır; diğer roller kapsamındaki kameraları okur. Kayıtlı (istenen) yapılandırma ile dedektörde **uygulanan** yapılandırma ayrı izlenir (PENDING / APPLIED / FAILED). Uygulama, dedektör bilgisayarında açık bir operatör prosedürüyle (`camconfig.py sync` + yeniden başlatma) yapılır; canlı yeniden yükleme ve uzaktan yeniden başlatma **eklenmedi**. **Kullanıcı adı/parola arayüzden girilemez — BLOCKED** (güvenli saklama altyapısı yok; düz metin saklanmadı). Üretimde hiçbir şey değiştirilmedi |
| Taban | `integration/faz-01` @ `feb9917` (FAZ 06-B), çalışma ağacı temizdi |
| Değişmeyenler | `best.pt`, YOLO/ByteTrack/PPEMonitor/IncidentTracker karar yolu, `outbox.py`, `protocol.py`, `camlock.py`, `camwatch.py`, `supervisor.py`, `runstate.py`, snapshot saklama/imha, ingest olay sözleşmesi, ana PostgreSQL, üretim imajı ve `.env` dosyaları |

## 0. Kabul ölçütleri

| # | Ölçüt | Sonuç | Kanıt |
|---|---|---|---|
| 1 | Mevcut kamera mimarisi analiz edildi | **PASS** | §1 |
| 2 | Yetkili kullanıcı envanteri yönetebiliyor | **PASS** | API 70 test, Edge E2E 17/17 |
| 3 | Bağlantı bilgileri güvenli işleniyor | **PASS** (kimlik bilgisi dashboard'a hiç girmiyor) / **BLOCKED** (arayüzden kimlik bilgisi girişi) | §3 |
| 4 | RTSP testi izinli hedeflerle sınırlı | **PASS** | §4; `test_camera_management.py` politika/DNS/sahte RTSP testleri + E2E (gerçek politika, geri döngü istisnası yok) |
| 5 | Kamera bazlı yetkilendirme korunuyor | **PASS** | §6 |
| 6 | Kayıtlı ve uygulanan yapılandırma ayrı | **PASS** | §5 |
| 7 | Pasifleştirme geçmişi silmiyor | **PASS** | `test_disabled_camera_is_quiet_and_distinct_from_disconnected` |
| 8 | Supervisor ve kamera kilitleri bozulmadı | **PASS** | Dedektör paketi (kilit/supervisor/outbox) değişmeden geçiyor; kilit kimliği kimlik bilgisinden bağımsız (§7) |
| 9 | 06-A/06-B sağlık ve uyarılar tutarlı | **PASS** | Pasif = "Pasif" (Bağlantı yok değil), uyarı yok; sağlık E2E 20/20 |
| 10 | Frontend, backend ve güvenlik testleri | **PASS** | §9 |
| 11 | Üretim değiştirilmedi | **PASS** | §12 |

## 1. Mevcut kamera yapılandırma mimarisi (`feb9917`, koddan doğrulandı)

| Soru | Yanıt |
|---|---|
| 1. Kamera tanımları nerede? | Yalnız **dedektör bilgisayarında**: `detector.parse_sources()` öncelik sırası komut satırı > `detector/.env` (`VIDEO_SOURCES`, `SOURCE_n`, `YOUTUBE_n`) > `sources.txt` > `videos/` > `VIDEO_SOURCE`. Üretim `.env`'inde `VIDEO_SOURCES`, `YOUTUBE_1/2` var (değerler okunmadı, yalnız anahtar adları). Dashboard'daki `cameras` tablosu bir **gözlem** kaydıdır (ilk olay/canlılık kaydında oluşur). |
| 2. RTSP adresleri nasıl yükleniyor? | `.env` satırında tam URL (kimlik bilgisi dahil, düz metin) → `protocol.camera_entries` → kamera başına süreç `cv2.VideoCapture`. Gönderilen kare meta'sında ve run kaydında yalnız maskeli adres (`redact_source`). |
| 3. `.env`/PostgreSQL/diğer | Dedektör: `detector/.env` (kaynaklar, `INGEST_TOKEN`). Dashboard: kök `.env` (DB parolaları, `INGEST_TOKEN`). PostgreSQL'de kamera adresi/kimlik bilgisi **yok**. Dashboard'da şifreleme kütüphanesi/anahtar yönetimi **yok** (`requirements.txt`). |
| 4. Dedektör kameraları ne zaman başlatıyor? | Yalnız `main()` açılışında, bir kez; kamera başına `mp.spawn` süreci. |
| 5. Çalışırken ekleme/çıkarma? | **Yok.** Ne dedektör ne supervisor çalışan süreçte kaynak listesini yeniden okur (supervisor `.env` okumaz). |
| 6. Worker başlatma/durdurma | `camwatch.watch` + kamera bazlı kurtarma (05-B): çöken işçi yalnız kendisi yeniden başlar; durdurma `stop` olayı/dosyası ile. |
| 7. Kimlik ilişkileri | `camera_id` (sabit, `[kimlik]` öneki) → olay/incident/run/`cameras.id`/kullanıcı `camera_scope`/sağlık; `run_id` her bağlantı/döngüde yeni; supervisor örneği/oturumu (06-A) kameradan bağımsız. |
| 8. Kamera kilitleri | Anahtar = (dashboard, `camera_id`) + kimlik bilgisiz normalize kaynak. Ad veya parola değişince kilit kimliği **değişmez**; host/yol değişince yeni kaynak sayılır. Aynı kaynak iki kimlikle → kod 2. |
| 9. Kamera kapanınca veri | Outbox kamera başına SQLite; bekleyen olaylar kalır ve kamera yeniden açılınca aynı kimliklerle gider. Incident/snapshot kayıtları dashboard'da; kamera kaldırılınca hiçbiri silinmez. |
| 10. Pasif kamera sağlıkta | Önceden kavram yoktu: veri gelmeyen kamera "Bilgi alınamıyor"/"Bağlantı yok" ve uyarı üretirdi. |
| 11. RBAC yeterli mi? | Roller (viewer < supervisor < admin) + kamera kapsamı + CSRF + denetim kaydı mevcut ve yeterli; yalnız yönetim uçları eklendi. |
| 12. Host ↔ Docker eşitleme | Mevcut tek kimlikli kanal: dedektör → dashboard HTTP (`INGEST_TOKEN`). Dashboard host dosya sistemine yazamaz (06-A bağlaması salt okunur). |

**Sonuç:** Dashboard'un dedektöre "uygula" diyebileceği güvenli bir kanal ve dedektörde canlı yeniden yükleme yok;
kimlik bilgisi için güvenli depo yok. Bu nedenle en küçük güvenli mimari: **dashboard = istenen yapılandırmanın
(kimlik bilgisiz) tek kaynağı**, **dedektör bilgisayarı = uygulama + gizli bilgi**, aradaki adım operatörün açık komutu.
Paralel bir yapılandırma sistemi kurulmadı: dedektör aynı `parse_sources` → `camera_entries` → kilit → işçi yolunu kullanır.

## 2. Mimari ve yapılandırma yaşam döngüsü

```
Yönetici (Kameralar) ──PATCH/POST (CSRF, revizyon)──► camera_configs (istenen; kimlik bilgisi YOK)  config_version++
                                                         │ GET /ingest/cameras/config (INGEST_TOKEN)
Dedektör bilgisayarı: python camconfig.py sync ◄─────────┘
   doğrula + detector/.env CAMERA_CRED_<id> + aynı kaynak denetimi ─► cameras.json (atomik, .bak) ─► POST /ingest/cameras/report (staged|failed)
   operatör: supervisor.py stop / run ─► detector.parse_sources (+ CAMERA_CONFIG_FILE) ─► işçi kareleri meta.config_version taşır
Dashboard: istenen sürüm == bildirilen sürüm ─► APPLIED
```

| Durum | Ne zaman | Arayüz |
|---|---|---|
| **PENDING** `awaiting_sync` | Kaydedildi, dedektör bilgisayarına alınmadı | "Beklemede — 'python camconfig.py sync' çalıştırılmalı…" |
| **PENDING** `awaiting_restart` | `sync` dosyayı yazdı (staged), dedektör henüz eski sürümle/yok | "…dedektör yeniden başlatılınca uygulanır" |
| **APPLIED** | Etkin: dedektör karede aynı `config_version`'ı bildiriyor. Pasif: staged ve kamera artık veri göndermiyor | "Uygulandı" (sağlık ayrı sütun: uygulanmış ama bağlantısı kopuk kamera = Uygulandı + Bağlantı yok) |
| **FAILED** | `sync` bu sürüm için hata bildirdi (`credential_missing`, `credential_invalid`, `duplicate_source`) veya dedektör bu sürümle yapılandırma kaynaklı ölümcül (`configuration`, `instance_conflict`, `camera_lock_unavailable`) | "Uygulanamadı" + Türkçe neden |
| NOT_MANAGED | `.env` ile tanımlı eski kamera | "Yönetilmiyor" + "Yönetime al" |

Kurallar: HTTP 2xx veya kayıt "uygulandı" anlamına gelmez; dashboard yeniden başlarsa ilk kareye kadar PENDING
(DB'de uygulanan sürüm tutulmaz — dedektörden doğrulanmamış bilgi gösterilmez). `config_version` yalnız dedektörü
ilgilendiren değişiklikte (ad, kaynak, kimlik bilgisi gereksinimi, etkin/pasif) artar; saha/bölüm yalnız gösterimdir.

## 3. Kimlik bilgisi ve RTSP güvenliği

- **Dashboard'da kimlik bilgisi yok.** `camera_configs` yalnız şema/host/port/yol tutar (0008 CHECK kısıtları da `@`,
  boşluk, kontrol karakteri reddeder). Host alanına `kullanici:parola@` veya yola `?token=/password=/...` yazılırsa
  422 döner; **girdi yanıta, loga ve denetim kaydına geri yazılmaz** (test: gizli değer yanıt, `camera_configs` ve
  `audit_log` içinde yok). Doğrulama hataları alan + sabit Türkçe mesajdır.
- **Arayüzde parola alanı yok** (daha önce kaydedilmiş parola geri gösterilemez; zaten yok). Formda nereye ve hangi
  adla yazılacağı (`CAMERA_CRED_<kimlik>`) gösterilir.
- **Dedektör bilgisayarı:** kimlik bilgisi mevcut yöntemle `detector/.env` içinde kalır (`CAMERA_CRED_<id>=kullanici:parola`);
  `camconfig.py` URL'yi açılışta kurar ve parolayı URL kodlar. `cameras.json`, `sync` çıktısı ve dashboard'a giden rapor
  kimlik bilgisi içermez (test: özel karakterli parola hiçbir çıktıda yok). Windows süreç ortamında ad büyük harfe
  çevrilir; arama buna göre yapılır (bulundu ve düzeltildi).
- **Atomik ve geri alınabilir:** `sync` önce doğrular, sonra `tmp + os.replace` ile yazar, önceki sürüm `.bak`;
  `rollback` iki yönlü. Bir kamerada sorun varsa dosya yazılmaz (hep ya da hiç) — "parola girilmedi diye mevcut
  yapılandırma silinmez" ilkesinin karşılığı. Dashboard'daki düzenleme kimlik bilgisine hiç dokunmaz.
- **Makine uçları:** `INGEST_TOKEN` yapılandırılmamışsa `/ingest/cameras/config` 403 (yapılandırma kimliksiz
  paylaşılmaz); token middleware'de gövdeden önce denetlenir; rapor gövdesi ≤ 64 KB, ≤ 256 kamera, sabit sözlük
  nedenleri; eski/gelecek sürüm ve bilinmeyen kamera yok sayılır (tekrar/geri yükleme).
- **BLOCKED — arayüzden kimlik bilgisi yönetimi:** güvenli saklama için anahtar yönetimi (KMS/DPAPI/age anahtarları
  ve rotasyonu) projede yok; düz metin DB saklaması bilinçli olarak yapılmadı. FAZ 06-D önerisi §11.

## 4. Bağlantı testi (SSRF korumalı)

| Katman | Uygulama |
|---|---|
| Yetki | Yalnız admin + CSRF; kayıtlı kamera için kapsam (kapsam dışı 404) |
| Nereden | **Dashboard container'ının ağından** (yanıtta `tested_from: "dashboard"` ve arayüzde yazılı). Dedektör bilgisayarının erişimi farklı olabilir |
| Protokol | Yalnız `rtsp`/`rtsps`; RTSP `OPTIONS` (kimlik bilgisi **yok**); yanıt metni geri dönmez, yalnız sabit sonuç kodu + RTSP durum kodu |
| Hedef politikası | Operatör izin listesi `CAMERA_ALLOWED_NETWORKS` (boşsa test KAPALI: `policy_not_configured`) + `CAMERA_ALLOWED_PORTS` (varsayılan 554, 8554, 322). İzin listesinden bağımsız **her zaman** reddedilenler: 127/8, ::1, 0/8, 169.254/16 (metadata), fe80::/10, çok noktaya yayın, 240/4, 100.100.100.200, fd00:ec2::254, 192.168.65/24 (Docker Desktop), 172.17/16 (docker0), 172.31.250.0/28 (LAN vekil ağı), IPv4-mapped IPv6. Tek etiketli adlar (`db`, `dashboard`), `localhost`, `*.internal`, `host.docker.internal` kayıtta da reddedilir |
| DNS | Bir kez çözülür (2 sn sınır, ayrı iş parçacığı havuzu); **tüm** adresler izinli olmalı (biri bile iç adres → ret); bağlantı doğrulanan IP'ye yapılır (yeniden çözümleme/rebinding yok) |
| Yönlendirme | İzlenmez (`redirect_not_followed`) |
| Sınırlar | 3 sn toplam zaman aşımı, en çok 4 KB okuma, kullanıcı başına 6 test/dk, süreç genelinde aynı anda 2 test (aşılırsa 429); sonuç `test_at/test_result` olarak kaydedilir ve `camera_test` denetim kaydı yazılır |
| Anlamı | `rtsp_ok` / `rtsp_auth_required` = "bu adreste RTSP sunucusu yanıt verdi". Görüntü akışı ve parola **doğrulanmaz** (arayüzde yazılı) |

## 5. Backend değişiklikleri

- **Migration 0008** `camera_configs` (eklemeli; neden gerekli: `cameras.name` dedektörce sürekli ezilir, yönetim
  alanları ve uygulama durumu için yer yok). 11 CHECK + benzersiz kaynak `(şema, host, port, yol)` + FK'ler RESTRICT.
  Geri alma veri varken durur. **Yalnız izole PostgreSQL 17'de** uygulandı/sınandı; ana DB'ye uygulanmadı.
  `ppe_app` rolünün DELETE yetkisi yok → yönetilen kamera silinemez.
- `dashboard/camconf.py` (stdlib): doğrulama/normalizasyon (kilitle aynı kural), `config_state`, `Policy`, `probe`, `Limiter`.
- `dashboard/db/camconfigs.py`: oluştur/yönetime al, iyimser kilitli güncelle (`revision`), sync sonucu, test sonucu.
- `app.py`: `GET /api/cameras`, `GET /api/cameras/{id}` (viewer+), `POST /api/cameras`, `PATCH /api/cameras/{id}`,
  `POST /api/cameras/{id}/enable|disable`, `POST /api/cameras/test` (admin + CSRF), `GET /ingest/cameras/config`,
  `POST /ingest/cameras/report` (makine). **Silme ve uzaktan yeniden başlatma ucu yok.**
- Sağlık: envanter yönetilen ad/saha/pasif bilgisini taşır; pasif + veri yok → `UNKNOWN/disabled` ("Pasif");
  pasif istendiği hâlde veri gelen kamera gerçek durumuyla + not; izleyici pasif kameradan uyarı üretmez.
- Denetim: `camera_config` (create/update/enable/disable; değişen alan ADLARI + sürüm) ve `camera_test` (sonuç kodu).
- `scripts/ppe_ops.py` isteğe bağlı tablo listesine `camera_configs` (yedek sayımları).
- `docker-compose.yml`: `CAMERA_ALLOWED_NETWORKS` (boş) ve `CAMERA_ALLOWED_PORTS` aktarımı.

## 6. Frontend ve yetkilendirme

**Kameralar** sekmesi (tüm roller): ad + kimlik (+ admin'e kimlik bilgisiz adres), saha/bölüm, yapılandırma rozeti
(kesik kenarlı, sağlık rozetinden ayrı) + Türkçe neden/talimat, etkin/pasif isteği, gerçek sağlık, son bağlantı testi,
son değişiklik, işlemler. Admin: Kamera ekle, Düzenle, Pasifleştir/Etkinleştir (onay: geçmiş silinmez), Test,
Yönetime al; herkes: "Sağlık" (sağlık ekranına geçiş). Form: kimlik (sonradan salt okunur), ad, saha, protokol,
host, port, yol, "kimlik bilgisi istiyor" + `CAMERA_CRED_<kimlik>` açıklaması, kaydetmeden bağlantı testi,
alan bazlı hata (aria-invalid + odak), yinelenen kamera ve eşzamanlı değişiklik (409: güncel sürüm yüklenir,
kullanıcının girdisi korunur), kaydedilmemiş değişiklik uyarısı (Escape/Kapat). Yükleniyor / boş / hata durumları.
Yeni framework yok; tüm yeni adlar `cm`/`CM` önekli ve yinelenen bildirim testi (06-B) yeni kodu da kapsıyor.

| Rol | Görür | Yapamaz |
|---|---|---|
| viewer / supervisor | Kapsamındaki kameraların ad, saha, yapılandırma durumu/nedeni, etkin/pasif isteği, sağlık, son test | Adres/port/yol, sürüm/revizyon/sync ayrıntısı; tüm yazma uçları (403) |
| admin | + adres (kimlik bilgisiz), sürümler, sync | Kapsam dışı kamera oluşturma (403) / görme (404) |

Bilinmeyen ve kapsam dışı kimlikler aynı 404 (var/yok sızmaz). Yazma: CSRF + Origin + `expected_revision`.

## 7. Supervisor, kilit ve veri bütünlüğü

- Kamera **kimliği** yönetimde sabittir (oluşturulunca değişmez); ad/parola değişikliği kilit kimliğini, incident ve
  sağlık ilişkilerini değiştirmez. Yönetime alma aynı kimliği kullandığından geçmiş kayıtlar ve kamera yetkileri
  aynen kalır (test).
- Aynı fiziksel kaynak: dashboard'da benzersiz kısıt (normalize, 409), `sync`'te `camlock.duplicate_sources`
  (yönetilen ↔ yönetilen), açılışta (yönetilen ↔ `.env`) FAZ 05-B kuralı → kod 2. Farklı `OUTBOX_DIR` ile çift işleme
  koruması (kilit) değişmedi; kilit kodu değişmedi.
- Yapılandırma hatası sonsuz döngü üretmez: dosya/kimlik bilgisi sorunu kod 2 (`config_invalid`, supervisor'da fatal,
  yeniden başlatma yok), sağlıkta FATAL/configuration, yönetimde FAILED.
- Pasifleştirme yalnız `desired_enabled=false`'tur: incident, olay, snapshot dosyası, outbox (kamera dosyası diskte
  kalır; kamera yeniden etkinleşince bekleyenler gider) ve `cameras` satırı değişmez; saklama/imha politikası değişmedi.
- 06-B uyarı geçmişi kalıcı denetim olarak sunulmadı; yapılandırma denetimi ayrı `audit_log` kayıtlarıdır.

## 8. Performans (izole container, süreç içi istemci; gerçek model/GPU sonucu DEĞİLDİR)

| Yönetilen kamera | `/api/cameras` admin p50 / p95 | Yanıt | Kapsamlı izleyici (4) p50 | Dedektör config ucu p50 / boyut | İzleyici turu p50 (envanter katmanlı) |
|---|---|---|---|---|---|
| 4 | 7,4 / 11,4 ms | 2 KB | 6,9 ms | 6,4 ms / 0,7 KB | 0,05 ms |
| 64 | 9,2 / 11,1 ms | 31 KB | 7,2 ms | 8,7 ms / 10 KB | 0,62 ms |
| 255 | 15,5 / 19,3 ms | 122 KB | 9,2 ms | 13,7 ms / 41 KB | 2,9 ms |

- `camera_configs` 255 satır: 120 KB (indeks dahil). Arka plan izleyicisi envanteri 30 sn önbellekten okur (turda DB yok).
- Bağlantı testi: en çok 3 sn, aynı anda 2, kullanıcı başına 6/dk; DNS iş parçacığı havuzu 2 ile sınırlı → istek
  iş parçacıklarını süresiz bağlamaz. Test sonrası soket kapanır (sahte sunucu testleri: zaman aşımı < 1,5 sn).
- Supervisor'a etki: yok (supervisor kodu değişmedi). Dedektöre etki: açılışta bir dosya okuma; kare meta'sına bir
  tamsayı. Uygulama yeniden başlatma gerektirdiğinden çalışan dedektörün bellek/GPU kullanımı değişmez.

## 9. Test sonuçları (hepsi bu fazda, son kod üzerinde)

| Paket | Sonuç |
|---|---|
| Dedektör paketi (Windows, Python 3.12.6) | **621 PASS** (0 başarısız; 591 → 621; yeni `test_camconfig.py` 30) |
| Dashboard pytest (izole PostgreSQL 17.11, Linux) | **626 PASS** (556 → 626; yeni `test_camera_management.py` 70; 0008 için mevcut testlerde head/tablo/sayı güncellemeleri) |
| Edge E2E — kamera yönetimi (`ui_check_cams.mjs`, yeni) | **17/17 PASS** (son CSS düzeltmesinden sonra yeniden koşuldu) |
| Edge E2E — kamera sağlığı/uyarılar | **20/20 PASS** |
| Edge E2E — geçmiş/inceleme | **42/42 PASS** |
| Edge E2E — canlı izleme/rol | **153/153 PASS** |
| `scripts/tests` (yedek araçları; `ppe_ops` tablo listesi değişti) | **69 PASS** |
| Gizli bilgi denetimi | **PASS** (266 izlenen + 10 aday dosya, 9,27 MB Git geçmişi, 10 test container'ı: 0 eşleşme) |
| Container/test DB izolasyonu | **PASS** — yalnız `ppe-review-*` etiketli geçici container/ağ; `cluster_name` korumalı geçici küme |
| Gerçek RTSP kamera / gerçek CUDA | **BLOCKED** (gerçek kamera ve yeterli RAM yok; test sahte RTSP ile) |
| macOS / Linux dedektör | NOT_TESTED |

Bu fazda testlerin yakaladığı ve düzeltilen hatalar: 0008 CHECK düzenli ifadeleri (PostgreSQL'de `[=` eşdeğerlik
sınıfı başlatır; tekrar sayısı en çok 255) — veritabanı düzeyinde kısıt testi eklendi; Windows'ta büyük harfe çevrilen
ortam değişkeni adı; yol verilmeyince 422; kaydetme sonucu mesajının liste yenilemesiyle silinmesi; Chromium'da
kullanıcı etkileşimi olmadan iptal edilemeyen `cancel` olayı (Escape artık `keydown`'da yakalanıyor).

## 10. Eksik / BLOCKED

| Özellik | Durum | Neden |
|---|---|---|
| Arayüzden kullanıcı adı/parola girme, güncelleme, maskeli gösterim | **BLOCKED** | Güvenli saklama ve anahtar yönetimi yok; düz metin saklama kabul edilmedi |
| Dashboard'dan uygulamayı tetikleme (canlı yeniden yükleme / uzaktan yeniden başlatma) | **Bilinçli olarak yok** | Dedektörde güvenli canlı yeniden yükleme yok; otomatik süreç yeniden başlatma eklenmedi |
| Dedektör bilgisayarı ağından bağlantı testi | NOT_IMPLEMENTED | Test dashboard ağından; host tarafı akış testi (kimlik bilgisiyle) sonraki faz |
| YouTube/dosya kaynaklarının yönetimi | Kapsam dışı | Yalnız rtsp/rtsps yönetilir; diğerleri `.env`'de kalır ("Yönetilmiyor") |
| Gerçek kamera / CUDA | BLOCKED | |

## 11. Üretim dağıtım engelleri ve FAZ 06-D önerileri

**NO-GO (üretime alma):** (1) migration 0007 ve 0008 üretimde uygulanmadı (yedek + prova + bakım penceresi gerekir);
(2) dashboard imajı yeniden sürümlenmedi; (3) gerçek RTSP kamerayla duman yok (BLOCKED); (4) supervisor üretimde
etkin değil (06-A/05-B engelleri); (5) kimlik bilgisi yönetimi BLOCKED; (6) `CAMERA_ALLOWED_NETWORKS` saha ağına göre
belirlenmeli. Mevcut `.env` kurulumu bu faz uygulanmadan aynen çalışır (`CAMERA_CONFIG_FILE` tanımsız).

**FAZ 06-D önerileri:** (1) Kimlik bilgisi: dedektör bilgisayarında Windows DPAPI ile korunan yerel depo +
`camconfig.py set-credential <id>` (getpass; dashboard'a hiç gitmez) — ya da kurum anahtar yönetimiyle zarflı şifreleme;
(2) dedektör bilgisayarından kimlik bilgili akış testi (`camconfig.py test <id>`, sonuç rapora); (3) dedektörde
kamera bazlı güvenli canlı uygulama (yalnız değişen kameranın işçisini kontrollü yeniden başlatma; 05-B mekanizmasıyla)
— yine operatör onaylı; (4) yönetilen kamera için "arşivle" ve envanterden gizleme; (5) gerçek RTSP kamerayla duman.

## 12. Üretim ve Git

- Üretime dokunulmadı: ana PostgreSQL başlatılmadı/migrate edilmedi, `ppe-split` compose projesine komut verilmedi,
  üretim imajı/etiketleri değişmedi, `.env` dosyalarının üzerine yazılmadı (yalnız gizli bilgi denetimi karşılaştırma
  için okudu; analizde `detector/.env` yalnız anahtar ADLARI okundu), gerçek kamera ayarı değişmedi, `best.pt`
  değişmedi, Görev Zamanlayıcı yok, başka projelerin container'larına dokunulmadı.
- Branch `integration/faz-01`, taban `feb9917`; **tek commit**; push/PR/merge yok. Ekran görüntüleri Git dışında.
