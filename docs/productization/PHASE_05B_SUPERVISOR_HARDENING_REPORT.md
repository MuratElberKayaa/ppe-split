# FAZ 05-B — Supervisor Sertleştirme, Kamera İzolasyonu ve Kamera Bazlı Kurtarma Raporu

| | |
|---|---|
| **Sonuç** | **Teknik kısım TAMAM (sahte dedektörle, izole ortamda).** Aynı makinede farklı `OUTBOX_DIR` ile aynı kameranın çift işlenmesi OS kilidiyle engelleniyor; tek kamera işçisi çökünce yalnız o kamera yeniden başlıyor (diğer kameralar ölçümde **0 kesinti**); sağlık durumu normalize etiketlerle raporlanıyor. **Gerçek dedektör dumanı BLOCKED (RAM)**, macOS NOT_TESTED. **Üretimde hiçbir şey etkinleştirilmedi** |
| Taban | `integration/faz-01` @ `783f696` (FAZ 05) |
| Kapsam dışı | Üretimde etkinleştirme, Görev Zamanlayıcı/hizmet, dashboard UI/API, gerçek model yükü, 24 saat soak, push |
| Korunanlar | `best.pt`, YOLO eşikleri, ByteTrack, PPEMonitor / IncidentTracker, `run_once`/`_process` karar yolu, outbox teslim/idempotency sözleşmesi (`outbox.py`, `protocol.py` değişmedi), PostgreSQL şeması, migration 0007, snapshot imha politikası, dashboard kodu ve release imajı: **değişmedi** |

## 0. Kabul ölçütleri

| Ölçüt | Sonuç | Kanıt |
|---|---|---|
| Aynı makinede farklı `OUTBOX_DIR` ile çift kamera engelleniyor | **PASS** | `test_two_detectors_same_camera_different_outbox_no_loss_no_duplicates`, `test_other_process_holding_camera_with_different_outbox_blocks_until_it_dies`, Linux dumanı (§8) |
| Kilit sahipliği güvenilir (OS) | **PASS** | OS dosya kilidi; PID/dosya varlığı karar dışı (`test_stale_files_and_reused_pid_do_not_block`) |
| Yarış ve çökme senaryoları | **PASS** | 8 eşzamanlı süreç × 4 tur (Windows) + 5 tur (Linux): her turda tek kazanan; `kill`/`SIGKILL` sonrası OS bırakıyor |
| Mevcut restart / devre kesici davranışı korunuyor | **PASS** | FAZ 05'in 85 testi değişmeden geçiyor; `camera_restart=0` → FAZ 05 fail-fast (`test_camera_restart_disabled_keeps_failfast`) |
| Kamera bazlı kurtarma uygulandı, diğer kameralara etkisi ölçüldü | **PASS** | 30 çökmede camB: **0 kesinti, tek PID** (tüm-dedektör yolunda 30 kesinti) — §7 |
| Outbox olay kaybı / mükerrer kayıt yok | **PASS** | §6 (25/25, aynı kimlik + aynı gövde, snapshot dahil) |
| Supervisor ve kamera durumları doğru raporlanıyor | **PASS** | §5; 40 yeni sağlık testi |
| Kaynak tüketimi değerlendirildi | **PASS (sahte yük)** / **BLOCKED (gerçek model)** | §7 |
| Güvenlik ve platform regresyonları | **PASS** (Windows, Linux) / **NOT_TESTED** (macOS) | §8, §9 |
| Üretime müdahale yok | **PASS** | §11 |

## 1. İncelenen mevcut mimari (`783f696`)

```
supervisor.py run ─(Job Object)─► detector.py main ── OUTBOX_DIR/detector.lock (OS kilidi, OUTBOX_DIR'e bağlı)
                                     ├─ camA (mp spawn): model + outbox <OUTBOX_DIR>/camA.sqlite3 (SQLite EXCLUSIVE)
                                     └─ camB …
   _watch(): manifest ~1 sn, durdurma isteği, fail-fast (kamera çökerse tüm dedektör çıkış 7 → supervisor yeniden başlatır)
```

- Kamera işçileri zaten **ayrı süreçtir** ve her biri kendi modelini yükler (tek süreçte paylaşılan model yok).
- Sağlık: supervisor manifest'i (oturum + job üyeliği) ve `<cam>.health.json`'u (manifest'teki işçi PID'iyle
  eşleşirse) okur; teslim durumu `<cam>.status.json`.
- Job Object sahipliği: dedektörün açtığı her süreç otomatik olarak job'dadır → ana sürecin sonradan açacağı
  (yeniden başlatılan) işçiler de job'a girer; ek altyapı gerekmedi (§8'de doğrulandı).
- Mevcut yöntemlerin genişletilmesi kararı: yeni kilit altyapısı yazılmadı, FAZ 05'in `runstate.InstanceLock`'u
  (msvcrt/flock) yeniden kullanıldı; `RestartPolicy` kamera başına da kullanılmak üzere `runstate`'e taşındı
  (supervisor yeniden dışa aktarır).

## 2. Çift kamera probleminin kök nedeni

Tüm koruma **OUTBOX_DIR'e bağlıydı**: `detector.lock` OUTBOX_DIR içinde, kamera başına özel kilit ise
`<OUTBOX_DIR>/<camera_id>.sqlite3` dosyasının SQLite kilidi. İki dedektör farklı `OUTBOX_DIR` (veya
`OUTBOX_ENABLED=0`) ile çalışınca hiçbir kilit paylaşılmaz; üstelik "kamera kimliği" yalnız `camera_id` dizgesidir
— aynı fiziksel kamera farklı ad/parola ile ya da `CAMERA_ID_MODE=index`'te farklı sırayla verilirse farklı kimlik
alır. `event_id`/`run_id` her süreçte bağımsız `uuid4` olduğundan sunucu tekilleştiremez → **mükerrer incident**.

## 3. Seçilen kilit stratejisi (`detector/camlock.py`)

| Seçenek | Değerlendirme | Karar |
|---|---|---|
| PID dosyası | PID yeniden kullanımı, bayat dosya, silme yarışı | Reddedildi (görev gereği de yetersiz) |
| Windows adlandırılmış mutex | Oturum (Local\\) kapsamlı; Global\\ yönetici ayrıcalığı ister; iş parçacığına bağlı sahiplik; POSIX karşılığı yok | Reddedildi |
| **OS dosya kilidi (LockFile / flock)**, OUTBOX_DIR'den bağımsız klasörde | Çekirdek sahipliği; süreç nasıl biterse bitsin bırakılır; iki platformda aynı API (FAZ 05'te zaten kanıtlı) | **Seçildi** |

**Anahtarlar (hep ya da hiç, sabit sırayla):**
1. `source` — kaynağın kimlik bilgisi çıkarılmış normalize hâli: kullanıcı/parola ve hassas sorgu parametreleri
   (`token`, `key`, … — `protocol.SENSITIVE_KEYS`) atılır; şema/host küçük harf; varsayılan port açık yazılır;
   `localhost`/`127.0.0.1`/`::1` birleştirilir; YouTube video kimliğine indirgenir; webcam = indeks. Yerel dosya
   fiziksel kamera değildir → bu anahtarı almaz.
2. `camera_id` — (normalize dashboard adresi, `camera_id`): aynı dashboard'a aynı kimlikle iki dedektörün göndermesini
   engeller; farklı dashboard'lar (ör. test yığını) birbirini engellemez.

**Kilidin sahibi kamera İŞÇİ sürecidir** (ana süreç değil): ana süreç ölüp işçi yetim kalırsa (supervisor'sız
çalıştırma) işçi kamerayı işlemeye devam eder; kilit de onda kalmalıdır. İşçi kilidi outbox'ı, sağlık dosyasını ve
modeli **açmadan önce** alır → reddedilen süreç hiçbir dosyaya dokunmaz (testte `ob2/kapi1.sqlite3` ve
`health.json` oluşmadı). Çakışma = çıkış 5 (`instance_conflict`, fatal: supervisor yeniden başlatmaz, kamera
`failed`); kilit klasörü kullanılamazsa yeni kod 8 (`camera_lock_unavailable`, **fail-closed**).

**Güvenlik ve bayatlık:** dosya adları SHA-256 özeti (kaynak/IP/kimlik bilgisi dosya adında veya içeriğinde yok —
kanarya testleri). Kilit dosyaları **asla silinmez** (flock'ta silme, aynı ada iki düğüm üzerinden iki sahip
yaratabilir); başka sürecin kilidi kaldırılmaz. `<anahtar>.owner.json` (PID, kamera kimliği, zaman) yalnız operatör
mesajı içindir, hiçbir karar ona dayanmaz: yaşayan **başka** bir sürecin PID'ini gösteren bayat bilgi dosyası kilidi
engellemez ve o sürece dokunulmaz. Ölen sürecin kilidini OS'nin bırakması anlık olmayabilir (Windows belgesi):
işçi çakışmada `CAMERA_LOCK_WAIT_SEC` (10 sn) boyunca yeniden dener; ölçülen bırakma Linux'ta ~0 sn, Windows
testinde sınır < 10 sn.

**Ek yapılandırma denetimi:** aynı dedektör yapılandırmasında aynı fiziksel kaynak iki kimlikle verilirse dedektör
kamera açmadan çıkış 2 (`config_invalid`) verir (önceden kabul ediliyordu ve mükerrer üretirdi).

**Kapsam (açıkça):** varsayılan klasör `%LOCALAPPDATA%\PPE-Detector\camera-locks` (POSIX `$XDG_RUNTIME_DIR` veya
`~/.cache`) → **aynı makine + aynı OS kullanıcısı**. Farklı OS kullanıcıları için ortak `PPE_CAMERA_LOCK_DIR`
gerekir (NOT_TESTED). **Farklı host'lar arasında koruma YOKTUR**; ağ dosya sisteminde kilit güvenilir değildir.
Aynı kamera farklı adla (IP ↔ DNS) veya farklı akış yoluyla (ana/alt akış) verilirse farklı kaynak sayılır.
`DETECTOR_CAMERA_LOCK=0` kapatır (yalnız teşhis). Testler oturuma özel geçici klasör kullanır (conftest).

## 4. Kamera bazlı kurtarma kararı

| Ölçüt | A. Tüm dedektör (FAZ 05) | **B. Yalnız ilgili işçi (seçilen)** | C. Kamera başına bağımsız dedektör süreci |
|---|---|---|---|
| Veri bütünlüğü | Outbox korunur | Aynı (işçi outbox'ı kendisi açar; ölen işçinin kilitleri OS'ce bırakılır) | Aynı |
| Mevcut kodla uyum | Mevcut | `_watch` → `camwatch.watch`'a taşındı + kurtarma; işçi kodu ve karar yolu değişmedi | Supervisor çoklu çocuk, çoklu manifest, kaynak yapılandırması bölünmesi: büyük değişiklik |
| Outbox erişimi | Kamera başına tek yazar | Aynı | Aynı |
| Süreç sahipliği | Job | Job (yeni işçi otomatik job'da — doğrulandı) | Kamera başına job |
| GPU belleği | Tüm CUDA bağlamları sıfırlanır | Yalnız ölen işçinin bağlamı (süreç ölünce sürücü bırakır) | Kamera başına ek ana süreç + başlatıcı |
| Model yükleme | N kamera yeniden yüklenir | **Yalnız 1 kamera** | 1 kamera |
| Yeniden başlatma gecikmesi | Kontrollü kapanış ≤ 20 sn + N model yükü | Geri çekilme (10 sn → 2 dk) + 1 model yükü | Benzer B |
| Kimlik / incident | Yeni run; eski run'lar `abandoned` | Aynı (yalnız ilgili kamerada) | Aynı |
| Karmaşıklık | — | Orta-düşük (saf politika + döngü, sahte süreç ve gerçek süreçle test edilebilir) | Yüksek |

**Karar: B**, katmanlı:
- crash/resource sınıfı işçi çıkışı → yalnız o işçi `runstate.RestartPolicy` ile (kamera başına örnek) yeniden
  başlatılır: geri çekilme 10 sn → 2 dk (±%20), 10 dk'da 3 çökme → kamera devresi açılır (15 dk), yarı açık tek
  deneme, 2 açılmadan sonra kamera `failed` (**restart_storm**; kamera başına en çok 5 başlatma, sonsuz döngü yok),
  diğer kameralar sürer. 10 dk sağlıklı çalışma sayaçları sıfırlar.
- **Sistemik yükseltme:** 2 dk içinde ≥ 2 farklı kamera çökerse (sürücü/GPU/bellek gibi ortak neden olasılığı) FAZ 05
  fail-fast yoluna dönülür: tüm dedektör temiz yeniden başlatılır ve supervisor'ın devre kesicisi uygulanır.
- **Bellek kapısı (kaldırılmadı, eklendi):** kamera yeniden başlatmadan önce kullanılabilir RAM ≥ 1500 MB; değilse
  `waiting_memory` (görünür, tek uyarı), bellek sınıfı çıkışta en az 60 sn. Supervisor'ın 2048 MB kapısı aynen.
- Fatal kodlar (2/3/4/5/8) ve normal bitiş yeniden başlatılmaz.
- **Kamera bağlantı kesintisi** işçi içinde yönetilir (yeniden bağlanma döngüsü); süreç çıkmadığı için çökme
  sayılmaz (`disconnected` etiketi, yeniden başlatma yok — FAZ 05 testi değişmeden geçiyor).
- **Donma (hang)** tespiti supervisor'da kaldı ve **tüm dedektörü** yeniden başlatır (değişmedi): donmuş bir işçi
  GPU sürücüsünde takılı olabilir; kamera bazlı donma kurtarması sonraki faz önerisidir (§10).
- Yalnız supervisor altında ve `PPE_CAMERA_RESTART=1` iken (supervisor `--camera-restart`, varsayılan 1). Doğrudan
  `python detector.py` davranışı FAZ 05 ile aynı (biten kamera ölü kalır).
- Eşikler: `CAMERA_RECOVERY_<ALAN>` ortam değişkenleri (`camwatch.RecoveryConfig`).

## 5. Health ve durum modeli

**Yeni oturum/işçi eski verisini kullanmaz:** supervisor manifest'te kamera PID'i değişince o kameranın sağlık,
kalp atışı ve teslim gözlemlerini sıfırlar; eski işçinin taze görünen `health.json`'u (PID uyuşmaz) ve yeni işçi
başlamadan önce yazılmış `status.json` kabul edilmez; kamera başlangıç toleransı (180 sn) yeniden işler
(`test_respawned_worker_does_not_inherit_previous_worker_heartbeat`, `test_status_written_by_previous_worker_…`).
Ölü ama kurtarılacak işçi `restarting` görünür ve **tüm dedektör yeniden başlatma tetiklemez**.

**Etiketler** (`supervisor.camera_health`, `overall_health`; ayrıntılı `state`/`severity` korunur):

| Etiket | Kamera | Genel |
|---|---|---|
| `healthy` | bağlı, kare akıyor, bayrak/teslim sorunu yok | yalnız TÜM kameralar doğrulanmış sağlıklıysa |
| `degraded` | sinyal bayrakları, `stalled`, teslim sorunu; donma + `restart_on_hang=0` | bir kısım kamera sağlıklı değil (restarting/fatal/unknown dahil) |
| `disconnected` | kaynak `reconnecting`/`disconnected` (arıza değil) | tüm kameralar kopuk |
| `restarting` | geri çekilme / kamera devresi açık (kritik) / bellek bekleme / donma tespit edildi | supervisor `backoff`, `circuit_open`, `waiting_memory`, `restarting`; ana döngü donması |
| `fatal` | fatal kod veya `restart_storm` | supervisor `fatal`; tüm kameralar `failed` |
| `unknown` | sağlık verisi yok/okunamıyor (asla `healthy` sayılmaz) | manifest doğrulanamıyor |
| `starting`, `stopped` | (ek) başlangıç / normal bitiş | (ek) |

Geçişler test edildi (`test_overall_health_transitions_through_camera_restart`: healthy → degraded → healthy;
dedektör düzeyinde hiç `restarting` olmadan), 16 kamera + 18 genel etiket tablosu testi.

**Operatör bilgileri** (`supervisor.py status`, `--json` şema 2; yalnız sayılar, kimlikler, sabit sözlük):
supervisor durumu/nedeni, **devre kesici** (kapalı/açık/yarı açık, açılma sayısı, sonraki deneme), dedektör
durumu/PID/çalışma süresi/yeniden başlatma sayısı/son kapanış (kod, sınıf, neden, zorla mı), **bellek kapısı**
(`health.memory_gate`: engellendi mi, kullanılabilir/gerekli MB, ne zamandan beri), kamera başına: etiket, durum,
PID, **son kalp atışı** (zaman + yaş), **son işlenen kare** (`last_inference_at`, yaş), yeniden bağlanma, teslim
özeti, **kamera yeniden başlatma sayısı, son kapanış, kamera devresi, bellek bekleme**; son kritik hata.
Kaynak adresi, kimlik bilgisi, token veya görüntü yok (kanarya testleri: CLI, durum, olay dosyaları, kilit klasörü).

**Dashboard entegrasyonu (plan, uygulanmadı):** dashboard Docker'da; supervisor bilinçli olarak `.env`/token okumaz.
Öneri: (1) tek host için `detector/run/supervisor.status.json` dosyasının dashboard container'ına **salt okunur**
bağlanması; dashboard yalnız beyaz listedeki alanları (etiketler, sayaçlar, zamanlar) okur, `updated_at` > 30 sn ise
`unknown` gösterir, yalnız admin/operatör rolüne rozet olarak sunar (`/api/ops/metrics`); dosya yoksa özellik kapalı.
(2) Çok host için ingest token'ıyla imzalı `/ingest/ops/supervisor` uç noktası (dedektör ana süreci gönderir) —
yeni kimlik doğrulama yüzeyi olduğundan ayrı güvenlik incelemesi gerekir. Frontend geliştirmesi yapılmadı.

## 6. Outbox bütünlük testleri

`test_two_detectors_same_camera_different_outbox_no_loss_no_duplicates` (gerçek supervisor'lar, gerçek SQLite outbox
+ DurableSender, sahte dashboard; üretim kaydı yok):

| # | Senaryo | Sonuç |
|---|---|---|
| 1 | D1 (`ob1`, camA = `rtsp://admin:…@10.0.0.7/s1` + camB) çalışırken D2 (`ob2`, `kapi1` = `rtsp://viewer:…@10.0.0.7:554/s1/`, farklı ad, parola, açık port) başlar | PASS |
| 2 | D2 güvenle reddedilir: işçi çıkış 5 → supervisor `fatal instance_conflict`; `ob2`'de outbox/sağlık dosyası **oluşmadı**; D1'in PID'leri aynı | PASS |
| 3 | D1 beklenmedik biçimde çöker (ana süreç `os._exit`, işçiler yetim → job sonlandırır) | PASS |
| 4 | OS kilitleri bırakır: yeni camA işçisi kilidi alır (`lock_ok` işareti) | PASS |
| 5 | Kamera yeniden başlatılır (supervisor, 2. oturum) | PASS |
| 6 | Bekleyen 25 olay (dashboard 503 iken commit edilmiş) korunur ve teslim edilir; kuyruk 0 | PASS |
| 7 | Sunucuda 25 = üretilen; aynı kimlikte farklı gövde gelmedi; D2 hiçbir olay göndermedi | PASS |
| 8 | Snapshot referansları korunur: saklanan her olay (`snapshot_b64` dahil) üretilenle **birebir** | PASS |
| 9 | Çoklu kamerada bir kameranın çökmesi diğerinin durumunu bozmaz | PASS — `test_camera_crash_restarts_only_that_camera_others_uninterrupted`: camB her örnekte `healthy`, tek PID; dedektör PID'i aynı, `detector_exit` yok |
| + | D1 durunca D2 aynı kamerayı alabilir (meşru devir), `healthy`; sunucu hâlâ 25 | PASS |

FAZ 05'in `test_events_survive_crash_restart_and_lost_ack_…` (fail-fast yolunda ACK kaybı) değişmeden geçiyor.
Kamera bazlı kurtarma yolunda outbox açılışı aynı koddur (işçi outbox'ı kendisi açar); idempotency sözleşmesi
değiştirilmedi. PostgreSQL tarafı tekilleştirme kanıtı FAZ 05 ile aynı (dashboard kodu değişmedi; yeniden koşulmadı).

## 7. Performans ve bellek ölçümleri

Ölçüm: `tools/reliability/supervisor_probe.py` (CLI ayrı süreçte, sahte dedektör **gerçek** `camwatch` ile, psutil
dışarıdan). Oturum boyunca kullanılabilir RAM **0,9–1,9 GB** (Docker WSL VM ~3,2 GB).

**Kamera bazlı vs tüm-dedektör** (2 kamera, işçi başına 100 MB sahte "model" belleği, camA her başlatmada 2 sn sonra
çöker, 30 yeniden başlatma, 0,1 sn örnekleme):

| | Kamera bazlı (B) | Tüm dedektör (A, FAZ 05) |
|---|---|---|
| camB sağlıksız örnek oranı | **0,0 %** | 29,3 % |
| camB farklı PID sayısı | **1** | 30 |
| camB kesintileri | **yok** | her çökmede 0,6–0,8 sn (sahte yük; gerçek modelde + kontrollü kapanış + model yükü) |
| camA kesinti medyanı | 0,5 sn (geri çekilme 0,3 sn dahil) | 0,8 sn |
| Dedektör ağacı RSS medyan / tepe | 270,5 / 270,8 MB | 270,1 / 270,8 MB |
| En düşük kullanılabilir RAM | 1 543 MB | 1 369 MB |
| Supervisor RSS (30 yeniden başlatma) | 26,36 → 26,79 MB | 26,20 → 26,95 MB |
| Supervisor tanıtıcı | 174 → 175 | 174 → 175 |

Tepe RSS = medyan: yeni işçi ancak eskisi öldükten **sonra** açılır → aynı kamera için iki model kopyası hiçbir an
yoktur. Gerçek yüke izdüşüm (FAZ 02-B ölçümleri, aynı makine): kamera süreci medyanı 741–957 MB, 4 kamera başlangıç
tepesi ~6,4 GB. Tek kamera çökmesinde B yalnız ~1 kameralık yükleme yapar (~0,75–1,6 GB geçici), A dört kamerayı
yeniden yükler (~6,4 GB tepe) — 16 GB makinede B belirgin biçimde daha güvenli. **Ölçülmedi:** gerçek CUDA bağlamının
işçi yeniden başlatmasında sürücüye geri dönüşü (NOT_TESTED).

**Supervisor (yeni kodla, FAZ 05 ile karşılaştırma):** kararlı RSS medyan **26,25 MB** (FAZ 05: 25,9; +0,35 MB yeni
sağlık modeli), thread ≤ 6, tanıtıcı ≤ 175. 100 ardışık tüm-dedektör yeniden başlatma (89 sn): RSS büyümesi 0,34 MB,
tanıtıcı −2, thread −1; 367 çocuk süreç görüldü, **0** kaldı; 100/100 çıkışta yetimler job ile temizlendi.
200 MB yüklü oturum sonrası ağaç 250,0 → 50,9 MB, kullanılabilir RAM 1 429 → 1 596 MB.
Dedektör ana sürecine ek maliyet: manifest'e kamera başına ~200 bayt; kilit: işçi başına 2 boş dosya + 1 tanıtıcı.

**Gerçek dedektör dumanı — BLOCKED:** kullanılabilir RAM 0,9–1,9 GB; 4 kamera ≥ 3,5 GB kararlı / ~6,4 GB başlangıç,
tek kamera ≥ ~1,2 GB. Kural gereği başlatılmadı; bellek korumaları kapatılmadı. Daha küçük yükle yapılan ölçümler
4 kameralı kabul testinin yerine sayılmadı.

## 8. Windows / Linux / macOS test kapsamı

| Platform | Ne | Sonuç |
|---|---|---|
| Windows 11 (bu makine) | Tüm dedektör paketi (gerçek süreçler, Job Object, msvcrt kilidi, sahte dedektör) | **572 PASS** |
| Windows | Job Object: kamera bazlı yeniden başlatılan işçi job üyesi (`new_a in child.members()`); durdurmada ağaç 0 | PASS |
| Linux (container, `ppe-dashboard-test:dev`, Python 3.11, psutil YOK, pytest YOK) | Git dışı duman betiği, `--rm --init --network none --memory 384m`, kod salt okunur; `requests` boş taslakla (HTTP kullanılmadı): flock çakışma + `SIGKILL` sonrası bırakma (0,00 sn), dosya adında gizli bilgi yok, 8 süreç × 5 tur tek kazanan, kamera bazlı yeniden başlatma (dedektör 1 kez, camB 1 PID), farklı OUTBOX_DIR'li ikinci dedektör reddi, durdurmada setsid grubu tamamen kapandı | **6/6 PASS** |
| Linux | pytest birim testleri | **NOT_TESTED** (imajda pytest yok; yeni bağımlılık kurulmadı) |
| macOS | — | **NOT_TESTED** (Mac yok; `mps`, launchd, macOS flock davranışı doğrulanmadı; üretim uyumluluğu iddia edilmez) |

## 9. PASS / FAIL / BLOCKED / NOT_TESTED matrisi

Tümü bu fazda, son kod üzerinde koşuldu. Yorumlayıcı `ppe-split-main\detector\.venv` (Python 3.12.6),
`DETECTOR_ENV_FILE=none`, `PYTHONUTF8=1`.

| Paket / senaryo | Sonuç | Not |
|---|---|---|
| Dedektör paketi | **572 PASS** (476 → 572, 96 yeni, 0 başarısız) | |
| — ortam notu | 1 ortam kaynaklı FAIL `PYTHONUTF8` olmadan | `test_outbox::test_cli_check_list_requeue_status`: bu PowerShell oturumu `PYTHONIOENCODING=utf-8` devralıyor, test çocuk çıktısını yerel kod sayfasıyla okuyor (mojibake). `outbox.py` ve test bu fazda **değişmedi**; `PYTHONUTF8=1` ile PASS |
| Yeni: `test_camlock.py` | 26 PASS | normalizasyon, gizli bilgi, hep-ya-da-hiç, bayat dosya/PID, fail-closed, süreçler arası, yarış (4 tur × 8 süreç) |
| Yeni: `test_camera_recovery.py` | 24 PASS | yalnız çöken kamera, devre kesici, restart_storm, fatal kodlar, kararlılık sıfırlaması, sistemik yükseltme, bellek kapısı, başlatılamama, durdurma, eski fail-fast, işçi kilit çakışmasında outbox/model açılmaması, yinelenen kaynak |
| Yeni: `test_camera_isolation.py` | 6 PASS | §6 senaryosu ve gerçek süreçli kurtarma |
| `test_supervisor_health.py` | 15 → 55 PASS | PID değişimi, etiket semantiği ve geçişleri |
| Kararlılık (33 yeni süreç düzeyi test × 5) | **165/165 PASS** | |
| Güvenilirlik araçları | 34 PASS, 1 atlanan | FAZ 05 ile aynı |
| `scripts/tests` | 69 PASS | |
| Gizli bilgi denetimi (`secret_audit.py --prod-root ppe-split-main`) | **PASS** | 242 izlenen + 5 izlenmeyen dosya, 8,8 MB Git geçmişi, kanıt klasörü: 0 eşleşme; yalnız `ppe-eval-*`/`ppe-rel-*` test container'ları incelendi |
| Linux POSIX dumanı | 6/6 PASS | §8 |
| Dashboard pytest | **NOT_TESTED** | Dashboard kodu değişmedi (`git diff --stat -- dashboard` boş); son PASS 443 @ `4d06dfc` |
| Gerçek dedektör dumanı (1–4 kamera, CUDA) | **BLOCKED** | RAM (§7) |
| 4 kameralı kabul testi | **BLOCKED** | Daha küçük yük eşdeğer sayılmadı |
| macOS | **NOT_TESTED** | |
| Farklı OS kullanıcıları arası kilit | **NOT_TESTED** | §3 |

## 10. Kalan P0 / P1 riskler

| ID | Öncelik | Risk | Öneri |
|---|---|---|---|
| B1 | **P0** | Gerçek dedektör (torch/CUDA) supervisor + kamera bazlı kurtarma altında hiç koşulmadı (BLOCKED): yeniden başlatılan işçinin CUDA bağlamı, sürücü belleğinin geri dönüşü, gerçek model yükleme süreleri | Üretim öncesi zorunlu duman (§11 m.2) |
| B2 | P1 | Kilit kapsamı aynı makine + aynı OS kullanıcısı; host'lar arası koruma yok; IP ↔ DNS adı, ana/alt akış, dashboard'un farklı adları (loopback dışı) birleştirilmez | Kurulum belgesi; çok host gerekirse sunucu tarafı (dashboard) kamera kiralama — ayrı faz |
| B3 | P1 | Donmuş (hang) işçi hâlâ tüm dedektörü yeniden başlatır | Kamera bazlı donma kurtarması: ana sürecin işçiyi kendi tanıtıcısıyla sonlandırması (sonraki faz) |
| B4 | P1 | Kamera bellek kapısı 1500 MB: bu makinedeki kullanılabilir RAM (0,4–1,9 GB) ile çöken kamera çoğu zaman `waiting_memory`'de bekler | Bilinçli (koruma kaldırılmadı); üretim makinesinde ölçülen tek kamera tepesine göre ayarlanmalı |
| B5 | P1 | macOS NOT_TESTED | Mac'te paket + duman |
| B6 | P2 | Davranış değişikliği: aynı fiziksel kaynak tek yapılandırmada iki kez → çıkış 2; farklı dedektörlerin aynı kamerayı (ör. test + üretim) eşzamanlı işlemesi artık reddedilir | Bilinçli; güvenilirlik araçları yetim işçi bırakırsa sonraki senaryo aynı kaynakta reddedilebilir → gerekirse senaryo başına `PPE_CAMERA_LOCK_DIR` |
| B7 | P2 | Supervisor durumu dashboard'da yok | §5 planı |
| — | — | FAZ 05 R4, R6, R10, R11, R12 açık | FAZ 05 raporu §9 |

## 11. Production etkinleştirme engelleri (hiçbiri bu fazda yapılmadı)

Bu fazda: supervisor üretimde **etkinleştirilmedi**, Görev Zamanlayıcı/hizmet kaydı **yok**, ana PostgreSQL
başlatılmadı/değiştirilmedi, dashboard release imajı değişmedi, `best.pt` değişmedi, gerçek `.env` değerleri test
süreçlerine aktarılmadı (conftest fail-closed + `DETECTOR_ENV_FILE=none`; supervisor `.env` okumaz). Docker'a yalnız
salt okunur sorgu (`docker image ls`, denetim aracının `docker ps`/test container `inspect`'i) ve projenin kendi test
imajından tek kullanımlık ağsız container verildi; başka projelerin süreç/container'larına komut gönderilmedi.
Kullanıcının gerçek `%LOCALAPPDATA%\PPE-Detector\camera-locks` klasörüne testler dokunmadı.

Engeller (FAZ 05 §10'a ek olarak):
1. Kullanıcı onayı.
2. **Gerçek dedektör dumanı** (RAM ≥ 6 GB kullanılabilirken, izole `ppe-rel` yığını, ≥ 15 dk, 4 kamera): Görev
   Yöneticisi'nden **bir kamera sürecini** öldür → yalnız o kamera yeniden başlar, diğer üçü kesintisiz, olay kaybı
   yok; aynı kamerayı farklı `OUTBOX_DIR` ile ikinci dedektörde başlatmayı dene → reddedilir; iki kamerayı 2 dk
   içinde öldür → tüm dedektör yeniden başlar; işçi başına GPU/RAM geri dönüşü kaydedilir.
3. `CAMERA_RECOVERY_MIN_AVAILABLE_MB` ve `--min-available-mb` üretim makinesinde ölçülen tepe değerlere göre ayarlanır.
4. Kilit klasörünün üretim kullanıcısında oluştuğu ve ACL'inin kısıtlı olduğu doğrulanır.
5. Supervisor'lı 24 saat soak (kamera işçisi öldürme + donma enjeksiyonu dahil).
6. Geri dönüş: `supervisor.py run --camera-restart 0` (FAZ 05 davranışı) veya `supervisor.py stop` → `python detector.py`.

## 12. Git durumu

- Çalışma alanı `C:\Users\PC\Desktop\ppe-split-integration`, branch `integration/faz-01`, taban `783f696`.
- Ayrı branch açılmadı: karar mantığı, şema, kimlik doğrulama ve dashboard'a dokunulmadı; `detector.py`'de yalnız
  yaşam döngüsü (işçi girişinde kilit, ana döngünün `camwatch`'a taşınması, kurtarmanın bağlanması) değişti;
  kurtarma yalnız supervisor altında açık ve tek bayrakla kapatılabilir.
- **Tek commit:** kod + testler + ölçüm aracı + `DEPLOYMENT.md` + bu rapor. Commit kendi SHA'sını içeremediği için SHA
  teslim mesajında ve `git log -1` ile verilir.
- Yeni: `detector/camlock.py`, `detector/camwatch.py`, `detector/tests/test_camlock.py`,
  `detector/tests/test_camera_recovery.py`, `detector/tests/test_camera_isolation.py`, bu rapor.
  Değişen: `detector/detector.py`, `detector/runstate.py` (politika taşındı, kod 8), `detector/supervisor.py`,
  `detector/tests/{conftest,fake_detector,test_supervisor_health}.py`, `tools/reliability/supervisor_probe.py`,
  `docs/DEPLOYMENT.md`.
- Push / PR / merge **yapılmadı**. `ppe-split-main` (`github-main`, kullanıcının WIP dosyaları) ve diğer branch'ler
  değiştirilmedi. Ham ölçüm çıktıları ve Linux duman betiği Git dışında (oturum geçici klasörü).
