# Kurulum ve çalıştırma (Windows, yerel)

## Gereksinimler

Docker Desktop, Python 3.12 (dedektör), NVIDIA sürücüsü + CUDA'lı torch (GPU için), `detector/models/best.pt`.

## İlk kurulum

```powershell
Copy-Item .env.example .env
# .env: POSTGRES_PASSWORD, PPE_APP_PASSWORD, PPE_MIGRATOR_PASSWORD, INGEST_TOKEN değerlerini üretin:
python -c "import secrets; print(secrets.token_urlsafe(32))"
# Değişken SIRASI önemlidir: PPE_*_PASSWORD satırları, onları kullanan DATABASE_URL satırlarından ÖNCE gelmeli.
docker compose up -d --build        # db → db-roles → migrate (0003) → dashboard
docker compose ps
curl http://127.0.0.1:8000/health/ready     # {"status":"ready",...,"revision":["0003"]}

# İlk yönetici (parola gizli sorulur; komut satırına yazılmaz). Web'den hesap oluşturulamaz.
docker compose exec dashboard python -m auth.cli create admin --role admin
# Diğer kullanıcılar (örnek): operasyonel kullanıcı (user = supervisor; model olasılıklarını görmez), yalnız iki kameraya
docker compose exec dashboard python -m auth.cli create isg_ali --role user --cameras giris,kule
docker compose exec dashboard python -m auth.cli list

cd detector
py -3.12 -m venv .venv; .venv\Scripts\activate; pip install -r requirements.txt
Copy-Item .env.example .env         # INGEST_TOKEN = kök .env'deki değerle AYNI; kaynaklara [kimlik] verin
python detector.py
```

## Ortam değişkenleri

Kök `.env` (compose):

| Değişken | Açıklama |
|---|---|
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | PostgreSQL ve yönetim (süper kullanıcı) hesabı |
| `PPE_APP_PASSWORD`, `PPE_MIGRATOR_PASSWORD` | rol ayrımı; boşsa `db-roles` atlanır (eski tek-rol kurulumu) |
| `DATABASE_URL` | dashboard bağlantısı (`ppe_app`) |
| `MIGRATE_DATABASE_URL` | migration bağlantısı (`ppe_migrator`); yoksa `DATABASE_URL` |
| `INGEST_TOKEN` | dedektör ile aynı |
| `DASHBOARD_BIND` | varsayılan `127.0.0.1` (değiştirmeden önce SECURITY.md) |
| `ACTIVE_WINDOW_SEC` | `active` durumu için canlılık penceresi (90) |
| `SECURITY_PROFILE` | `local` (varsayılan) veya `lan` (yalnız TLS vekil ile; LAN_DEPLOYMENT.md) |
| `SESSION_IDLE_MINUTES`, `SESSION_MAX_HOURS` | oturum boşta (30) / mutlak (12) süresi |
| `INGEST_TOKEN_NEXT` | yalnız token rotasyonu sırasında (SECURITY.md) |
| `PPE_SITE`, `LAN_BIND`, `PPE_TLS` | yalnız `docker-compose.lan.yml` ile |
| `HEARTBEAT_SEC`, `MAX_*` | dashboard sınırları (README) |

`detector/.env`: `INGEST_TOKEN`, `DASHBOARD_URL`, `DEVICE`, `IMGSZ`, `VID_STRIDE`, `LOOP`, `VIDEO_SOURCES` /
`YOUTUBE_n` / `SOURCE_n`, `CAMERA_ID_MODE` (`index` varsayılan | `source`), `SEND_TIMEOUT`, `DRAIN_TIMEOUT`,
FAZ 7 outbox: `OUTBOX_ENABLED`, `OUTBOX_DIR`, `OUTBOX_MAX_BYTES`, `OUTBOX_MAX_ITEMS`, `OUTBOX_HIGH_WATERMARK`,
`OUTBOX_RETRY_BACKOFF_MAX` ([OUTBOX.md](OUTBOX.md)). `EVENT_QUEUE_MAX` yalnız `OUTBOX_ENABLED=0` ile geçerlidir.

Dedektör ve dashboard birlikte güncellenmelidir: yeni dedektör olayları `POST /ingest/events` ile gönderir; eski
dashboard bu ucu tanımazsa olaylar düşürülmez, outbox'ta bekler (log: "/ingest/events ucunu tanımıyor").

## Gözetimli çalıştırma (FAZ 05, isteğe bağlı)

`python detector.py` ile doğrudan çalıştırma aynen geçerlidir. Çökme sonrası otomatik toparlanma isteniyorsa dedektör
supervisor altında çalıştırılır (ek paket/yönetici yetkisi gerekmez; otomatik başlatma bu sürümde KURULMAZ):

```powershell
cd detector
.venv\Scripts\python supervisor.py run              # dedektörü .venv yorumlayıcısıyla başlatır; Ctrl+C = kontrollü durdurma
.venv\Scripts\python supervisor.py status           # supervisor / dedektör / kamera / teslim durumu, son kapanış nedeni
.venv\Scripts\python supervisor.py stop             # başka pencereden kontrollü durdurma (yeniden başlatma tetiklemez)
```

- Çökme (crash, bellek) → üstel geri çekilmeyle (5 sn → 5 dk) yeniden başlatma; 15 dk'da 5 çökme → 30 dk bekleme,
  tek deneme, 3 açılmadan sonra `fatal`. Model yok, outbox bozuk/kilitli, yapılandırma hatası → yeniden başlatılmaz
  (`fatal`, operatör). Başlatmadan önce kullanılabilir RAM < 2048 MB ise bekler (`waiting_memory`).
- Ana döngü 60 sn ilerlemezse veya bir kamera bağlıyken 300 sn kare işlenmezse kontrollü yeniden başlatma.
  Kamera bağlantı kaybı, olay olmaması, hareketsizlik veya dashboard'a ulaşılamaması yeniden başlatma SEBEBİ DEĞİLDİR.
- Durum ve geçmiş: `detector/run/supervisor.status.json`, `supervisor.events.jsonl`; dedektör çıktısı
  `detector/run/detector.log`. Eşikler `supervisor.py run --help` (veya `SUPERVISOR_<AD>` ortam değişkeni).
- Supervisor kapanınca (Görev Yöneticisi dahil) Windows dedektör ağacını da kapatır; yetim süreç kalmaz. Aynı outbox
  klasörünü kullanan ikinci dedektör ve aynı `run` klasöründe ikinci supervisor reddedilir.
- **Kamera bazlı kurtarma (FAZ 05-B, supervisor altında varsayılan açık):** tek kamera süreci çökerse yalnız o kamera
  10 sn → 2 dk geri çekilmeyle yeniden başlatılır, diğer kameralar durmaz. Kamera başına devre kesici (10 dk'da 3 çökme
  → 15 dk bekleme, 2 açılmadan sonra kamera `failed`, diğerleri sürer). İki farklı kamera 2 dk içinde çökerse tüm
  dedektör yeniden başlatılır (eski yol). Kamera yeniden başlatmadan önce kullanılabilir RAM < 1500 MB ise bekler.
  Kapatmak: `supervisor.py run --camera-restart 0`; eşikler `CAMERA_RECOVERY_<AD>` ortam değişkenleri.
- **Makine düzeyi kamera kilidi (FAZ 05-B, her çalıştırma biçiminde):** aynı kamera (kimlik bilgisi farklı yazılmış
  olsa bile) veya aynı dashboard + kamera kimliği, aynı makinede aynı Windows kullanıcısının başka bir dedektöründe
  işleniyorsa — `OUTBOX_DIR` farklı olsa bile — ikinci süreç o kamerayı başlatmaz (çıkış kodu 5). Kilitler
  `%LOCALAPPDATA%\PPE-Detector\camera-locks` altındadır (işletim sistemi kilidi; çökmede kendiliğinden bırakılır, elle
  silmeyin). Farklı bilgisayarlar arasında koruma YOKTUR. `PPE_CAMERA_LOCK_DIR` klasörü değiştirir;
  `DETECTOR_CAMERA_LOCK=0` kapatır (yalnız teşhis).
- `supervisor.py status` ilk satırda tek kelimelik sağlık özeti verir: `HEALTHY`, `DEGRADED`, `DISCONNECTED`,
  `RESTARTING`, `FATAL`, `UNKNOWN` (+ `STARTING`, `STOPPED`); `--json` makine okunur çıktıdır (şema 2).
- Ayrıntı ve üretime alma koşulları: `docs/productization/PHASE_05_SUPERVISOR_REPORT.md`,
  `docs/productization/PHASE_05B_SUPERVISOR_HARDENING_REPORT.md`.

## Kamera sağlığı ekranı (FAZ 06-A)

Dashboard'daki **Kamera Sağlığı** sekmesi (tüm roller; yalnız yetkili kameralar) her kamerayı Sağlıklı / Analiz sorunlu /
Bağlantı yok / Yeniden başlatılıyor / Müdahale gerekli / Bilgi alınamıyor olarak gösterir. Ek kurulum olmadan dedektörün
mevcut kare verisiyle çalışır ("Süreç gözetimi bağlı değil"). Supervisor'ın yeniden başlatma, devre kesici ve
"denemeler tükendi" bilgisinin de görünmesi için (isteğe bağlı, varsayılan KAPALI):

```powershell
cd detector; .venv\Scripts\python supervisor.py run    # en az bir kez: detector\run\export klasörünü oluşturur
cd ..; docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
```

- Supervisor her durum yazımında `detector/run/export/supervisor.health.json` dosyasını yeniler (PID, dosya yolu, kamera
  adresi, token içermez). Dashboard yalnız bu klasörü **salt okunur** bağlar; supervisor ağ/token kullanmaz ve dashboard
  kapalıyken etkilenmez. Farklı klasör: `supervisor.py run --export-dir <klasör>` + `.env`'de
  `PPE_SUPERVISOR_EXPORT_DIR=<aynı klasör>`. Dışa aktarımı kapatmak: `supervisor.py run --export-health 0`.
- Supervisor 15 sn (`SUPERVISOR_HEALTH_STALE_SEC`) yazmazsa (durdu, çöktü, dondu) eski "sağlıklı" bilgisi KULLANILMAZ;
  ekran "Bilgi alınamıyor" gösterir. Bilgisayar ile Docker saati arasında 300 sn'den fazla fark varsa veri reddedilir
  (`SUPERVISOR_HEALTH_MAX_SKEW_SEC`). Yalnız aynı bilgisayardaki supervisor için geçerlidir (ağ üzerinden aktarım yok).
- Geri almak: `-f docker-compose.observability.yml` olmadan `up -d`. Ayrıntı:
  `docs/productization/PHASE_06A_CAMERA_OBSERVABILITY_REPORT.md`.
- **Panel içi uyarılar ve durum geçmişi (FAZ 06-B):** dashboard arka planda 2 sn'de bir tüm kameraları değerlendirir;
  "Müdahale gerekli" hemen, "Bağlantı yok" / "Bilgi alınamıyor" 60 sn, "Analiz sorunlu" / "Yeniden başlatılıyor" 300 sn
  sürerse uyarı açar (sekme rozeti + üst şerit; e-posta/dış kanal YOK). Süreler: `HEALTH_ALERT_<DURUM>_SEC`
  (ör. `HEALTH_ALERT_DISCONNECTED_SEC=120`); izleyiciyi kapatmak: `HEALTH_TRACK_SEC=0`. Geçmiş ve uyarılar yalnız
  bellektedir (dashboard yeniden başlayınca sıfırlanır, DB'ye yazılmaz). "Gördüm" uyarıyı yalnız o tarayıcıda susturur.
  Ayrıntı: `docs/productization/PHASE_06B_CAMERA_ALERTS_REPORT.md`.

## Kamera yönetimi (FAZ 06-C)

Dashboard'daki **Kameralar** sekmesinden yönetici kamera ekler, adını/sahasını/adresini düzenler, bağlantıyı test eder,
pasifleştirir veya `.env` ile tanımlı mevcut kamerayı aynı kimlikle **yönetime alır** (geçmiş ihlaller, görüntüler ve
kamera yetkileri korunur). Diğer roller yalnız yetkili oldukları kameraları okur. Kamera silinmez; pasifleştirme
geçmiş kayıtları, görüntüleri ve bekleyen outbox olaylarını silmez. Gerekli: migration **0008** (`camera_configs`).

**Kaydetmek uygulamak değildir.** Dedektör kaynak listesini yalnız açılışta okur; dashboard dedektörü uzaktan
yeniden başlatmaz. Değişiklik "Beklemede" görünür ve dedektör bilgisayarında şu adımlarla uygulanır:

```powershell
cd detector
# bir kez: detector\.env içine
#   CAMERA_CONFIG_FILE=cameras.json
#   CAMERA_CREDENTIAL_SOURCE=store                     (önerilen; FAZ 06-D güvenli depo)
.venv\Scripts\python camconfig.py set-credential <kamera_kimliği>   # parola görünmeden sorulur (her kamera için)
.venv\Scripts\python camconfig.py sync --dry-run       # kontrol (hiçbir şey yazmaz)
.venv\Scripts\python camconfig.py sync                 # cameras.json yazılır, önceki .bak olarak kalır
.venv\Scripts\python supervisor.py stop                # (supervisor yoksa dedektörü Ctrl+C ile durdurun)
.venv\Scripts\python supervisor.py run
.venv\Scripts\python camconfig.py status               # bu bilgisayar ile dashboard sürümleri
.venv\Scripts\python camconfig.py rollback             # sorun olursa: önceki yapılandırma + yeniden başlatma
```

- Kullanıcı adı/parola dashboard'a **girilemez ve gönderilmez**; `cameras.json` ve `.bak` kimlik bilgisi içermez.
- **Kimlik bilgisi deposu (FAZ 06-D):** `CAMERA_CREDENTIAL_SOURCE=store` iken parolalar YALNIZ Windows Credential
  Manager'dan (dedektörü çalıştıran Windows hesabının kasası) okunur; eksik/bozuk/erişilemez kayıtta o kamera
  başlamaz ve `.env`'e **düşülmez**. `env` (varsayılan, eski davranış) düz metin `CAMERA_CRED_<kimlik>` kullanır.
  Komutlar: `set-credential <kimlik>`, `credential-status`, `remove-credential <kimlik>`,
  `migrate-credentials [--apply]` (`.env` → depo; varsayılan kuru çalıştırma, `.env` değişmez),
  `clean-env-credentials [--apply]` (ayrı onaylı; düz metin satırları kaldırır, yedek oluşturmaz).
  **Hesap kuralı:** `set-credential`, `sync` ve dedektör AYNI Windows hesabıyla çalışmalı. Başka hesap/hizmet hesabı,
  Görev Zamanlayıcı'da "parolayı saklamadan çalıştır" (S4U) veya başka bilgisayar kayıtları göremez → parolalar o
  hesapta yeniden girilir. Depo yedeklenmez/taşınmaz; kurtarma = parolayı yeniden girmek (ayrıntı:
  `docs/productization/PHASE_06D_SECURE_CREDENTIALS_REPORT.md`). Parola değişince dedektör kendiliğinden yeniden
  başlamaz: kamerayı/dedektörü yeniden başlatın.
- **Adrese gömülü eski kimlik bilgisi (FAZ 06-D.1):** `VIDEO_SOURCES`/`SOURCE_n` içindeki
  `rtsp://kullanici:parola@host/...` kaynakları da depoya taşınabilir. Kaynaklar dedektörle aynı ayrıştırıcı ve kimlik
  kuralıyla çözümlenir; yalnız kimliği kesin olanlar (açık `[kimlik]` öneki veya operatörün dashboard'da doğrulayıp
  `--confirm-id <kimlik>` ile onayladığı sıra/adres kimliği) ve biçimi desteklenenler taşınır. Belirsiz eşleşme
  (aynı kamera iki kimlikle, aynı kimliğe farklı `CAMERA_CRED_`, yönetilen kamerayla çakışma) ve desteklenmeyen biçim
  (sorguda token/parola, birden fazla `@`, rtsp dışı şema, eksik kullanıcı/parola, geçersiz kodlama) raporlanır,
  **dönüştürülmez**. Prosedür (kamera kamera önerilir):

  ```powershell
  .venv\Scripts\python camconfig.py migrate-credentials                       # kuru çalıştırma: sayılar ve nedenler
  .venv\Scripts\python camconfig.py migrate-credentials --apply [--confirm-id cam3]   # depoya yaz (TAŞI); .env değişmez
  # detector\.env içine CAMERA_CREDENTIAL_SOURCE=store (gömülü adresler aynen çalışmaya devam eder)
  .venv\Scripts\python camconfig.py clean-env-credentials --camera giris        # kuru çalıştırma
  .venv\Scripts\python camconfig.py clean-env-credentials --camera giris --apply   # adres temizlenir (SİL)
  .venv\Scripts\python supervisor.py stop ; .venv\Scripts\python supervisor.py run  # kamerayı doğrula, sonra sıradaki
  ```

  Temizlik adresten yalnız kullanıcı bilgisini çıkarır (host, port, yol, sorgu bayt bayt korunur), kimliği
  `STORE_CREDENTIAL_CAMERAS`'a ekler, türetilmiş kimliği `[kimlik]Etiket=` önekiyle **aynı değerle** sabitler (geçmiş,
  outbox ve incident kayıtları aynı kimlikte kalır). Yeni içerik yazılmadan önce dedektör ayrıştırıcısıyla doğrulanır;
  yedek oluşturulmaz, dosya izinleri korunur. `STORE_CREDENTIAL_CAMERAS`'taki kamera için store modu şarttır; kayıt
  yoksa/bozuksa veya adreste hâlâ bilgi varsa dedektör kod 2 ile başlamaz (`.env`'e veya anonim bağlantıya düşülmez).
  **Geri dönüş:** depodaki kayıt gösterilmez; temizlenmiş kamera yalnız depodan çalışır. Sorun olursa kayıt
  `set-credential` ile düzeltilir; düz metne dönmek gerekirse operatör parolayı adrese elle yazar ve kimliği
  `STORE_CREDENTIAL_CAMERAS`'tan çıkarır. Eski düz metin kopyalar (yedekler) otomatik silinmez: rotasyon önerilir.
- `sync` hep-ya-da-hiç çalışır: bir etkin kamerada kimlik bilgisi eksik/geçersizse veya aynı fiziksel kaynak iki
  kimlikle tanımlıysa dosya **yazılmaz** ve dashboard'da "Uygulanamadı" + neden görünür. Dosya eksik/bozuksa dedektör
  kod 2 ile başlamaz (supervisor yeniden başlatma döngüsüne girmez; eski kaynaklara sessizce dönülmez).
- `CAMERA_CONFIG_FILE` tanımlıyken `.env`'deki `VIDEO_SOURCES`/`YOUTUBE_n` kameraları da çalışmaya devam eder
  ("Yönetilmiyor"); `videos/` klasörü yedeği kullanılmaz. Tanımlı değilse dedektör davranışı değişmez.
- Durumlar: **Beklemede** (sync veya yeniden başlatma bekliyor), **Uygulandı** (dedektör karede aynı sürümü
  bildiriyor; pasifte: kamera artık veri göndermiyor), **Uygulanamadı** (neden yazılı). "Gerçek sağlık" ayrı sütundur.
- Bağlantı testi dashboard container'ının ağından, kimlik bilgisi olmadan yapılır (RTSP OPTIONS) ve yalnız kök
  `.env`'deki `CAMERA_ALLOWED_NETWORKS` (ör. `10.0.5.0/24`) ve `CAMERA_ALLOWED_PORTS` hedeflerine izin verir; boşsa
  kapalıdır. Geri döngü, bulut metadata, Docker iç ağları ve tek etiketli adlar her zaman reddedilir. Başarılı test
  görüntü akışını ve parolayı doğrulamaz; dedektör bilgisayarının erişimi farklı olabilir.

## Kamera kimliği

```
VIDEO_SOURCES=[giris]Giriş kapısı=rtsp://kullanici:sifre@10.0.0.5/stream,[kule]Kule=videos/kule.mp4
python detector.py "[giris]Giriş kapısı=videos/a.mp4" "[kule]videos/b.mp4"     # komut satırı önceliklidir
```

Önek kullanılmazsa ve `CAMERA_ID_MODE=index` ise açılışta `UYARI: cam1: kimlik kaynak SIRASINDAN türetildi…`
yazılır. Var olan `cam1/cam2…` kayıtları korunur; yeni sabit kimlikler yeni kamera satırı olarak eklenir.

## Mevcut (FAZ 4) kurulumu FAZ 5'e yükseltme

Bu depoda uygulanan sıra (veri silinmez):

1. Dedektörü durdurun. `python scripts/backup.py --quiesce` ve `python scripts/restore_check.py <klasör>` → PASS.
2. Kök `.env`'ye `PPE_APP_PASSWORD`, `PPE_MIGRATOR_PASSWORD`, `MIGRATE_DATABASE_URL` ekleyin; `DATABASE_URL`'yi
   `ppe_app`'e çevirin; `INGEST_TOKEN`'ı üretip **aynı anda** `detector/.env`'ye de yazın. Eski `.env` kopyalarını
   `backups/` altında saklayın.
3. `docker compose up -d --build` → `db-roles` tablo sahipliğini `ppe_migrator`'a devreder, `migrate` 0003'ü
   uygular, dashboard `ppe_app` ile başlar. `/health/ready` ve `python -m db.roles check` ile doğrulayın.

Geri dönüş: `.env` yedeğini geri koyup `docker compose up -d` (süper kullanıcı bağlantısı sahiplikten bağımsız
çalışır). 0003 geri alınmak istenirse önce yedek, sonra `alembic -x allow_data_loss=1 downgrade 0002` (ana DB'de
FAZ 5'te çalıştırılmadı).

## FAZ 5 kurulumunu FAZ 6'ya yükseltme (oturum + rol + sertleştirme)

Bu depoda uygulanan sıra (veri silinmez):

1. `python scripts/backup.py --quiesce` ve `python scripts/restore_check.py <klasör>` → PASS.
2. `docker compose up -d --build` → `migrate` 0004'ü uygular (`app_users`, `user_sessions`, `audit_log`); dashboard
   root olmayan ve salt okunur container'la başlar.
3. `data/snapshots` önceki sürümde root tarafından oluşturulduysa bir kez (yalnız dizin sahipliği):
   `docker run --rm --user root -v C:/.../ppe-split-main/data:/data ppe-dashboard chown 10001:10001 /data/snapshots`
   Doğrulama: `/health/ready` → `{"status":"ready"}` (yazılamazsa 503).
4. İlk yöneticiyi oluşturun (yukarıdaki `auth.cli create`). **Bu adım yapılana kadar arayüze giriş yapılamaz.**

Geri dönüş: önceki commit'in imajıyla `docker compose up -d --build`; 0004 tabloları eski sürüm tarafından yok sayılır
(silmeye gerek yok).

## Sürüm izlenebilirliği (FAZ 01)

Dashboard imajı kaynak commit'e izlenebilir biçimde `scripts/build_image.py` ile oluşturulur. İmaj OCI etiketleri
(`org.opencontainers.image.revision/created/version/ref.name`, `com.ppe.build.kind`, `com.ppe.build.tree-state`) ve
`/app/build-info.json` taşır; admin `/api/ops/metrics` yanıtında `build` alanı olarak görür, uygulama açılışta
doğrulanmamış imaj için `DEVELOPMENT/UNVERIFIED` uyarısı yazar.

```powershell
python scripts/build_image.py                    # ppe-dashboard-dev:<sha12>[-dirty]  (kind=development)
python scripts/build_image.py --release 0.10.7   # ppe-dashboard:0.10.7 + ppe-dashboard:sha-<sha12>  (yalnız TEMİZ ağaç)
docker image inspect <etiket> --format "{{json .Config.Labels}}"
```

- RELEASE kirli ağaçta, izlenmeyen dosya varken veya etiket zaten varsa **reddedilir** (release etiketleri değişmez).
- Araç `ppe-dashboard:latest` etiketine **dokunmaz**. Çalışan yığını yeni sürüme geçirmek ayrı ve onaylı bir adımdır:
  önce yedek (`scripts/backup.py --quiesce`) ve izole doğrulama, sonra
  `docker tag ppe-dashboard:<sürüm> ppe-dashboard:latest; docker compose up -d migrate dashboard`.
  Geri dönüş: önceki sürüm etiketini `latest` olarak yeniden etiketleyip aynı komut (migration geri alınmaz; şema
  değişikliği varsa `docs/BACKUP_RESTORE.md`).
- `docker compose build` ile oluşturulan imajlar `kind=development, tree_state=unknown` etiketini taşır (UNVERIFIED).
- Not (2026-11-17): bugün çalışan `ppe-dashboard:latest` (6f4ac355, 2026-11-09) bu mekanizmadan önce, commit edilmemiş
  koddan oluşturulmuştur; provenance etiketi yoktur.

## Bakım komutları

```powershell
python scripts/backup.py --quiesce
python scripts/restore_check.py backups\ppe-<UTC>
docker compose exec dashboard python -m maintenance.storage snapshots      # dry run
docker compose exec dashboard python -m maintenance.storage retention      # yalnız rapor
docker compose exec dashboard python -m db.roles check
docker compose exec dashboard python -m maintenance.runs reconcile          # dry run (çökmüş run'lar)
cd detector; python outbox.py status                                        # dedektör outbox durumu
```

## Sorun giderme

| Belirti | Neden / çözüm |
|---|---|
| `/health/ready` 503, `db: unreachable` | `docker compose ps db`; `.env`'de parola satırlarının sırası (compose uyarısı: `variable is not set`) |
| `schema: outdated` | `docker compose up -d` (migrate servisi) veya `docker compose logs migrate` |
| Dedektör log'unda `HTTP 401 … INGEST_TOKEN` | iki `.env`'deki token farklı; ikisini eşitleyin, dashboard'u yeniden başlatın |
| Dedektör `HATA: kaynak yapılandırması geçersiz` | tekrarlanan/geçersiz `[kimlik]` |
| Geçmişte "Eski kayıt: kaynak doğrulanamadı" | 0003 öncesi run; beklenen davranış |
| İhlal `unknown / heartbeat_lost` | dedektör rapor göndermeden kapandı (çökme/zorla kapatma) |
| `db-roles` hata | `docker compose logs db-roles` (parola yazdırılmaz) |
| Giriş ekranı: "hatalı ya da kilitli" | 5 hatalı denemeden sonra hesap 15 dk kilitlenir; yönetici `auth.cli set-password` ile sıfırlayabilir |
| Giriş: "Çok fazla başarısız deneme" (429) | IP başına sınır; 15 dk bekleyin |
| Hiç yönetici yok / parola unutuldu | `docker compose exec dashboard python -m auth.cli create …` veya `set-password …` |
| `/health/ready` 503, `storage: snapshots_not_writable` (admin) | yükseltme adımı 3 (dizin sahipliği) |
| Tarayıcıdan `http://<LAN-IP>:8000` → "gecersiz Host" | beklenen: local profil LAN'dan kullanılamaz (LAN_DEPLOYMENT.md) |
