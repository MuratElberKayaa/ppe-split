# FAZ 06-D.1 — Eski VIDEO_SOURCES Kimlik Bilgisi Geçişi Raporu

| | |
|---|---|
| **Sonuç** | **Teknik kısım TAMAM (sahte verilerle).** `migrate-credentials` ve `clean-env-credentials` artık `VIDEO_SOURCES`/`SOURCE_n`/`YOUTUBE_n` içindeki adrese gömülü kimlik bilgisini de kapsıyor. Dedektör aynı ayrıştırıcıyı kullanıyor; yeni `STORE_CREDENTIAL_CAMERAS` listesiyle bu kameralar store modunda depodan okunuyor (fail-closed). Gerçek OpenCV/FFmpeg ile sahte RTSP sunucusuna giden kimlik bilgisinin eski adresle **aynı** olduğu ölçüldü. Yeni araç olmadı; 06-D altyapısı yeniden yazılmadı. |
| **Önemli bulgu** | Üretim `detector/.env` **hiç RTSP kaynağı ve adrese gömülü kimlik bilgisi içermiyor** (4 kaynak: 2 dosya + 2 YouTube; kimlikler sıradan türetilmiş). FAZ 06-D'de "geçiş engeli" olarak not edilen durum bugünkü üretimde boştur; mekanizma gerçek RTSP kameralar eklendiğinde ve belgelenmiş eski biçim için gereklidir. Kanıt: yeni dry-run üretim dosyasında salt okunur çalıştı (§5). |
| Taban | `integration/faz-01` @ `b64807e` (FAZ 06-D), çalışma ağacı temizdi |
| Değişmeyenler | `credstore.py`, `supervisor.py`, `camwatch.py`, `camlock.py`, `outbox.py`, `protocol.py`, karar mantığı, model, dashboard (kod/şema/arayüz), ana PostgreSQL, üretim `.env`'leri, gerçek Credential Manager kayıtları, yedekler |

## 0. Kabul ölçütleri

| Ölçüt | Sonuç | Kanıt |
|---|---|---|
| Eski VIDEO_SOURCES biçimi güvenle analiz ediliyor | **PASS** | Dedektörle tek ayrıştırıcı (`camconfig.env_source_items`) + `protocol.camera_entries`; §1–2 |
| Kimlik bilgisi yanlış kameraya taşınmıyor | **PASS** | Türetilmiş kimlik onaysız taşınmaz; belirsiz eşleşmeler engellenir; kayıt kimliğe bağlı, temizlikte eşitlik şartı; §4 |
| Dry-run gizli değer göstermiyor | **PASS** | Çıktı/rapor/denetim kaydı taraması (testler); üretimde dry-run |
| Sahte verilerle geçiş başarılı | **PASS** | MemStore + gerçek Windows deposu + gerçek CLI süreci |
| Kısmi hata ve geri alma güvenli | **PASS** | Önceden var olan kayıtlar korunur, yalnız bu işlemin yazdıkları geri alınır |
| Kaynak `.env` korunuyor | **PASS** | migrate dosyaya dokunmaz (bayt karşılaştırması); temizlikte her hata = dosya aynı |
| Sanitization doğru bileşenleri koruyor | **PASS** | Host/port/yol/sorgu/fragment bayt bayt; IPv6; tırnak; CRLF; kimlik + etiket + sıra aynı |
| Store modunda düz metne düşme yok | **PASS** | Açılış ve kamera süreci fail-closed; `CAMERA_CRED_` kullanılmaz |
| Supervisor ve outbox regresyonları | **PASS** | Dedektör 691/691 (supervisor 109, kilit 26, outbox 40 dahil) |
| Üretime müdahale yok | **PASS** | §11, §13 |
| Testler raporlandı | **PASS** | §10 |

## 1. Eski yapılandırma analizi

**Dedektörün gerçekten desteklediği biçim** (`detector.parse_sources` + `protocol.camera_entries`):

| Öğe | Kural |
|---|---|
| Kaynak listesi | `VIDEO_SOURCES` virgülle bölünür (boş öğeler atılır) + `YOUTUBE_n`/`SOURCE_n` numara sırasıyla (eşitlikte değer). Komut satırı, `sources.txt`, `videos/` klasörü bu fazın kapsamı dışında (`.env` değil) |
| Öğe | `[kimlik]Etiket=kaynak`, `[kimlik]kaynak`, `Etiket=kaynak` veya yalnız `kaynak` |
| Kimlik | Açık `[kimlik]` > `CAMERA_ID_MODE=source` (maskeli adres özeti `rtsp_<sha>`) > varsayılan `index` (`cam<sıra>`) |
| Ortam önceliği | Süreç ortamı `.env`'den önce gelir (`setdefault`); Windows'ta değişken adları büyük harf |
| Adres | Dedektör adresi olduğu gibi OpenCV/FFmpeg'e verir |

**Bulunan ve düzeltilen tutarsızlık:** 06-D'deki `credops.inline_sources` numaralı kaynakları **anahtar adına göre** sıralıyordu (`SOURCE_10` < `SOURCE_2`); dedektör numaraya göre sıralar. Bu fonksiyon kaldırıldı. Liste kuralı artık tek yerde (`camconfig.env_source_items`); `detector.parse_sources` ve araçlar aynı kodu kullanıyor. `detector_env` satır ayrıştırması da `parse_line`/`parse_env_text` olarak tek kurala bağlandı (davranış aynı).

**Üretim dosyası (yalnız yapı; değer okunmadı/yazdırılmadı):** anahtarlar `VIDEO_SOURCES`, `YOUTUBE_1`, `YOUTUBE_2`; `CAMERA_ID_MODE` yok (index); 4 kaynak (2 dosya, 2 YouTube), **0 RTSP**, **0 kullanıcı bilgisi**, hassas sorgu parametresi yok; `CAMERA_CRED_*`, `CAMERA_CONFIG_FILE`, `sources.txt`, `cameras.json` yok. Eski `ppe-split-main\backups\env-20261028T172010Z` kopyaları **açılmadı**.

## 2. Kimlik bilgisi biçimleri

Ayrıştırma `urllib.parse.urlsplit` + `unquote_to_bytes(...).decode("utf-8")` ile yapılır (`camconfig.split_embedded`). Kullanıcı bilgisi elle `split(":")`/`split("@")` ile ayıklanmaz. Adresin geri kalanı metin üzerinde netloc'un yerine host:port konularak **bayt bayt** korunur, ardından yeniden ayrıştırılıp scheme/host/port/path/query/fragment eşitliği doğrulanır.

| Biçim | Sonuç |
|---|---|
| `rtsp[s]://kullanici:parola@host[:port]/yol[?sorgu][#f]` | **Desteklenir** |
| Yüzde kodlu kullanıcı/parola (`%40`, `%3A`, UTF-8) | **Desteklenir**; değer çözülerek saklanır |
| Kodlanmamış alt ayraçlar (`!$&'()*+,;=`) | **Desteklenir** |
| IPv4, IPv6 (`[fd00::7]`), DNS adı, büyük/küçük harf, özel port, derin yol, gizli olmayan sorgu | **Desteklenir**, aynen korunur |
| Sorguda `token`/`password`/`user`/`key`… (`protocol.SENSITIVE_KEYS`) | **BLOCKED** `query_secret_unsupported` (depo yalnız kullanıcı:parola tutar) |
| Birden fazla `@` | **BLOCKED** `userinfo_ambiguous` (urllib son `@`'i, FFmpeg ilk `@`'i kullanır; tahmin edilmez) |
| Kullanıcı yok / parola yok / `kullanici@` | **BLOCKED** `username_missing` / `password_missing` |
| Geçersiz UTF-8 kaçışı / kontrol karakteri | **BLOCKED** `encoding_invalid` / `credential_invalid` |
| Geçersiz port / host / çözümlenemeyen adres | **BLOCKED** `port_invalid` / `host_invalid` / `url_invalid` |
| `http(s)://`, `rtmp://` vb. kullanıcı bilgili | **BLOCKED** `scheme_unsupported` |
| Parolada ham `,` | Dedektör zaten öğeyi böler (bugün de çalışmaz); parçalar ayrı/bozuk kaynak olarak görünür, dönüştürülmez |

**Ölçüm (OpenCV 4.10, sahte yerel RTSP sunucusu, Basic auth):** kodlu (`op%40kam:Sahte%3AP%40ss...`) ve kodsuz (`a!b:c$d&e`) adreslerde FFmpeg kameraya **çözülmüş** değeri gönderiyor. `worker_source`'un depodan kurduğu adres (`quote(safe='')`) ile özgün adres **aynı** `kullanıcı:parola` ile doğrulanıyor. Başarısız bağlantıda stdout/stderr'de parola, kodlu parola veya kullanıcı bilgisi **yok** (hem dedektör log ayarıyla hem OpenCV varsayılanıyla). Bu ölçüm kalıcı test olarak eklendi.

## 3. Seçilen geçiş stratejisi

1. **Mevcut araçlar genişletildi** (paralel araç yok): `migrate-credentials` (+`--confirm-id`), `clean-env-credentials` (+`--confirm-id`, `--camera`).
2. **Açık bildirim:** `.env` içinde `STORE_CREDENTIAL_CAMERAS=kimlik1,kimlik2`. "Depoda kaydı varsa kullan" gibi örtük bir kural **yok**: hangi kameranın kimlik bilgisi gerektirdiği açıkça yazılır; kayıt eksikse o kamera başlamaz.
3. **İki ayrı adım:** (a) taşıma: depoya yazar, `.env` değişmez, dedektör gömülü adresle çalışmaya devam eder; (b) temizlik: adresi temizler ve kamerayı bildirir. Böylece geçiş kamera kamera yapılabilir (`--camera`).
4. 06-D'nin depo, onay, denetim, geri okuma ve geri alma mekanizmaları aynen kullanıldı.

## 4. Kamera kimliği eşleştirmesi

| Durum | Davranış |
|---|---|
| Açık `[kimlik]` | Otomatik eşleşir (kimlik sıradan/adresten bağımsız) |
| Sıradan (`cam3`) veya adresten (`rtsp_<sha>`) türetilmiş | **Otomatik taşınmaz** → `id_unconfirmed`. Operatör dashboard'da o kameranın geçmişinin bu kimlikte olduğunu doğrular ve `--confirm-id cam3` verir. Eşleşmeyen onay (yazım hatası, gömülü bilgisi olmayan kaynak) → `unknown_confirm`, hiçbir şey yazılmaz |
| Aynı fiziksel kamera iki kimlikle (`camlock.duplicate_sources`) | İkisi de `duplicate_source`, taşınmaz |
| Aynı kimliğe `.env`'de farklı `CAMERA_CRED_` | `ambiguous_credential`; `CAMERA_CRED_` kaydı da `invalid` → `--apply` durur |
| Kimlik yönetilen kamerayla (`cameras.json`) çakışıyor | `id_conflicts_managed` |
| Yinelenen `[kimlik]` / yinelenen kaynak anahtarı | Liste geçersiz (`source_list_invalid` / `env_key_duplicate`); gömülü bilgilerin hiçbiri dönüştürülmez |
| Süreç ortamında kaynak değişkeni | Uyarı (dry-run); temizlikte engel (dosya dedektörün göreceği liste olmayabilir) |

**Kimlik sürekliliği:** `CAMERA_ID_MODE=source` kimliği maskeli adresten türetildiği için temizlik (kullanıcı bilgisinin kaldırılması) kimliği **değiştirirdi** (incident/outbox başka kimliğe kayardı). Önlem: temizlik, türetilmiş kimliği **aynı değer ve aynı etiketle** `[kimlik]Etiket=` önekiyle sabitler. Yazmadan önce yeni dosya dedektör ayrıştırıcısıyla çözülür; kimlik + etiket + sıra listesinin eskisiyle **birebir aynı** olması şarttır. Eski incident/outbox kayıtları etkilenmez. Kamera kilidi kimliği kullanıcı bilgisinden bağımsızdır (test edildi).

**Yanlış kameraya bağlama engeli:** kayıt kimliğe bağlıdır; blob içindeki `cid` alanı yanlış hedefe kopyalanmış kaydı yakalar (06-D). Temizlik yalnız depodaki kayıt o kaynağın **kendi** adresindeki bilgiyle aynıysa yapılır. Kamera süreci yalnız kendi kimliğinin kaydını okur.

## 5. Dry-run davranışı

Varsayılan kuru çalıştırmadır; hiçbir dosya, depo kaydı, rapor veya denetim kaydı yazılmaz. Çıktı:

```
VIDEO_SOURCES/SOURCE_n/YOUTUBE_n: toplam kamera N | adrese gömülü kimlik bilgisi | depoda karşılığı olan | depoda eksik |
  yinelenen kimlik | belirsiz eşleşme | desteklenmeyen biçim | taşınmaya hazır | elle müdahale
  #1 [giris] (açık kimlik)  rtsp://***@10.0.0.5:554/s?channel=1  ->  HAZIR: depoya yazılacak
  #3 [cam3] (SIRADAN türetilmiş kimlik)  rtsp://***@[fd00::7]:8554/live  ->  ELLE MÜDAHALE: ... --confirm-id <kimlik>
```

Adres yalnız `protocol.redact_source` ile maskelenmiş olarak, yalnız terminalde gösterilir. Rapor dosyasında adres yok; kimlik, sıra, durum ve neden kodu var. Dönüş kodu: elle müdahale/hata varsa 1.

**Üretimde (salt okunur, yalıtılmış depo ad alanı, geçici denetim klasörü):** `toplam kamera 4 | gömülü 0 | hazır 0 | elle müdahale 0`, `.env` erişimi `restricted`, dosya SHA-256 önce/sonra aynı, denetim/rapor dosyası oluşmadı, Credential Manager'da PPE kaydı 0.

## 6. Apply ve rollback

`migrate-credentials --apply [--confirm-id K] [--replace-existing]`:

1. Durdurucu koşullar: depo hatası, hatalı/belirsiz `CAMERA_CRED_`, geçersiz kaynak listesi, eşleşmeyen `--confirm-id`, `--replace-existing` olmadan çakışma. Elle müdahale gerektiren kaynaklar **taşınmaz** ama diğerlerini durdurmaz; ayrıca listelenir.
2. `TAŞI` onayı.
3. Yazım; `CAMERA_CRED_` + hazır kaynaklar tek işlemde; aynı kimliğe aynı değer tek kez yazılır.
4. Taşınabilir **tüm** kayıtlar depodan geri okunup karşılaştırılır.
5. Tek hata: yalnız **bu işlemin** yazdıkları geri alınır. Yeni kayıtlar silinir, değiştirilenler önceki değerine döner. Önceden var olan ilgisiz kayıtlara dokunulmaz (test: `baska` kaydı ve çakışan `giris`'in eski değeri korunur).
6. `.env` bayt bayt aynı kaldığı doğrulanır. Gizli değer içermeyen rapor (`credential-migration-*.json`) ve denetim kaydı yazılır.
7. **Üzerine yazma politikası:** farklı kayıt yalnız `--replace-existing` ile bilinçli değiştirilir. Önceki değer işlem boyunca yalnız bellekte tutulur (geri alma için); başarıdan sonra saklanmaz (düz metin kopya yok). Kurtarma `set-credential` iledir.
8. **Tekrar:** ikinci çalıştırma "Yapılacak işlem yok"; depoya yazım olmaz, mükerrer/bozuk kayıt üretilmez.

## 7. VIDEO_SOURCES sanitization

`clean-env-credentials [--camera K] [--confirm-id K] [--apply]` (06-D komutu genişletildi):

| Kural | Uygulama |
|---|---|
| Varsayılan dry-run | Evet; yeni içerik kurulur ve **tam doğrulanır**, yazılmaz |
| Açık onay | `SİL` yazılır |
| Ön koşul | Dosyada `CAMERA_CREDENTIAL_SOURCE=store`; depo erişilebilir; liste geçerli; ortam geçersiz kılması yok |
| Dönüştürülen kaynak | Yalnız kimliği kesin, biçimi desteklenen ve depoda **aynı** kaydı olan; diğerleri "DEĞİŞMEYECEK: neden" |
| Değişiklik | Adresten yalnız `kullanici:parola@` çıkar; türetilmiş kimlik `[kimlik]Etiket=` ile sabitlenir; kimlik `STORE_CREDENTIAL_CAMERAS`'a eklenir (varsa satır güncellenir, yoksa sona eklenir). `--camera` yokken `CAMERA_CRED_*` satırları da kaldırılır (06-D kuralı) |
| Korunanlar | Diğer tüm satırlar ve değişkenler bayt bayt; değer tırnakları, boşluklar, CRLF/LF, yorumlar |
| Yazmadan önce doğrulama | (1) kimlik + etiket + sıra aynı ve yalnız seçilen adresler değişti; (2) diğer tüm değişkenler aynı; (3) dedektör açılış doğrulaması (`legacy_store_cameras`) geçer; (4) depodaki kayıt hâlâ adresteki bilgiyle aynı. Biri tutmazsa dosya **değişmez** |
| Atomik yazım | Aynı klasörde geçici dosya → `ReplaceFileW` (hedefin ACL'i korunur). Yedek adı verilmez (**`.bak` yok**). Geçici kilit hatalarında (5/32/33/1175) en çok 6 deneme. `ERROR_UNABLE_TO_MOVE_REPLACEMENT` durumunda doğrulanmış yeni içerik yerine konur ve ACL uyarısı verilir; dosya kaybolmaz. Yazım sonrası geri okuma |
| Sızıntı | Diff, eski değer veya adres hiçbir çıktıya/rapora/denetim kaydına yazılmaz; denetim kaydında yalnız sayılar ve kimlikler |

**Bu fazda bulunan sağlamlık sorunu:** gerçek CLI uçtan uca testi önce 3 denemenin 2'sinde `ReplaceFileW` hatası verdi. Yeni yazılmış dosyayı kısa süre açık tutan bir süreç (büyük olasılıkla Defender taraması) bekleniyordu. Davranış güvenliydi (dosya aynı, hata bildirildi) ama bakım penceresinde yanıltıcı olurdu. Sınırlı yeniden deneme eklendi; düzeltme sonrası 4 tekrarda kararlı. Hata kodu artık mesajda görünüyor. Bu düzeltme 06-D'nin `CAMERA_CRED_` temizliğini de kapsıyor.

**Geri dönüş ve kaynak kurtarma:**

- Taşıma sonrası ve temizlik öncesi: hiçbir şey değişmemiştir. `CAMERA_CREDENTIAL_SOURCE=env` veya yalnız temizliği yapmamak yeterli.
- Temizlik sonrası kamera depodan çalışmazsa: (1) `credential-status`, (2) `set-credential <kimlik>` ile kayıt düzeltilir, (3) dedektör/kamera yeniden başlatılır.
- Düz metne dönmek zorunluysa operatör parolayı adrese elle yazar ve kimliği `STORE_CREDENTIAL_CAMERAS`'tan çıkarır. Depodaki parola hiçbir komutla gösterilmez (bilinçli).
- `.env` yedeği oluşturulmaz. Eski düz metin kopyalar (`ppe-split-main\backups\env-20261028T172010Z`) otomatik silinmez ve değiştirilmez; geçişten sonra **parola rotasyonu** önerilir.

## 8. Gizli bilgi güvenliği

| Yüzey | Durum |
|---|---|
| Terminal çıktısı (dry-run/apply/temizlik/durum) | Değer yok; adres yalnız maskeli. Testlerde özel karakterli sahte parola, kodlu biçimi, kullanıcı adları aranır |
| Rapor / denetim kaydı | Kimlik, sıra, durum, sayılar, Windows hesabı; adres/değer yok (test) |
| Hata metinleri | `ConfigError`/`CredentialError` yalnız sabit kod + kimlik (test) |
| `.env` yedeği / diff | Oluşturulmaz; temizlik sonrası klasörde yeni dosya yok (test) |
| Komut satırı | Parola argümanı yok; kamera süreçlerine `multiprocessing` spawn kanalıyla gider (komut satırında değil) |
| Ana süreç belleği | Store modunda bildirilen kameraların adresi kimlik bilgisizdir; ana süreç parola tutmaz. Açılış doğrulamasında kayıt okunur ve hemen bırakılır |
| Kamera süreci | Yalnız kendi kaydını, outbox/model açılmadan hemen önce okur; adres bağlantı ömrü boyunca bu süreçte tutulur (OpenCV gereği) |
| Telemetri/sağlık/kare meta | `redact_source` (mevcut); kilit kimliği kullanıcı bilgisiz |
| OpenCV/FFmpeg logları | Başarısız bağlantıda parola/kullanıcı bilgisi yazılmadığı ölçüldü (OpenCV 4.10) |
| **Platform kısıtı** | Python `str` değerlerinin bellekten silindiği **garanti edilmez**; aynı Windows hesabındaki bir süreç Credential Manager kaydını ve kamera sürecinin belleğini okuyabilir; geçici dosya (`.ppe-tmp`) kısa süre klasörün ACL'iyle var olur (yazımdan hemen sonra yerine taşınır/silinir) |

Gizli bilgi denetimi (`secret_audit.py`, üretim değerleri): **PASS**. 271 izlenen + 1 aday dosya, 9,58 MB Git geçmişi, 10 test container'ı, 33 kanıt dosyası; eşleşme 0.

## 9. Dedektör ve supervisor uyumluluğu

| Gereksinim | Uygulama / kanıt |
|---|---|
| Kamera süreci yalnız kendi kaydını çözer | `worker_source(cid)`; başka kameranın kaydı adrese girmez (test: `eski` kamerası için kayıt olsa bile bildirilmemişse adres değişmez) |
| Ana süreç/supervisor kimlik bilgisi taşımaz | Adresler kimlik bilgisiz; supervisor kodu değişmedi (`.env` okumaz) |
| Yanlış kamera kaydı kullanılmaz | Kayıt kimliğe bağlı + `cid` blob denetimi |
| Kayıt eksik → fail-closed | Açılışta `credential_missing` (kod 2, fatal; supervisor döngüye girmez); çalışırken silinirse yalnız o kamera kod 2 ile durur, outbox/model açılmaz (test) |
| Sessiz düz metin düşüşü yok | `CAMERA_CRED_<kimlik>` dururken bile depo kaydı yoksa başlamaz (test); `STORE_CREDENTIAL_CAMERAS` + `env` modu → `store_cameras_require_store_mode` |
| Yazım hatası | `store_camera_unknown` (listede olmayan kimlik) |
| Adreste hâlâ bilgi | `source_has_userinfo` (hangisinin geçerli olduğu belirsiz) |
| Depo erişilemez | `store_unavailable` (açılışta) |
| Kalan gömülü kaynaklar | Store modunda yalnız sayılı uyarı (değer yok); davranışları değişmez |
| Yeniden başlatma / devre kesici / kamera kilidi / outbox | Kod değişmedi; tüm paketler geçti (supervisor 109, kilit 26, outbox 40) |
| Komut satırı kaynakları | `sys.argv` ile verilen kaynaklarda bildirim uygulanmaz (değerlendirme/test yolu; davranış değişmedi) |

## 10. Test sonuçları (son kod üzerinde)

| Paket | Sonuç |
|---|---|
| Dedektör (Windows, Python 3.12.6) | **691 PASS** (646 → 691; yeni `test_legacy_credentials.py` 45; `test_credentials.py`'de bir dry-run beklentisi yeni çıktıya uyarlandı) |
| — kapsanan senaryolar | gömülü kullanıcı/parola, yüzde kodlu, IPv6, DNS, birden fazla kamera, eksik kullanıcı/parola, yanlış/onaysız kimlik, yinelenen kimlik/anahtar, aynı kaynak iki kimlik, yönetilen kamera çakışması, `CAMERA_CRED_` belirsizliği, desteklenmeyen sorgu sırrı, bozuk adres/port/kodlama, rtsp dışı şema, çakışan depo kaydı, kısmi hata + geri alma (önceden var olanlar korunur), ikinci çalıştırma, temizlik dry-run, tekil kamera temizliği, tırnaklı değer, CRLF, doğrulama hatasında dosya aynı, `ReplaceFileW` geçici/kalıcı/yarım hata, dedektör store modu (ana süreç parolasız, kamera kendi kaydı, 5 fail-closed açılış hatası, depo erişilemez, kamera süreci outbox'tan önce durur), kamera kilidi kimliği, `credential-status`, log/hata redaksiyonu |
| — gerçek OpenCV/FFmpeg | sahte RTSP sunucusu: özgün ve depodan kurulan adres aynı kimlik bilgisini gönderiyor, çıktıda sızıntı yok — PASS |
| — gerçek Windows Credential Manager + gerçek CLI | dry-run → `migrate --apply --confirm-id` → `clean --apply` → dedektör doğrulaması → `worker_source`: PASS (4 tekrar kararlı) |
| Dashboard pytest (izole PostgreSQL 17) | **626 PASS** (dashboard kodu değişmedi; regresyon) |
| Gizli bilgi denetimi | **PASS** |
| Test sonrası | `cmdkey /list` PPE kaydı **0**; izole test container'ı kalmadı |
| Üretim dosyasında dry-run | 0 gömülü; dosya özeti değişmedi |

## 11. Üretim geçiş kontrol listesi (ayrı, onaylı bakım penceresi — bu fazda YAPILMADI)

1. Dedektörün çalışacağı **Windows hesabı** kararı (supervisor/Görev Zamanlayıcı ile aynı hesap; S4U kayıtları göremez).
2. Güncel yedek; `.env` ACL `restricted` doğrulaması.
3. `migrate-credentials` dry-run: sayılar beklenenle aynı mı, elle müdahale nedenleri.
4. Türetilmiş kimlikler için dashboard'da geçmişin hangi kimlikte olduğunu doğrula → `--confirm-id`.
5. `migrate-credentials --apply` (`TAŞI`); `credential-status`.
6. `.env`: `CAMERA_CREDENTIAL_SOURCE=store` → yeniden başlat → mevcut kameralar çalışıyor mu (gömülü adresler aynen çalışır).
7. Kamera kamera: `clean-env-credentials --camera K` dry-run → `--apply` (`SİL`) → yeniden başlat → görüntü + sağlık sekmesi + incident akışı doğrulaması.
8. Tümü bitince: `clean-env-credentials` (kalan `CAMERA_CRED_*` satırları).
9. Kamera parolalarının **rotasyonu** (`set-credential`) → eski düz metin kopyaların imhası (ayrı karar).
10. Geri dönüş planı hazır (§7).

## 12. BLOCKED ve NOT_TESTED

| Madde | Durum |
|---|---|
| Gerçek RTSP kamera (gerçek NVR/Digest auth) | **BLOCKED** (kamera yok). Sahte sunucu yalnız Basic auth ile ölçüldü; Digest de aynı çözülmüş kullanıcı/parolayı kullanır ama gerçek cihazda doğrulanmadı |
| Gerçek CUDA ile dedektör dumanı | **BLOCKED** (önceki fazlarla aynı) |
| Üretimde gerçek geçiş | Yapılmadı (yasak; ayrıca üretimde gömülü bilgi yok) |
| Başka Windows hesabı / Görev Zamanlayıcı / yeniden başlatma | **NOT_TESTED** (06-D ile aynı) |
| Supervisor altında uçtan uca canlı akış | **NOT_TESTED** (RAM; birim + paket testleri) |
| macOS/Linux | Ayrıştırma ve temizlik platform bağımsız; güvenli depo yok → store modu açık hata (06-D). Linux'ta koşulmadı |
| OpenCV dışı arka uçlar / farklı FFmpeg sürümleri | **NOT_TESTED**: yüzde kodlama eşdeğerliği OpenCV 4.10 paketiyle ölçüldü; sürüm değişirse test yeniden koşulmalı (test kalıcı) |
| `sources.txt` / komut satırı kaynakları | Kapsam dışı (`.env` değil); raporlanır |

## 13. Git durumu

- Branch `integration/faz-01`, taban `b64807e`. **Tek commit** (SHA commit sonrası özet mesajında; rapor aynı commit'te olduğu için burada yazılamaz). Push/PR/merge yok.
- Değişen: `detector/camconfig.py`, `detector/credops.py`, `detector/detector.py`, `detector/detector_env.py`, `detector/tests/test_credentials.py`, `detector/.env.example`, `docs/DEPLOYMENT.md`. Yeni: `detector/tests/test_legacy_credentials.py`, bu rapor.
- Üretim: `.env` yalnız okundu (yapı analizi + dry-run; değer yazdırılmadı, SHA aynı). Gerçek Credential Manager ad alanına yazılmadı/okunmadı (dry-run yalıtılmış ad alanında). Dedektör yeniden başlatılmadı. Ana PostgreSQL, Docker imajı, model, yedekler ve başka projeler değişmedi.

## 14. Sonraki önerilen faz

1. **Hesap ve hizmet kararı + supervisor üretim etkinleştirme** (06-D/06-D.1 deposunun okunabilmesi için önkoşul).
2. Gerçek RTSP kamera geldiğinde: §11 kontrol listesiyle tek kamerada pilot geçiş (Digest auth doğrulaması dahil).
3. Eski düz metin `.env` yedeklerinin envanteri + rotasyon + güvenli imha kararı.
4. Gerçek RTSP + CUDA dumanı (RAM uygun olduğunda).
