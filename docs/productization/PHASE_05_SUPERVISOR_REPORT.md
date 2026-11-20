# FAZ 05 — Dedektör Süreç Gözetimi ve Otomatik Toparlanma Raporu

| | |
|---|---|
| **Sonuç** | **Teknik kısım TAMAM (sahte dedektörle, izole ortamda).** Proje içi supervisor (`detector/supervisor.py`) çökmeyi algılıyor, sınıflandırıyor, geri çekilmeli yeniden başlatıyor, yeniden başlatma fırtınasını devre kesiciyle durduruyor, donmuş ana döngüyü/kamera hattını kamera kopmasından ayırıyor ve ağacı Windows Job Object ile temizliyor. **Gerçek dedektörle duman testi BLOCKED (RAM)**, macOS NOT_TESTED. **Üretimde hiçbir şey etkinleştirilmedi** |
| Yol haritası | Production reliability: süreç gözetimi, çökme sonrası toparlanma, sağlık/kalp atışı |
| Kapsam dışı | Otomatik başlatma (Görev Zamanlayıcı / Windows hizmeti) kurulumu, üretimde etkinleştirme, dashboard UI/API genişletmesi, 24 saatlik soak, push |
| Taban | `integration/faz-01` @ `4d06dfc` |
| Korunanlar | `best.pt`, YOLO eşikleri, ByteTrack, PPEMonitor / IncidentTracker karar ve olay mantığı, outbox teslim/idempotency sözleşmesi, PostgreSQL şeması, migration 0007, snapshot imha politikası ve kayıtları: **değişmedi** |

## 0. Kabul ölçütleri

| Ölçüt | Sonuç | Kanıt |
|---|---|---|
| Beklenmedik dedektör çökmesi algılanıyor | **PASS** | `test_unexpected_exit_is_detected_and_restarted_and_orphans_cleaned`, `test_worker_crash_failfast_restarts_whole_detector` (§8) |
| Yapılandırılmış güvenli yeniden başlatma politikası | **PASS** | Üstel geri çekilme + jitter, kaynak sınıfı için alt sınır; tüm eşikler CLI/ortamdan ayarlanabilir; varsayılanlar dedektör sabitlerine bağlı test (`test_default_thresholds_are_consistent_with_detector_timings`) |
| Yeniden başlatma fırtınası önleniyor | **PASS** | Devre kesici + yarı açık deneme + `fatal` (`test_circuit_opens_…`, `test_rapid_crashes_open_circuit_then_half_open_then_fatal`) |
| Normal kapanış yeniden başlatma oluşturmuyor | **PASS** | `test_normal_start_healthy_then_user_stop_without_restart`, `test_stop_of_unresponsive_detector_kills_whole_tree`, CLI `stop` testi |
| Çift dedektör önleniyor | **PASS** | Supervisor kilidi (`test_second_supervisor_same_run_dir_is_refused`, CLI testi) + dedektör kilidi (`test_instance_lock_refuses_second_detector_on_same_outbox`) + mevcut kamera outbox kilidi |
| Sağlık bilgisi yanlış başarı üretmiyor | **PASS** | Doğrulanamayan durum asla `ok` değil; eski oturum dosyaları reddediliyor (§4, `test_supervisor_health.py` 15 test, `test_stale_state_from_previous_session_is_not_trusted`) |
| Outbox veri bütünlüğü korunuyor | **PASS** | `test_events_survive_crash_restart_and_lost_ack_without_loss_or_duplicates` (3/3 + 5 tekrar), outbox kodu değişmedi (§5) |
| Hassas bilgiler loglara sızmıyor | **PASS** | Kanarya testleri (token, kamera parolası, `.env` değeri) + `secret_audit` (§6) |
| Başka proje süreçleri etkilenmiyor | **PASS** | `test_foreign_processes_are_never_touched`, `test_supervisor_code_never_kills_by_pid`; sonlandırma yalnız Job Object ile |
| Kaynak tüketimi ölçülmüş | **PASS (supervisor)** / **BLOCKED (gerçek dedektör)** | §7 |
| Yeni ve mevcut testlerde regresyon yok | **PASS** | Dedektör 391 → **476** (85 yeni), araçlar 34+1 atlanan, scripts 69 (§8) |
| Üretime müdahale edilmedi | **PASS** | Üretim yığını kapalıydı ve kapalı kaldı; Görev Zamanlayıcı/hizmet kaydı yok; başka projelerin container'larına komut yok (§6) |
| Gerçek dedektörle kısa duman | **BLOCKED** | Kullanılabilir RAM 0,43–1,1 GB (gerekli ≥ 3,5 GB, 4 kamera) — §7.3 |
| macOS | **NOT_TESTED** | POSIX yolu yalnız Linux container'da (psutil'siz) duman (§8.3) |

## 1. Mevcut süreç mimarisi (FAZ 05 öncesi, `4d06dfc`)

```
terminal: python detector.py ──(Ctrl+C)──► ana süreç (main): kaynakları okur, kamera başına süreç açar, 1 sn'de bir izler
                                           ├─ kamera süreci camA (multiprocessing 'spawn'): YOLO + ByteTrack + PPEMonitor
                                           │    ├─ telemetry flusher thread → outbox/<cam>.health.json (5 sn, kare döngüsünden bağımsız)
                                           │    ├─ DurableSender thread → outbox/<cam>.sqlite3 (WAL) → POST /ingest/events|report|frame
                                           │    └─ run döngüsü + yeniden bağlanma (üstel 2→60 sn)
                                           └─ kamera süreci camB …
```

Windows'ta tek başlatma yolu terminalde `python detector.py` (README/DEPLOYMENT); otomatik başlatma, yeniden başlatma
veya hizmet kaydı yoktu. Güvenilirlik araçları dedektörü `tools/reliability/detector_launcher.py` ile ayrı süreç
grubunda başlatıp `CTRL_BREAK` ile durduruyordu (yalnız test). macOS'ta aynı kod yolu (`spawn`, `DEVICE=mps`).

| # | Soru | Bugünkü durum (kanıt) |
|---|---|---|
| 1 | Dedektör tamamen çökerse ne olur? | **Hiçbir şey yeniden başlatmaz.** Dashboard 5 sn sonra kamerayı `waiting_for_detector` gösterir (`STALE_AFTER`), run'lar `running` kalır ve ancak bakım aracıyla (`maintenance/runs.py`, ≥10 dk) `abandoned` olur. Outbox'a commit edilmiş olaylar bir sonraki **elle** başlatmada aynı kimliklerle gönderilir. Yalnız ana süreç öldürülürse kamera süreçleri **yetim** kalır, outbox kilitlerini tutar ve sonraki başlatmada o kameralar `OutboxLocked` ile açılmaz |
| 2 | Yalnız bir kamera süreci durursa? | Diğerleri çalışmaya devam eder; ana süreç yalnız "süreç sona erdi (çıkış kodu N)" yazar. **Ölen kamera, tüm dedektör yeniden başlatılana kadar ölü kalır.** Model yok / outbox açılamadı durumlarında çıkış kodu **0** idi (normal bitişten ayırt edilemiyordu) |
| 3 | Süreç yaşıyor ama inference durduysa? | `health.json` flusher thread'i kare döngüsünden bağımsız yazdığı için `last_frame_age_sec` büyür ve `stalled` bayrağı (≥5 sn) görünür; dashboard'a da gider. **Ancak hiçbir bileşen buna göre eylem almıyordu.** Tüm süreç donarsa (GIL tutan yerel çağrı) health dosyası güncellenmez; bunu izleyen yoktu |
| 4 | Kamera bağlantısı kesilince? | Süreç içinde yeterli: OpenCV `rw_timeout` 10 sn, üstel 2→60 sn (±%20), ≥30 sn sağlıklı run sonrası sıfırlama, 5 sn'de bir "bağlantı yok" karesi, run sonu sınıflandırması. FAZ 02-B: 52 arızanın tamamı ≤ 92 sn'de toparlandı. **Yeniden yazılmadı** |
| 5 | Teslim edilmemiş olaylar yeniden başlatmada korunuyor mu? | **Evet** (commit = kabul, `synchronous=FULL`, aynı kimlik + aynı gövde ile yeniden gönderim, sunucuda `event_id` tekilleştirmesi). FAZ 02-B: 20 697/20 697. **Değiştirilmedi** |
| 6 | İki dedektör aynı kamera/outbox üzerinde çalışabilir mi? | Aynı `OUTBOX_DIR` + aynı kamera kimliği: ikinci kamera süreci `OutboxLocked` alır ve açılmaz (çıkış kodu 0, sessiz). **Farklı `OUTBOX_DIR` veya `OUTBOX_ENABLED=0` ise ikisi de aynı kamerayı işler:** `event_id`/`run_id` her süreçte bağımsız `uuid4` olduğundan sunucu tekilleştiremez → **mükerrer incident**. Ayrıca ana süreç düzeyinde tek örnek kilidi yoktu |

Ek bulgu (bu fazda ölçüldü): **Windows'ta venv `python.exe` bir başlatıcıdır**; asıl yorumlayıcı onun alt sürecidir.
`subprocess.Popen(venv\python.exe).pid` dedektörün kendi `os.getpid()`'i DEĞİLDİR (ölçüm: Popen 7160 ≠ çocuk 38988).
`multiprocessing` spawn ise temel yorumlayıcıyı kullanır (Process.pid = çocuk PID'i). PID'e dayalı herhangi bir
eşleme/sonlandırma bu yüzden yanlış sürece gidebilirdi; tasarım buna göre yapıldı (§2.3).

## 2. Seçilen supervisor tasarımı

### 2.1 Seçeneklerin karşılaştırılması

| Seçenek | Yetki / kurulum | Ek bağımlılık | Yeniden başlatma politikası | Donma tespiti | Ağaç temizliği | Karar |
|---|---|---|---|---|---|---|
| Görev Zamanlayıcı (tek başına) | Kullanıcı görevi; yönetici gerekmez | yok | "Başarısız olursa yeniden başlat": sabit aralık (≥1 dk), sayı sınırlı; çıkış sınıfı, geri çekilme, devre kesici yok | yok | yok (yetim kamera süreçleri kalır) | Tek başına yetersiz. İleride yalnız supervisor'ı oturum açılışında başlatmak için (§10, onaylı) |
| Windows hizmeti (pywin32 / sc.exe) | **Yönetici** | pywin32 | SCM kurtarma: 3 deneme, sabit gecikme | yok | kısmi | Reddedildi: yönetici gerekir, Session 0 (konsol/masaüstü yok), LocalSystem gereğinden yetkili; outbox klasörü yalnız kullanıcı SID'ine açık |
| NSSM / WinSW | **Yönetici** + üçüncü taraf ikili | evet | throttle/gecikme | yok | NSSM: ağaç sonlandırma | Reddedildi: tedarik zinciri + yönetici, gerekçesiz karmaşıklık |
| **Proje içi supervisor (seçilen)** | Kullanıcı yetkisi, kurulum yok | **yok** (stdlib + ctypes; `psutil` yalnız ölçüm, venv'de ultralytics bağımlılığı olarak zaten var) | Çıkış sınıfları + üstel geri çekilme + devre kesici + `fatal` | Var (manifest + kamera sağlığı) | **Job Object** (KILL_ON_JOB_CLOSE) | **Seçildi** |

### 2.2 Bileşenler

| Dosya | Rol | Bağımlılık |
|---|---|---|
| `detector/supervisor.py` (yeni) | Politika (`RestartPolicy`), sağlık modeli (`HealthMonitor`), gözetim döngüsü (`Supervisor`), CLI `run / status / stop` | stdlib |
| `detector/procutil.py` (yeni) | Çocuk süreç: Windows Job Object (ctypes), POSIX setsid/killpg; bellek ölçümü | stdlib + ctypes, psutil isteğe bağlı |
| `detector/runstate.py` (yeni) | Dedektör↔supervisor sözleşmesi: çıkış kodları, manifest yazıcı, durdurma isteği, OS dosya kilidi | stdlib |
| `detector/detector.py` (değişti) | Yalnız yaşam döngüsü: kamera süreci çıkış kodları, ana süreç `_watch()` (manifest, durdurma isteği, fail-fast), dedektör tek örnek kilidi. `run_once` / `_process` / karar yolu **değişmedi** | — |
| `detector/telemetry.py` (değişti) | `health.json`'a `pid` alanı (yalnız dosya; dashboard'a giden `compact()` değişmedi) | — |

```
supervisor.py run ──(Job Object: KILL_ON_JOB_CLOSE)──────────────────────────────────────────────┐
   │  kilit: run/supervisor.lock (OS kilidi)                                                        │ job üyeleri
   │  env: PPE_SUPERVISOR_SESSION (rastgele), PPE_RUN_STATE_FILE, PPE_STOP_FILE, PPE_SUPERVISOR_JOB  │
   └─► venv\python.exe (başlatıcı) ─► detector.py main ── kilit: OUTBOX_DIR/detector.lock         │
                                         ├─ run/detector.state.json  (manifest, ~1 sn, seq++)        │
                                         ├─ camA (mp spawn) ─► outbox/camA.health.json (pid, 5 sn)  │
                                         └─ camB (mp spawn) ─► outbox/camB.status.json (teslim)     │
supervisor okur: manifest + health + status ──► run/supervisor.status.json, supervisor.events.jsonl ┘
```

### 2.3 Kimlik ve sahiplik (PID'e güvenilmez)

- **Windows:** Dedektör, Popen'in **kendi süreç tanıtıcısıyla** Job Object'e alınır; dedektörün açtığı her süreç
  (venv başlatıcısının çocuğu, kamera süreçleri) işletim sistemince otomatik olarak aynı job'a girer. Sonlandırma
  **yalnız `TerminateJobObject`** ile yapılır: hedef kümesi çekirdeğin tuttuğu üyelik listesidir; PID yeniden kullanımı,
  süreç adı veya başka projelerin python/docker/postgres süreçleri hedeflenemez. Supervisor ani ölürse job tanıtıcısı
  kapanır ve OS dedektör ağacını sonlandırır → denetimsiz yetim kalmaz (`test_supervisor_death_kills_detector_tree_no_orphans`).
  Atama başarısız olursa çocuk kendi tanıtıcısıyla sonlandırılır (fail-closed). Çocuk, atama tamamlanana kadar kamera
  süreci açmaz (`runstate.wait_for_job`, atama yarışı kapalı; testte `in_job=True` doğrulandı).
- **POSIX (macOS):** Dedektör `start_new_session` ile kendi grubunda başlar; `killpg` yalnız bu gruba gider. Grup,
  son üyesi ölene kadar lider PID'iyle yaşar ve bu kimlik o sürede yeniden kullanılamaz; grup varlığı `killpg(pgid, 0)`
  ile psutil'siz sınanır (yetim kamera süreçleri dahil). `EPERM` (başka kullanıcının grubu) = dokunulmaz.
- **Manifest bağlama:** manifest yalnız bu başlatmanın rastgele oturum kimliğini taşıyorsa VE yazan PID job/grup
  üyesiyse kabul edilir (venv başlatıcısı yüzünden Popen PID'iyle karşılaştırılmaz). Kamera `health.json` yalnız
  manifest'teki o kameranın PID'iyle eşleşirse kabul edilir.
- Kabuk yok: `shell=False`, argüman listesi; `taskkill`, `os.kill(pid)` kullanılmaz (kaynak taraması testi).

### 2.4 Mevcut çalıştırma yöntemiyle uyumluluk

| Durum | Davranış |
|---|---|
| `python detector.py` (supervisor yok) | Öncekiyle aynı: biten kamera loglanır, diğerleri sürer; Ctrl+C kontrollü kapanış. **Farklar:** (1) aynı `OUTBOX_DIR`'de ikinci ana süreç reddedilir (`DETECTOR_INSTANCE_LOCK=0` kapatır); (2) model yok / outbox açılamadı kamera süreçleri artık 3 / 4 / 5 koduyla çıkar (önceden 0); (3) ana süreç çıkış kodu nedeni taşır (kullanıcı durdurması yine 0) |
| Güvenilirlik araçları (`detector_launcher`, soak, failures, stress) | Etkilenmez: her senaryo kendi `OUTBOX_DIR`'ini kullanır; ortam değişkenleri verilmediği için manifest/durdurma dosyası/fail-fast devre dışı. Araç testleri 34 PASS + 1 atlanan (öncekiyle aynı) |
| Supervisor altında | Manifest (~1 sn), durdurma isteği dosyası (Ctrl+C ile aynı kapanış yolu: run `interrupted`, outbox boşaltma), fail-fast (§3.3) |
| Geri dönüş | `supervisor.py stop` → `python detector.py`. Veri biçimi, outbox, dashboard sözleşmesi aynı |

## 3. Çökme sonrası toparlanma

### 3.1 Çıkış sınıflandırması (`runstate.classify_exit`)

| Kod | Sınıf | Neden | Supervisor |
|---|---|---|---|
| 0 | ok | normal bitiş (ör. `LOOP=0` dosyalar bitti) | `completed`, yeniden başlatmaz |
| 2 | fatal | `config_invalid` (kaynak yapılandırması; mevcut kod) | **yeniden başlatmaz**, `fatal` |
| 3 | fatal | `model_unavailable` (model dosyası yok/bozuk) | **yeniden başlatmaz** |
| 4 | fatal | `outbox_unavailable` (bozuk/açılamıyor; OUTBOX.md kurtarma) | **yeniden başlatmaz** |
| 5 | fatal | `instance_conflict` (aynı outbox/kamera başka dedektörde) | **yeniden başlatmaz** |
| 6, 0xC0000017, 0xC000012D | resource | bellek yetersiz (model yüklemede `MemoryError`/CUDA OOM, NTSTATUS) | geri çekilme ≥ 60 sn + bellek kapısı |
| 7 | crash | `camera_worker_failed` (fail-fast) | geri çekilmeli yeniden başlatma |
| 1, 0xC0000005, sinyal, diğer | crash | yakalanmamış istisna, erişim ihlali vb. | geri çekilmeli yeniden başlatma |
| (supervisor isteği) | hang | ana döngü/kamera hattı dondu (§4) | kontrollü durdurma → yeniden başlatma |

Bilinmeyen kod güvenli tarafta `crash` sayılır: yeniden denenir, ama devre kesici sonsuz döngüyü yine durdurur.
Yanlış yapılandırma veya eksik model böylece **tek denemede** `fatal` olur; sınıflandırılamayan bir yapılandırma
hatası bile en fazla 8 başlatmadan sonra durur (§3.2).

### 3.2 Politika ve varsayılanlar (`supervisor.Config`; CLI `--ad-tireli` veya `SUPERVISOR_<AD>`)

| Ayar | Varsayılan | Gerekçe |
|---|---|---|
| `backoff_base_sec` / `factor` / `max` / `jitter` | 5 sn / ×2 / 300 sn / ±%20 | İlk deneme hızlı ama sıcak döngü değil (model yükleme kamera başına 10–60 sn); 5 dk tavan kurtarmayı sınırlı tutar; jitter eşzamanlı yükü dağıtır |
| `breaker_failures` / `breaker_window_sec` | 5 / 900 sn | Sağlıklı bir dedektör 15 dk'da 5 kez çökmez; her başlatma 4 kamerada ~6,4 GB'a kadar bellek yükü (FAZ 02-B) → tekrar tekrar yükleme 16 GB makinede swap fırtınası riski |
| `breaker_cooldown_sec` | 1800 sn | Geçici sorunların (sürücü, ağ, bellek baskısı) geçmesine zaman; operatöre görünür `circuit_open` |
| `breaker_max_trips` | 3 | Yarı açık deneme çökerse devre hemen yeniden açılır; 4. açılmada `fatal` (`restart_storm`). Toplam en fazla **8 başlatma / ~1,5 saat**, sonra operatör |
| `stable_sec` | 600 sn | FAZ 02-B'de kararlı duruma dakikalar içinde ulaşılıyor; 10 dk sağlıklı oturum sonrası sayaçlar ve devre sıfırlanır |
| `resource_backoff_min_sec` | 60 sn | Bellek yetersizliğinde hemen yeniden yükleme durumu kötüleştirir |
| `min_available_mb` / `memory_recheck_sec` | 2048 MB / 30 sn | Kesin OOM'a başlatmayı engelleyen **alt sınır** (garanti değil). 4 kamera için gerçek gereksinim daha yüksektir → §10'da kamera sayısına göre ayarlanmalı. Bekleme `waiting_memory` olarak görünür; bellek koruması devre dışı bırakılmaz |
| `graceful_timeout_sec` | 45 sn | Dedektörün kendi kapanışı DRAIN 10 + SEND 5 + 5 = 20 sn join + süreç çıkışı; aşılırsa job sonlandırılır |
| `restart_on_hang` | açık | Donmuş dedektörün "çalışıyor gibi görünmesi" en kötü durum; kapatılırsa yalnız `critical` raporlanır |

Durum makinesi: `starting → running → (çıkış) → backoff | circuit_open | fatal | completed`; `waiting_memory`
başlatmadan önce; `stopping → stopped` kullanıcı isteği. `fatal` durumda supervisor çalışmaya devam eder, durumu
`critical` yazar ve 10 dk'da bir KRİTİK satırı basar (sessiz değil); operatör sorunu giderip `stop` + `run` yapar.

### 3.3 Kamera süreci çökmesi: fail-fast

Supervisor altında bir kamera süreci `crash`/`resource` sınıfıyla ölürse ana süreç diğer kameraları **kontrollü**
durdurur (run `interrupted`, outbox boşaltılır) ve 7 (veya 6) ile çıkar; supervisor tüm dedektörü temiz başlatır.
Gerekçe: tek politika noktası, GPU/CUDA durumunun temiz sıfırlanması, `detector.py`'de en küçük değişiklik.
Bedeli: diğer kameralarda kısa kesinti (kontrollü kapanış ≤ 20 sn + model yükleme). `fatal` nedenli kamera çıkışında
(outbox bozuk vb.) diğer kameralar **sürer**; kamera durumda `failed` (critical) görünür. Kamera bazında yeniden
başlatma sonraki faz önerisidir (§11).

### 3.4 Kullanıcı durdurması

`supervisor.py stop` (veya supervisor penceresinde Ctrl+C / SIGTERM) → `run/detector.stop` dosyası → dedektör
Ctrl+C ile **aynı** kapanış yolunu izler → çıkış "stopped" sınıfıdır ve **asla** yeniden başlatma tetiklemez.
Supervisor penceresindeki Ctrl+C dedektöre ayrıca gitmez (dedektör yeni süreç grubunda; Ctrl+C orada kapalı), böylece
kapanış tek ve sıralı olur. Dedektör `graceful_timeout_sec` içinde kapanmazsa ağaç job ile sonlandırılır (`forced`).
Dedektörü Görev Yöneticisi'nden öldürmek bir **çökmedir** (yeniden başlatılır); durdurma yolu `stop` komutudur.

## 4. Sağlık / kalp atışı modeli

Süreç canlılığı ile uygulama sağlığı **ayrı** modellenir. Yeni maliyet: ana süreçte ~1 sn'de bir ~1 KB atomik JSON
yazımı; kamera tarafında yeni yazım yok (mevcut `health.json` / `status.json` okunur).

| Katman | Kaynak | Değerlendirme | Yeniden başlatma? |
|---|---|---|---|
| Süreç | Job / Popen | yaşıyor mu, çıkış kodu | çıkışta §3 |
| Ana döngü | `run/detector.state.json` `seq` | `seq` ≥ 60 sn değişmedi → `main_loop_unresponsive` (`stopping` fazında hariç) | **evet** (kritik) |
| Kamera hattı | `<cam>.health.json` (pid eşleşmeli) | dosya ≥ 90 sn değişmedi → `unresponsive`; bağlıyken ≥ 300 sn kare işlenmedi / ilk kare gelmedi / `starting`'de takıldı → `hung` | **evet** (kritik) |
| Kamera kaynağı | `state` = `reconnecting`/`disconnected` | `camera_unavailable` (degraded; ≥ 600 sn critical) | **hayır** — yeniden başlatma kamerayı onarmaz |
| Görüntü sinyali | bayraklar `no_signal`, `frozen`, `lagging`, `stalled` | degraded | hayır |
| Teslim | `<cam>.status.json` | `backoff` / `paused_auth` / `paused_incompatible` / uyarılar → degraded; son olay teslim zamanı sayaç değişiminden | **hayır** — dashboard/ağ sorunu |
| Olay/hareket | — | **kullanılmaz**: olay olmaması veya hareketsizlik arıza değildir | hayır |

Yanlış pozitif / yanlış başarıya karşı:
- **Doğrulanamayan durum asla `ok` değildir:** manifest yoksa `run_state_missing`, health yoksa `no_health` (degraded).
  Sağlık dosyası hiç yazılamıyorsa (ör. disk izni) bu **yeniden başlatma sebebi değildir** (dosya yazımı hatası donma
  sanılmaz); yalnız daha önce yazılıp sonra duran dosya `unresponsive` sayılır.
- **Eski oturum taşınmaz:** manifest oturum kimliği + job üyeliği; health PID eşleşmesi; status dosyası yalnız
  oturum başladıktan sonra değişmişse; önceki oturumdan kalan durdurma istekleri başlangıçta silinir (§5 m.8).
- **Tazelik = gözlenen değişim:** dosyalardaki zaman damgalarına değil, değişimin supervisor'ın monotonic saatiyle
  gözlenmesine bakılır; sistem saati ileri/geri alınması yanlış donma üretmez.
- **Uyku/askı:** supervisor döngüsünde ≥ 30 sn boşluk görülürse gözlem saatleri sıfırlanır (`clock_gap`); uykuda
  geçen süre donma sayılmaz.
- **Başlangıç toleransı:** ilk 180 sn sağlık eksikliği hata sayılmaz (model yükleme, kamera kademeli başlatma).
- Eşikler dedektörün kendi normal bekleme sürelerinin en az iki katıdır (test: `hang_sec` ≥ 2 × (10 + 60) sn,
  `health_stale_sec` ≥ 10 × `HEALTH_EVERY`).

Durum dosyası (`run/supervisor.status.json`, 2 sn) operatörün istediği her alanı taşır: supervisor durumu ve nedeni,
dedektör PID/çalışma süresi, son kalp atışı, son kapanış (kod, sınıf, neden, zaman, zorla mı, kaç artık süreç),
son yeniden başlatma zamanı, yeniden başlatma sayısı, kamera başına durum/şiddet/son kare yaşı/son inference
zamanı/yeniden bağlanma/teslim özeti/son olay teslim zamanı, son kritik hata, politika sayaçları, kaynaklar
(supervisor RSS, dedektör ağacı RSS ve süreç sayısı, kullanılabilir RAM) ve son 50 olay. `supervisor.py status`
bunu okunur biçimde basar (supervisor çalışmıyorsa "ÇALIŞMIYOR — son bilinen durum" uyarısıyla).
Mevcut gözlem sistemiyle aynı yaklaşım (`<cam>.health.json`, `<cam>.status.json`, `outbox.py status`); dashboard'a
yeni API/UI eklenmedi (§11).

## 5. Veri bütünlüğü ve idempotency

`outbox.py`, `protocol.py` ve dashboard **değişmedi**; teslim sözleşmesi (commit = kabul, aynı kimlik + aynı gövde,
sunucuda `event_id` tekilleştirmesi) aynen geçerli.

| # | Senaryo | Sonuç | Kanıt |
|---|---|---|---|
| 1 | Olay oluşturulduktan sonra dedektör çöker | PASS | `test_supervisor_outbox`: 25 olay outbox'a commit edildi, kamera süreci `os._exit(1)`; mevcut `test_outbox` (zorla öldürme) + FAZ 02-B senaryo M |
| 2 | Outbox'a yazıldı, teslim edilmedi | PASS | Sahte dashboard 503 → olaylar `pending` kaldı |
| 3 | Dedektör yeniden başlatılır | PASS | Fail-fast (kod 7) → supervisor yeniden başlattı (≥ 3 oturum) |
| 4 | Bekleyen olaylar tekrar işlenir | PASS | Yeni oturum aynı `event_id`'lerle gönderdi; sunucu aynı kimlikte **farklı gövde** gelmediğini doğruladı |
| 5 | Yinelenen teslimat mükerrer incident üretmez | PASS | ACK kaybı (sunucu kaydetti, yanıt istemci zaman aşımından sonra) → tekrar gönderim gözlendi, saklanan = 25 = üretilen. PostgreSQL karşılığı: `test_ingest_events::test_replay_after_lost_ack_is_idempotent`, `test_ingest::test_concurrent_duplicate_requests_single_row` (dashboard kodu değişmediği için yeniden koşulmadı, son PASS 443 @ `4d06dfc`) |
| 6 | SQLite WAL ve transaction bütünlüğü | PASS | Ardışık çökmelerden sonra `PRAGMA integrity_check = ok`, `journal_mode = wal`, `pending/dead/quarantined = 0`, tekil `msg_id` |
| 7 | Snapshot dosyaları silinmez | PASS | Snapshot benzeri dosya ve outbox klasöründeki alakasız dosya SHA-256'ları değişmedi; teslim edilen satırların gövdesi boşaltıldı (mevcut davranış). Supervisor yalnız kendi `run/` dosyalarını siler/döndürür (durdurma isteği, kendi logları) |
| 8 | Eski oturum durumu yeni oturuma taşınmaz | PASS | `test_stale_state_from_previous_session_is_not_trusted` (eski manifest + taze görünen health + eski durdurma istekleri → yeni oturum durdurulmadı, durum `ok` sayılmadı), `test_previous_session_manifest_and_foreign_health_are_ignored`, `test_status_file_from_before_session_is_ignored` |

Bulunan ve kapatılan risk: farklı `OUTBOX_DIR` veya `OUTBOX_ENABLED=0` ile iki dedektör aynı kamerayı işlerse olay
kimlikleri bağımsız üretildiği için **mükerrer incident** oluşur (sunucu tekilleştiremez; §1 m.6). Aynı `OUTBOX_DIR`
için dedektör düzeyi kilit eklendi; farklı `OUTBOX_DIR` ile bilinçli çift çalıştırma kalan risktir (§9).

## 6. Güvenlik kontrolleri

| Kontrol | Uygulama | Doğrulama |
|---|---|---|
| Yalnız PPE dedektör süreçleri | Sonlandırma yalnız kendi Job Object'i (Windows) / kendi setsid grubu (POSIX); isim, PID listesi, `taskkill` yok | `test_foreign_processes_are_never_touched` (manifest'e başka bir python sürecinin PID'i yazıldı; çökme + zorla durdurmadan sonra o süreç canlı), `test_supervisor_code_never_kills_by_pid` |
| Başka projelere dokunmama | Supervisor Docker/PostgreSQL'e hiçbir komut göndermez. Bu fazda çalışan başka projelerin container'larına (career-agent, llminsight) komut verilmedi; PPE üretim yığını kapalıydı ve kapalı kaldı | `docker ps` (salt okunur) |
| PID yeniden kullanımı | Tanıtıcı/job tabanlı; venv başlatıcısı nedeniyle PID eşlemesi yerine job üyeliği | §2.3, `test_previous_session_manifest_and_foreign_health_are_ignored` |
| Komut enjeksiyonu | `shell=False`, argüman listesi; dedektör argümanları aynen geçer | kaynak taraması testi |
| Gizli bilgi | Supervisor `.env` okumaz; argüman/ortam değeri loglamaz (yalnız sayısı); durum dosyasında yalnız sabit sözlük ve sayılar; dedektör çıktısı (`detector.log`) dedektörün mevcut redaksiyonuyla yazılır | `test_no_secrets_reach_supervisor_outputs_and_env_file_not_loaded` (token, kamera parolası, `.env` kanaryası; `.env` değeri dedektör ortamına da enjekte edilmedi), CLI testi, `secret_audit` (§8) |
| Test ortamı | Testler `DETECTOR_ENV_FILE=none` + conftest fail-closed denetimi; ölçüm aracı `assert_env_isolated` | — |
| En az ayrıcalık | Yönetici gerekmez; Job Object kullanıcı yetkisiyle; yeni `run/` klasörü yalnız kullanıcı + SYSTEM + Administrators (outbox ile aynı `restrict_dir`) | — |
| Durdurma isteği | `run/supervisor.stop` ile durdurma = aynı kullanıcı güven sınırı (Ctrl+C / Görev Yöneticisi ile eşdeğer); klasör ACL'i kısıtlı | Bilinçli kabul |

## 7. Kaynak tüketimi

### 7.1 Supervisor (ölçüm: `tools/reliability/supervisor_probe.py`, CLI ayrı süreç, sahte dedektör)

Ölçüm tuzağı (düzeltildi): Windows venv `python.exe` başlatıcısı ~4,2 MB'tır; ilk ölçüm yanlışlıkla onu ölçtü. Araç
artık başlatıcının `supervisor.py` çalıştıran çocuğunu (asıl yorumlayıcıyı) ölçer.

| Ölçüm | Değer |
|---|---|
| Supervisor RSS, kararlı (30 sn, 2 kameralı sahte dedektör) | **25,9 MB** (medyan 25,88, maks 25,92); thread 3–6 (Windows iş parçacığı havuzu), tanıtıcı ≤ 175 |
| İyileştirme | İlk sürüm 35,5 MB idi: tek bir ACL yardımcısı için `outbox` → `requests`/ssl yükleniyordu (~10 MB). Kural `procutil.restrict_dir`'e kopyalandı (eşdeğerlik testi var) |
| Venv başlatıcısı | 4,2 MB (dedektör terminalden başlatıldığında da vardır) |
| 150 ardışık çökme + yeniden başlatma (129 sn) | RSS 26,02 → 26,30 MB (ısınma sonrası), tanıtıcı 174 → 175, thread büyümesi yok |
| Çocuk süreç kalıntısı | 558 çocuk süreç görüldü, durdurma sonrası **0** çalışıyor; her çıkışta yetim kalan 1–2 süreç (venv başlatıcı + kamera) job ile temizlendi (150/150) |
| Yeniden başlatma sonrası bellek boşalması (200 MB yük) | Dedektör ağacı 247,4 → 47,8 MB; sistem kullanılabilir belleği 636 → 930 MB (başlangıç 807) |
| Uzun koşu (602 başlatma, 523 sn) | RSS 26,09 → 26,34 MB ve **plato** (son ~180 başlatmada 26,33–26,37 MB; doğrusal büyüme yok), tanıtıcı 175 → 173, thread büyümesi yok; 1 595 çocuk süreç görüldü, **0** kaldı; 602/602 çıkışta yetimler temizlendi |

Dedektör ana sürecine eklenen maliyet: ~1 sn'de bir ~1 KB JSON (manifest). Supervisor döngüsü 1 sn'de bir birkaç
küçük dosyanın `stat`'ını alır, yalnız değiştiğinde okur; kaynak örneklemesi 10 sn'de bir.

### 7.2 Dedektör

Gerçek dedektör bu fazda ölçülemedi (§7.3). Önceki ölçümler (aynı makine, FAZ 02-B, 4 kamera): ilk saat toplam RSS
~6,4 GB, sonra 3,5–3,8 GB; kamera süreci medyanları 741–957 MB; büyüme yok. Supervisor'ın dedektöre eklediği:
ana süreçte ~1 sn'de bir küçük JSON yazımı ve Windows'ta venv başlatıcı süreci (önceden de vardı; terminalden
`python detector.py` da aynı başlatıcıyı kullanır). Yeniden başlatma sonrası belleğin geri dönmesi ve artık süreç
kalmaması §7.1'de sahte yükle ölçüldü; job sonlandırması tüm üyeleri kapsadığı için gerçek dedektörde de aynı
mekanizma geçerlidir, ancak CUDA sürücü belleğinin geri dönüşü **NOT_TESTED**.

### 7.3 Gerçek dedektör duman testi — BLOCKED

Oturum boyunca kullanılabilir RAM 434–1 112 MB ölçüldü (%97 kullanım; başka projelerin Docker WSL VM'i ~2,7 GB).
4 kameralı dedektör kararlı durumda 3,5–3,8 GB, başlangıçta ~6,4 GB kullanıyor; tek kamera bile ≥ ~1,2 GB. Kural
gereği gerçek yük testi başlatılmadı, bellek koruması kapatılmadı. Supervisor'ın kendi bellek kapısı da (2048 MB)
bu koşulda başlatmayı `waiting_memory` ile reddederdi.

## 8. Test sonuçları

### 8.1 Özet

Tümü bu fazda, son kod üzerinde koşuldu (eski sonuçlar yeni PASS sayılmadı). Yorumlayıcı:
`ppe-split-main\detector\.venv` (Python 3.12.6, pytest 9.2.0), `DETECTOR_ENV_FILE=none`.

| Paket | Taban (`4d06dfc`, bu fazda koşuldu) | Son | Not |
|---|---|---|---|
| Dedektör (`detector/tests`) | 391 PASS | **476 PASS** | 85 yeni; 0 başarısız |
| Güvenilirlik araçları (`test_soak_stop`, `test_rel_image`, `test_steelbench`) | — | 34 PASS, 1 atlanan | `detector_launcher` üzerinden `main()` kullanan araçlar etkilenmedi |
| `scripts/tests` | — | 69 PASS | |
| Süreç düzeyi testlerin kararlılığı (40 test × 5) | — | 200/200 PASS | |
| `test_supervisor_outbox` (uçtan uca) | — | 3/3 tek başına + 5 tekrar içinde PASS | |
| Linux POSIX dumanı (§8.3) | — | 5/5 PASS | |
| Gizli bilgi denetimi (`secret_audit.py --prod-root ppe-split-main`) | — | **PASS** | 5 üretim değeri; 237 dosya (11 yeni, izlenmeyen dahil), Git geçmişi, kanıt klasörü: 0 eşleşme |
| Dashboard pytest | 443 PASS (FAZ 03-A) | **koşulmadı** | Dashboard kodu bu fazda değişmedi (`git diff` boş); bellek kısıtı |
| Gerçek dedektör dumanı | — | **BLOCKED** | §7.3 |
| macOS | — | **NOT_TESTED** | |

### 8.2 Yeni testler (85)

| Dosya | Sayı | Kapsam |
|---|---|---|
| `test_supervisor_policy.py` | 29 | geri çekilme, kaynak alt sınırı, fatal sınıflar, devre kesici + yarı açık + `restart_storm`, pencere dışı çökmeler, kararlı çalışma sıfırlaması, çıkış kodu tablosu, toplama önceliği, model hata kodu, varsayılanların dedektör sabitleriyle tutarlılığı, ortam yapılandırması, `restrict_dir` eşdeğerliği |
| `test_supervisor_health.py` | 15 | sağlıklı kamera, doğrulanamayan durum, eski oturum/yabancı PID, eski status dosyası, olay yok = arıza değil, `stalled`→`hung`, `restart_on_hang=0`, kamera kopması, sinyal bayrakları, bayat health, bayat manifest / `stopping`, uyku sonrası yeniden kurma, kamera çıkış sınıfları, teslim sorunları, son olay teslim zamanı |
| `test_supervisor_process.py` | 24 | gerçek süreçlerle: normal başlat/durdur, beklenmedik çıkış + yetim temizliği, hızlı çökme → devre → fatal, 4 fatal kod (hatalı yapılandırma, eksik model, bozuk outbox, ikinci dedektör), eksik yorumlayıcı, bellek kapısı + kaynak sınıfı, ana döngü donması (zorla), kamera hattı `hung` / `unresponsive`, kamera kopması yeniden başlatmaz, `restart_on_hang=0`, kamera süreci fail-fast, yanıtsız dedektörün durdurulması, supervisor ölümü → ağaç kapanır, CLI run/ikinci örnek/status/stop, ikinci supervisor, eski oturum durumu, gizli bilgi, başka süreçler, PID ile öldürme yok, 16 başlatmada sızıntı yok |
| `test_supervisor_outbox.py` | 1 | §5 uçtan uca (gerçek outbox + DurableSender, çökme, ACK kaybı) |
| `test_detector_supervised.py` | 16 | `_watch` eski davranış / Ctrl+C / fail-fast + manifest / bellek sınıfı / fatal kamera diğerlerini durdurmaz / tümü fatal / durdurma isteği + takılan kamera / ortam yokken pasif; `stream_worker` çıkış kodları; `_make_sender` çakışma/bozukluk (dosya silinmez); dedektör kilidi ve yeni klasör ACL'i; `main()` ikinci örnekte kamera açmaz; telemetry `pid` |

Kararlılık: süreç düzeyi testler (40) art arda 5 kez koşuldu, 200/200 PASS. Geliştirme sırasında bulunan iki yarış
(durum dosyası `os.replace` anında okuma — Windows paylaşım ihlali; olay/durum yazım sırası) giderildi; CLI `status`
okuması artık kısa yeniden denemeli.

### 8.3 Linux (POSIX yolu) duman denetimi

macOS bu makinede yok. POSIX kod yolu (setsid, `killpg`, `flock`, psutil'siz grup denetimi) mevcut proje test
imajında (`ppe-dashboard-test:dev`, Python 3.11, psutil YOK) tek kullanımlık container'da sınandı: `--rm --network none
--memory 256m`, dedektör kodu salt okunur bağlı, compose/volume yok. Betik Git dışı (yalnız bu ölçüm).

| Senaryo | Sonuç |
|---|---|
| Normal başlat/durdur (grup 4 süreç → 0) | PASS |
| Ana süreç çöküşü, yetim kamera süreci `killpg` ile temizlendi, yeniden başlatma | PASS |
| Ana döngü donması → zorla yeniden başlatma (`SIGKILL`, `forced`) | PASS |
| Eksik model (kod 3) → `fatal`, tek başlatma | PASS |
| `flock` ikinci örnek reddi ve bırakma | PASS |

Bulunan ve düzeltilen: psutil'siz POSIX'te (1) lider toplandıktan sonra yetim worker'lar görülemiyordu → grup
varlığı `killpg(pgid, 0)` ile sınanıyor; (2) toplanmamış zombi lider grubu "canlı" gösterip 10 sn bekletiyordu →
bekleme döngüsünde lider toplanıyor. `--init`'siz container'da PID 1 yetimleri toplamadığı için ek gecikme görüldü
(ortam yapıntısı; `--init` ile senaryo 3,1 sn). **macOS (launchd, `mps`) NOT_TESTED.**

## 9. Eksikler ve riskler

| ID | Risk / eksik | Etki | Öneri |
|---|---|---|---|
| R1 | Gerçek dedektör (torch/CUDA, 1–4 kamera) supervisor altında koşulmadı — **BLOCKED (RAM)** | Job Object + venv başlatıcı + CUDA birleşimi, gerçek kapanış süreleri ve bellek geri dönüşü gerçek yükte doğrulanmadı | Üretim öncesi zorunlu duman (§10 m.2) |
| R2 | macOS **NOT_TESTED** | POSIX yolu yalnız Linux container'da, psutil'siz doğrulandı; `mps` ve launchd yok | Mac'te `test_supervisor_*` + kısa duman |
| R3 | Kamera süreci çökünce tüm dedektör yeniden başlar | Diğer kameralarda kısa kesinti (≤ 20 sn kapanış + model yükleme) | Kamera bazında yeniden başlatma (§11) |
| R4 | Donma tespiti `health.json` flusher'ına dayanır | Kamera süreci `reconnecting` durumunda takılı kalırsa (ör. uzun süren kaynak çözümleme) yalnız 600 sn sonra `critical` görünür, yeniden başlatılmaz | Gözlenirse `reconnecting` için ayrı üst sınır |
| R5 | Supervisor ani ölürse dedektör de ani sonlanır (job) | Kontrollü boşaltma yapılmaz; commit edilmiş outbox korunur, yalnız diske yazılamamış bellek yedeği (disk hatası durumu) kaybolur; run'lar bakım aracıyla `abandoned` olur | Bilinçli tasarım: denetimsiz yetim süreç yerine öngörülebilir durum |
| R6 | `detector.log` yalnız her başlatmada döndürülür | Çok uzun oturumda büyür (dedektör `[dbg]` satırları: 4 kamerada ~7 MB/gün tahmini) | Dedektör tarafında boyut tabanlı döndürme (sonraki faz) |
| R7 | Supervisor durumu dashboard'da görünmüyor | Operatör `supervisor.py status` / dosya kullanmalı; dashboard yalnız `waiting_for_detector` gösterir | `/api/ops/metrics` + rozet (§11) |
| R8 | Farklı `OUTBOX_DIR` ile bilinçli iki dedektör aynı kamerayı işleyebilir | Mükerrer incident | Kurulum belgesi; gerekirse makine düzeyi kamera kilidi |
| R9 | Eski çalıştırma yolunda davranış farkları | İkinci dedektör reddi; kamera/ana süreç çıkış kodları artık sıfır değil | `DETECTOR_INSTANCE_LOCK=0` ile kilit kapatılabilir; araçlar etkilenmiyor |
| R10 | Konsolsuz (pythonw / Görev Zamanlayıcı) mod **NOT_TESTED** | `CREATE_NO_WINDOW` yolu ve ultralytics'in açabileceği alt süreçlerde pencere davranışı doğrulanmadı | §10 m.4 ile birlikte |
| R11 | Varsayılan bellek kapısı (2048 MB) 4 kamera için düşük | Kapı geçilse de yükleme sırasında bellek baskısı | Kamera sayısına göre ayarla (§10 m.3) |
| R12 | Gerçek uyku/hazırda bekletme denenmedi | `clock_gap` yalnız birim testte | Soak sırasında gözle |

## 10. Üretimde etkinleştirme koşulları (hiçbiri bu fazda yapılmadı)

1. **Kullanıcı onayı** (etkinleştirme ayrı karar).
2. **Gerçek dedektör duman testi** (RAM ≥ 6 GB kullanılabilirken, izole `ppe-rel` yığınıyla, en az 15 dk, 4 kamera):
   başlat → sağlık `ok`; Görev Yöneticisi'nden bir kamera sürecini öldür → tüm dedektör yeniden başlar, olay kaybı
   yok; ana süreci öldür → yetim kalmaz; `stop` → run'lar `interrupted`, yeniden başlatma yok; ağaç RSS ve
   kullanılabilir RAM kaydedilir.
3. `--min-available-mb` kamera sayısına göre ayarlanır (öneri: ölçülen başlangıç tepe değeri; 4 kamera için ~4000).
4. Otomatik başlatma kararı. Öneri: **kullanıcı düzeyinde Görev Zamanlayıcı** görevi, yalnız supervisor'ı oturum
   açılışında başlatır (yeniden başlatma politikası supervisor'da; görev ayarlarında "yeniden başlat" ve süre sınırı
   kapalı). Yönetici ve hizmet gerektirmez; GPU ve kullanıcı profili erişimi korunur. **Kurulmadı**; onaydan sonra
   kullanılacak taslak (doğrulanmadı):
   ```powershell
   $d = "C:\Users\PC\Desktop\ppe-split-main\detector"
   $a = New-ScheduledTaskAction -Execute "$d\.venv\Scripts\pythonw.exe" -Argument "supervisor.py run" -WorkingDirectory $d
   $t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
   $s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
   # Register-ScheduledTask -TaskName "PPE Detector Supervisor" -Action $a -Trigger $t -Settings $s   # ONAY GEREKİR
   ```
5. Supervisor ile **24 saatlik soak** (FAZ 02-B profili + kamera süreci öldürme ve donma enjeksiyonu); kabul:
   olay kaybı 0, yeniden başlatma sonrası ≤ 2 dk'da `ok`, devre kesici tetiklenmez, supervisor RSS büyümez.
6. Windows güç/güncelleme ön koşulları (FAZ 02-B plan §4) aynen geçerli.
7. Geri dönüş: `supervisor.py stop` (+ görevi devre dışı bırak) → `python detector.py`.

## 11. Sonraki faz önerisi

**FAZ 05-B (öneri, onay bekler):** RAM uygun olduğunda §10 m.2 duman testi ve supervisor'lı soak; ardından
(a) supervisor durumunun `/api/ops/metrics`'e ve canlı ekrana rozet olarak taşınması (yeniden başlatma sayısı, son
kapanış nedeni, `circuit_open`/`fatal` uyarısı), (b) kamera bazında yeniden başlatma, (c) `detector.log` boyut tabanlı
döndürme, (d) onaylanırsa Görev Zamanlayıcı ile otomatik başlatma. Kendiliğinden başlatılmayacak.

## 12. Git durumu

- Çalışma alanı: `C:\Users\PC\Desktop\ppe-split-integration`, branch `integration/faz-01`, taban `4d06dfc`.
- Ayrı branch açılmadı: değişiklik karar mantığına, şemaya veya kimlik doğrulamaya dokunmuyor; `detector.py`'de
  yalnız yaşam döngüsü yolları değişti ve eski çalıştırma yöntemi uyumlu kaldı (§2.4).
- **Tek commit:** kod + testler + ölçüm aracı + `DEPLOYMENT.md` bölümü + bu rapor. Commit kendi SHA'sını
  içeremediği için SHA teslim mesajında ve `git log -1` ile verilir.
- Değişen: `detector/detector.py`, `detector/telemetry.py`, `docs/DEPLOYMENT.md`, `.gitignore` (`detector/run/`).
  Yeni: `detector/supervisor.py`, `detector/procutil.py`, `detector/runstate.py`, `detector/tests/fake_detector.py`,
  `detector/tests/test_supervisor_{policy,health,process,outbox}.py`, `detector/tests/test_detector_supervised.py`,
  `tools/reliability/supervisor_probe.py`, bu rapor.
- Push / PR / merge **yapılmadı**. `ppe-split-main` (`github-main`, kullanıcının 8 WIP dosyası) ve diğer branch'ler
  değiştirilmedi. Ham ölçüm çıktıları ve POSIX duman betiği Git dışında (oturum geçici klasörü).
