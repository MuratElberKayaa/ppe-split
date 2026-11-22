# FAZ 06-D — Güvenli Kamera Kimlik Bilgileri ve Geçiş Raporu

| | |
|---|---|
| **Sonuç** | **Teknik kısım TAMAM (sahte kimlik bilgileriyle, gerçek Windows Credential Manager üzerinde).** Kamera parolaları dedektör bilgisayarında **Windows Credential Manager**'da (Generic Credentials, kullanıcı kapsamlı DPAPI) saklanabiliyor; `camconfig.py` içinde `set-credential`, `credential-status`, `remove-credential`, `migrate-credentials`, `clean-env-credentials` komutları var. `CAMERA_CREDENTIAL_SOURCE=store` iken parolalar YALNIZ depodan okunur, eksik/bozuk/erişilemez kayıtta kamera başlamaz ve düz metne düşülmez. Ana dedektör süreci artık parolalı adres tutmuyor; her kamera süreci yalnız kendi kaydını okuyor. **Varsayılan hâlâ `env` (geriye uyumluluk)** — gerçek geçiş operatör kararıdır ve yapılmadı. Başka Windows hesabı, Görev Zamanlayıcı, yeniden başlatma, başka bilgisayar, macOS/Linux deposu **NOT_TESTED**; gerçek kamera/CUDA **BLOCKED** |
| Taban | `integration/faz-01` @ `9f11f05` (FAZ 06-C), çalışma ağacı temizdi |
| Değişmeyenler | Dashboard backend ve şema (yalnız arayüz metinleri değişti), `supervisor.py`, `camwatch.py`, `camlock.py`, `outbox.py`, `protocol.py`, karar mantığı, `best.pt`, ana PostgreSQL, üretim `.env` dosyaları ve yedekleri |

## 0. Kabul ölçütleri

| # | Ölçüt | Sonuç | Kanıt |
|---|---|---|---|
| 1 | Windows güvenli depo seçildi ve uygulandı | **PASS** | §2–3; gerçek API testleri (test ad alanı) |
| 2 | Parolalar dashboard'a gitmiyor | **PASS** | Dashboard'a giden tek veri sync raporu (sürüm + sabit kod); test |
| 3 | Genel yapılandırma dosyalarına yazılmıyor | **PASS** | `cameras.json`/`.bak`/rapor/denetim kaydı taraması (testler) |
| 4 | Yönetim CLI'ı çalışıyor | **PASS** | Birim + gerçek süreç (`migrate-credentials --apply`, `credential-status`) |
| 5 | `.env` geçişi kuru çalıştırma | **PASS** | `test_migrate_dry_run_reports_without_secrets_and_writes_nothing` |
| 6 | Gerçek taşıma sahte veriyle doğrulandı | **PASS** | Gerçek depoya gerçek süreçle; ayrı süreç geri okudu |
| 7 | Eski yapılandırma korunuyor | **PASS** | `.env` bayt bayt aynı; kısmi hatada depo geri alındı; `env` modu değişmedi |
| 8 | Dedektör depodan okuyor | **PASS** | `worker_source` + `parse_sources` (gerçek modül) testleri |
| 9 | Supervisor yeniden başlatma davranışı korunuyor | **PASS** | Supervisor kodu değişmedi; kimlik bilgisi hatası = kamera kodu 2 (05-B: fatal, döngü yok); tüm paket |
| 10 | Hatalı/eksik/erişilemez kayıt güvenle ele alınıyor | **PASS** (simüle) / **NOT_TESTED** (gerçek ikinci hesap) | §6, §8 |
| 11 | Gizli bilgi denetimi ve regresyon | **PASS** | §10 |
| 12 | Yedek/geri yükleme ve hesap sınırları belgelendi | **PASS** | §8 |
| 13 | Üretim değiştirilmedi | **PASS** | §13 |

## 1. Başlangıç durumu (koddan doğrulandı)

| Soru | Bulgu |
|---|---|
| 1. Kimlik bilgisi okunan yerler | (a) `detector._load_env()` `detector/.env`'deki TÜM satırları `os.environ`'a kopyalıyor (`CAMERA_CRED_*` dahil); (b) `camconfig.credential()` → `entries_for()` (sync, status, dedektör açılışı `load_sources`); (c) yönetilmeyen kameralarda parola doğrudan `VIDEO_SOURCES`/`SOURCE_n` adresinin içinde (`rtsp://kullanici:parola@...`). |
| 2. Bellekte taşınma | Ana süreç tüm kameraların parolalı adresini `by_id` sözlüğünde süreç ömrü boyunca tutuyordu; ayrıca parolalar `os.environ`'da her süreçte (kamera süreçleri ve torunları dahil) duruyordu. |
| 3. Kamera süreçlerine aktarım | `multiprocessing` spawn argümanı (pickle, kanal üzerinden; **komut satırında değil**): parolalı tam adres. |
| 4. Supervisor yeniden başlatma | Supervisor `.env`/parola okumaz (FAZ 05); her dedektör başlatmasında ve 05-B kamera yeniden başlatmasında kaynak yeniden kurulur. |
| 5. `sync` / `rollback` / `.bak` | Kimlik bilgisiz (06-C testleriyle doğrulanmıştı; bu fazda depo modu için yeniden doğrulandı). |
| 6. Eski yedekler | 2026-11-18 üretim yedeği (`C:\PPE-Backups\ppe-20261118T112231Z`) `.env` içermiyor (db dump + snapshot). **Eski `ppe-split-main\backups\env-20261028T172010Z` klasörü düz metin `.env` kopyaları içeriyor** (yalnız adlar görüldü, içerik açılmadı) → temizlik planına girdi (§5.3). |
| 7. macOS / Linux | `env` modu platformdan bağımsız çalışır; güvenli depo yoktu. |

## 2. Depo seçenekleri ve karar

| Ölçüt | A. DPAPI (CurrentUser) + kendi dosya deposu | **B. Credential Manager (Generic)** | C. DPAPI-NG / TPM anahtarı (CNG) |
|---|---|---|---|
| Güvenlik | Kullanıcı kapsamlı; dosya ACL'i ve biçimi bizim sorumluluğumuz | Aynı DPAPI kullanıcı kapsamı; saklama, ACL, atomik yazma işletim sisteminde | Daha güçlü (TPM/SID tanımlayıcıları), çok daha karmaşık |
| Bağımlılık | Yok (ctypes `crypt32`) | **Yok (ctypes `advapi32`)** — `keyring`/`pywin32` eklenmedi | Yok ama kapsamlı CNG kodu |
| Hesap sahipliği | Hesaba bağlı | **Hesaba bağlı** (Persist LOCAL_MACHINE: yalnız bu makine + bu hesap; dolaşan profille gitmez) | Tanımlayıcıya bağlı |
| Hizmet / Görev Zamanlayıcı | Profil yüklü ve hesap parolası saklı olmalı | Aynı kısıt (S4U/"parolayı saklamadan" çalışmaz) | Benzer |
| Rotasyon | Kendi kodumuz | `CredWrite` üzerine yazar (atomik) | Kendi kodumuz |
| Yedek/geri yükleme | Dosya yedeklenir ama başka hesap/makinede çözülmez | Yedeklenmez (bilinçli); yeniden girilir | Taşınamaz |
| Profil kaybı | Veri kaybolur | Veri kaybolur | Veri kaybolur |
| Başka bilgisayar | Çözülmez | Taşınmaz | Taşınmaz |
| Dosya izinleri | ACL, atomik yazma, bozulma bizde | İşletim sistemi | — |
| Kurulum/operasyon | Orta (biçim, sürüm, kilit) | **Düşük** (`cmdkey /list` ile görünür) | Yüksek (yönetici, TPM) |
| Test edilebilirlik | Dosyayla kolay | **Ad alanı ile gerçek API test edilebilir** | Zor |

**Karar: B.** Görev tanımındaki ilke uyarınca daha az özel kod = daha az hata. DPAPI makine kapsamı (makinedeki herkes
çözebilir) **kullanılmadı**. Kayıt biçimi: TargetName `PPE-Detector/camera/<kamera_kimliği>`, UserName = kamera
kullanıcı adı, blob = UTF-8 JSON `{"v":1,"cid":<kimlik>,"p":<parola>}` (sürümlü; `cid` yanlış hedefe kopyalanmış
kaydı yakalar), Comment sabit açıklama. Blob en çok 2560 bayt.

**Açık sınırlar:** Aynı Windows hesabında çalışan herhangi bir süreç kaydı okuyabilir; hesabın veya yönetici
ayrıcalığının ele geçirilmesine karşı koruma değildir. Korunan: diğer Windows kullanıcıları, Git, yedek dosyaları,
dashboard/DB, profil diski kopyası (hesap anahtarı olmadan). Python `str` değerlerinin bellekten silindiği **garanti
edilmez**; yalnız ömür kısaltıldı (ctypes tamponu yazımdan sonra sıfırlanır, önbellek yok).

## 3. Kimlik bilgisi deposu (`detector/credstore.py`)

`open_store()` → `WindowsCredentialStore` (Windows) veya `store_unsupported_platform` hatası. İşlevler: `put` (oluştur/
güncelle), `get` → `(kullanıcı, parola)` | `None`, `info` (yalnız meta: var/geçerli/son güncelleme/hata), `delete`,
`list_ids`. Hata kodları sabit sözlüktür ve iletiye içerik yazılmaz: `credential_corrupt`, `store_unavailable`
(erişim reddi, oturum/profil yok — yanlış hesap), `store_error_*`, `password_too_long`, `username_invalid`,
`camera_id_invalid`, `namespace_invalid`. Kayıtlar kamera **kimliğine** bağlıdır: kamera adı değişince parola
kaybolmaz. Depo Git dışındadır (Windows kasası). Ad alanı (`PPE_CREDENTIAL_NAMESPACE`) yalnız testlerin gerçek
kayıtlara dokunmaması içindir.

## 4. CLI (`python camconfig.py ...`, uygulama `detector/credops.py`)

| Komut | Davranış |
|---|---|
| `set-credential <kimlik> [--username U]` | Kullanıcı adı sorulur (veya `--username`); parola `getpass` ile **iki kez, görünmeden** — komut satırı argümanı YOK (`--password` reddedilir), PowerShell geçmişine düşmez. Var olan kayıt için açık "evet" (rotasyon). Yazımdan sonra depodan geri okunup karşılaştırılır. Çıktı: kamera, depo türü, Windows hesabı, "otomatik yeniden başlatma yok". Bilinmeyen kimlikte uyarı (yazım hatası). |
| `credential-status` | Kaynak modu, hesap, depo erişimi; kamera başına depo kaydı (var/yok/bozuk/erişilemez), son güncelleme, yapılandırmadaki durumu, `.env`'de düz metin kopyası var mı. Değer/adres yok. |
| `remove-credential <kimlik>` | Kamera etkinse etkisi yazılır ("yeniden başladığında bu kamera başlamaz"); geri alınamazlık açıklanır; **kimlik aynen yazılarak** onaylanır (yanlış kameraya karşı); önce `remove_requested` denetim kaydı (yazılamazsa silinmez), sonra silme ve sonuç kaydı. |
| `migrate-credentials [--apply] [--replace-existing] [--env-file]` | §5 |
| `clean-env-credentials [--apply] [--inventory KLASÖR]` | §5.3 |

Denetim kaydı: `%LOCALAPPDATA%\PPE-Detector\credentials\credential-audit.jsonl` (klasör yalnız kullanıcıya açık;
eylem, kamera kimliği, sonuç, Windows kullanıcısı, sayılar — gizli değer yok). Dashboard'a gönderilmez.

## 5. `.env` geçişi

### 5.1 Kuru çalıştırma (varsayılan)
Gösterilen: bulunan `CAMERA_CRED_*` sayısı, taşınacak, depoda aynı, **çakışma** (depoda farklı), hatalı (biçim/
kimlik), depo hatası; hiçbir kaynakta kimlik bilgisi olmayan etkin yönetilen kameralar; `VIDEO_SOURCES`/`SOURCE_n`
içinde **adrese gömülü** kimlik bilgisi taşıyan kaynaklar (bu araç taşımaz: kamera dashboard'da aynı kimlikle
yönetime alınıp `set-credential` kullanılır); `.env` dosya izinleri (yalnız hesap + SYSTEM + Administrators mı).
Parola gösterilmez; hiçbir şey yazılmaz.

### 5.2 Uygulama (`--apply`)
1. Hatalı kayıt veya depo hatası varsa durur; çakışma varsa `--replace-existing` olmadan durur (hangisinin doğru
   olduğu bilinmeden üzerine yazılmaz).
2. Operatör `TAŞI` yazarak onaylar.
3. Kayıtlar depoya yazılır; ardından `.env`'deki **tüm** kayıtlar depodan geri okunup karşılaştırılır.
4. Tek hata → yazılanlar silinir, değiştirilenler eski değerine döner; `.env` değişmez.
5. `.env` bayt bayt aynı kaldığı doğrulanır (otomatik silinmez, kopyalanmaz, loglanmaz).
6. Gizli bilgi içermeyen rapor: `credential-migration-<UTC>.json` (denetim klasörü).
7. Geri dönüş yolu: `CAMERA_CREDENTIAL_SOURCE=env` bırakılır (dosya değişmediği için çalışır). Tekrar çalıştırma
   güvenlidir ("Yapılacak işlem yok").

### 5.3 Düz metin temizliği (ayrı, onaylı — bu fazda gerçek dosyada ÇALIŞTIRILMADI)
Koşullar: dosya `CAMERA_CREDENTIAL_SOURCE=store` diyor, depo erişilebilir, her `CAMERA_CRED_*` depoda **aynı**.
Envanter: aynı klasördeki diğer `.env*` dosyaları ve `--inventory` ile verilen klasörlerde adında `env` geçen dosyalar
(yalnız adlar). Operatör kamera erişimini dedektörde doğruladıktan sonra `SİL` yazar; yalnız `CAMERA_CRED_*`
satırları kaldırılır (yorumlar ve diğer satırlar bayt bayt korunur), **yedek oluşturulmaz** (düz metin kopya
üretmemek için), dosya `ReplaceFileW` ile değiştirilir (dosyanın ACL'i korunur). Önerilen sıra: geçiş → store modu +
yeniden başlatma + kamera doğrulaması → temizlik → **parola rotasyonu** (düz metin kopyalar yedeklerde kalmış
olabilir: ör. `ppe-split-main\backups\env-20261028T172010Z`) → eski kopyaların güvenli imhası (ayrı karar).

## 6. Dedektör ve supervisor entegrasyonu

| Mod | Davranış |
|---|---|
| `CAMERA_CREDENTIAL_SOURCE=env` (varsayılan) | 06-C ile aynı (düz metin `.env`). Fark: açılışta kaynak listesi kurulduktan sonra `CAMERA_CRED_*` süreç ortamından **silinir** → kamera süreçleri ve torunları düz metin parolayı ortamda devralmaz. |
| `store` | Açılışta (ana süreç) her etkin, kimlik bilgisi gerektiren kamera için kayıt **doğrulanır** (okunur ve bırakılır); adresler kimlik bilgisiz kurulur; kamera süreci kendi kaydını outbox/model açılmadan **hemen önce** okur (`worker_source`). Ana süreç parolalı adres tutmaz; bir kamera süreci başka kameranın kaydını okumaz. `.env`'de kalan `CAMERA_CRED_*` kullanılmaz (uyarı + temizlik komutu). |
| Hata | Açılışta: kod 2 (`config_invalid`, supervisor'da fatal → yeniden başlatma döngüsü yok). Kamera sürecinde (kayıt sonradan silindi/bozuldu/erişilemez): **yalnız o kamera** kod 2 ile durur (05-B: fatal, diğer kameralar sürer), sağlık "Müdahale gerekli", yönetim "Uygulanamadı". Anonim bağlanma denenmez, `.env`'e düşülmez. |
| Rotasyon | Kayıt değişince hiçbir şey kendiliğinden yeniden başlamaz. Yeni parola kamera süreci yeniden başladığında okunur: dedektörün kontrollü yeniden başlatılması (`supervisor.py stop` + `run`) veya kamera sürecinin 05-B kurtarmasıyla yeniden açılması. |
| Sızıntı | Durum/sağlık/manifest/telemetri dosyaları ve kare meta'sı adres içermez (mevcut); hata metinleri `redact_text`'ten geçer; kamera kilidi kimliği kimlik bilgisinden bağımsız (çift kamera koruması değişmedi). |

`sync` store modunda kayıtları **aynı hesabın** deposundan doğrular (dedektörle aynı hesap şartı) ve parolalı adres
kurmaz; eksik kayıt → dosya yazılmaz, dashboard "Uygulanamadı: … set-credential …". Dashboard'a yalnız sürüm ve sabit
neden kodu gider (yeni kodlar için Türkçe metinler eklendi; form yönergesi `set-credential` gösteriyor).

## 7. Güvenlik ve sızıntı testleri

Özel karakterli sahte parola (`:` `@` `/` `#` ve Türkçe harf) ile: CLI çıktıları, alt süreç stdout/stderr,
`cameras.json`, sync raporu, geçiş raporu, denetim kaydı, `ConfigError`/`CredentialError` iletileri,
`redact_source`/`redact_text` çıktıları — hiçbirinde parola, kullanıcı adı veya kodlanmış biçimi yok.
`--password` argümanı reddediliyor. Gizli bilgi denetimi (üretim değerleri): PASS.

## 8. Yedek, kurtarma ve hesap değişikliği

| # | Senaryo | Durum | Davranış / prosedür |
|---|---|---|---|
| 1 | Aynı hesapla yeniden başlatma | **TESTED** | Yazan süreç bittikten sonra ayrı süreç aynı kaydı okudu |
| 2 | Windows yeniden başlatma | NOT_TESTED (yeniden başlatılmadı) | `CRED_PERSIST_LOCAL_MACHINE` kalıcıdır (belgelenmiş Windows davranışı) |
| 3 | Farklı Windows hesabı | NOT_TESTED (ikinci hesap oluşturulmadı); hata eşlemesi birim testli | Kayıt görünmez → `credential_missing` / `store_unavailable` → kamera başlamaz (fail-closed). O hesapla `set-credential` ile yeniden girilir |
| 4 | Kayıt bozulması | **TESTED** (gerçek depo) | `credential_corrupt` → kamera başlamaz; `set-credential` ile yeniden yaz |
| 5 | Depo kaybı (profil silindi) | Belgelendi | Kurtarma = parolaları yeniden girmek (kamera yönetim kaydı/NVR'den); depo yedeklenmez |
| 6 | Başka bilgisayara taşıma | Belgelendi (taşınmaz) | Yeni makinede `set-credential` (veya geçici `.env` + `migrate-credentials` + temizlik) |
| 7 | Görev Zamanlayıcı başka kullanıcıyla | NOT_TESTED (görev oluşturulmadı) | Görev, kayıtları yazan hesapla ve "Kullanıcı oturum açmış olsun ya da olmasın" + **parola saklanarak** çalışmalı; S4U ("parolayı saklama") ve LocalSystem kayıtları göremez |
| 8 | Rotasyon sonrası geri dönüş | Belgelendi | Depo tek değer tutar (sürüm geçmişi yok): eski parolaya dönmek = eski parolayı yeniden girmek; geçiş öncesine dönmek = `CAMERA_CREDENTIAL_SOURCE=env` (temizlik yapılmadıysa) |
| 9 | Düz metin `.env`'den kurtarma | **TESTED** | `migrate-credentials --apply` (doğrulamalı, tekrar güvenli) |
| 10 | Yedeğin tek başına sırrı çözmemesi | Tasarım gereği | Uygulama yedekleri (DB dump, snapshot, `cameras.json`) kimlik bilgisi içermez; Credential Manager kasası hesap anahtarı olmadan çözülemez. **Uyarı:** eski düz metin `.env` yedekleri bu güvenceyi bozar → temizlik + rotasyon |

Bu fazda yeni şifreleme anahtarı veya ana anahtar üretilmedi; üretim yedeklerine dokunulmadı.

## 9. Platform uyumluluğu

| Platform | `env` modu | `store` modu |
|---|---|---|
| Windows 11 (bu makine) | TESTED | **TESTED** (gerçek API, ctypes) |
| Linux | Değişmedi (kod yolu platformdan bağımsız; bu fazda Linux'ta koşulmadı) | **Desteklenmiyor**: açık `store_unsupported_platform` hatası, kamera başlamaz |
| macOS | NOT_TESTED | **Desteklenmiyor** (Keychain geliştirilmedi) — açık hata |

Windows modülleri yalnız `WindowsCredentialStore` oluşturulurken yüklenir; platform bağımsız testler etkilenmez.

## 10. Test sonuçları (hepsi bu fazda, son kod üzerinde)

| Paket | Sonuç |
|---|---|
| Dedektör paketi (Windows, Python 3.12.6) | **646 PASS** (621 → 646; yeni `test_credentials.py` 25; `test_camconfig` bir test açılıştaki ortam temizliğine uyarlandı) |
| — gerçek Windows Credential Manager testleri | oluştur/güncelle/oku/sil/listele, bozuk ve yanlış hedefe kopyalanmış kayıt, sınırlar, 4 iş parçacığıyla eşzamanlı güncelleme, ad alanı yalıtımı, gerçek CLI süreci + ayrı süreçte okuma: PASS |
| Dashboard pytest (izole PostgreSQL 17) | **626 PASS** (backend değişmedi; arayüz metinleri) |
| Edge E2E — kamera yönetimi / sağlık / geçmiş / canlı | **17/17**, **20/20**, **42/42**, **153/153 PASS** |
| Gizli bilgi denetimi | **PASS** (269 izlenen + 3 aday dosya, 9,47 MB Git geçmişi: 0 eşleşme) |
| Test sonrası Credential Manager | `cmdkey /list` içinde PPE kaydı **0** (test ad alanı temizlendi; gerçek ad alanına hiç yazılmadı) |
| Farklı Windows hesabı, yetkisiz kullanıcı erişimi, yeniden başlatma, Görev Zamanlayıcı | **NOT_TESTED** |
| Gerçek RTSP kamera / CUDA | **BLOCKED** |

Bu fazda bulunan ve düzeltilen: Windows süreç ortamı adları büyük harfe çevirdiği için ortamdan okunan
`CAMERA_CRED_depo` durum raporunda `DEPO` olarak görünüyordu (büyük/küçük harf duyarsız eşleşme).

## 11. Performans (gerçek Credential Manager, sahte kayıtlar)

| Ölçüm | Sonuç |
|---|---|
| Okuma (`get`) | p50 **0,12 ms**, p95 0,21 ms |
| Meta (`info`) | p50 0,12 ms |
| Yazma (`put`, yalnız operatör komutu) | p50 20,6 ms, p95 28,9 ms |
| 64 kayıt listeleme | 1,05 ms |
| Açılış doğrulaması (store modu) | 1 kamera 0,5 ms, 16 kamera 4,3 ms, 64 kamera 18,2 ms (p50) |
| Kamera süreci kendi kaydını okuma (`worker_source`) | p50 0,2–0,3 ms |
| Bellek | modül + depo açılışı ≈ +5 MB (ctypes/import); 5000 ek okumada RSS artışı **0** (sızıntı yok) |

Kayıt kamera başına süreç başlangıcında bir kez çözülür (yeniden bağlanmalarda tekrar çözülmez; düz metin önbellek
yok). Supervisor'a etki yok (kod değişmedi).

## 12. Kalan riskler

| ID | Öncelik | Risk | Öneri |
|---|---|---|---|
| R1 | **P0** | Varsayılan hâlâ `env` (düz metin); üretimde geçiş yapılmadı | Operatör onaylı geçiş penceresi: migrate → store + yeniden başlatma → doğrulama → temizlik → rotasyon |
| R2 | **P0** | Gerçek kamera/CUDA dumanı BLOCKED | Önceki fazlarla aynı |
| R3 | P1 | Yönetilmeyen kameralarda parola `VIDEO_SOURCES` adresinin içinde (araç taşımaz, raporlar) | Kameraları dashboard'da aynı kimlikle yönetime al + `set-credential` |
| R4 | P1 | Eski düz metin `.env` kopyaları (`ppe-split-main\backups\env-20261028T172010Z`) | Envanter + rotasyon + güvenli imha (ayrı karar; bu fazda dokunulmadı) |
| R5 | P1 | Hesap bağımlılığı: hizmet hesabına / S4U görevine geçişte kayıtlar erişilemez | Hesap kararı supervisor üretime alınırken verilmeli; o hesapla `set-credential` |
| R6 | P2 | Aynı hesapta çalışan kötü amaçlı süreç kayıtları okuyabilir; Python bellek temizliği garanti değil | Hesap sertleştirme; kapsam dışı |
| R7 | P2 | Denetim kaydı yereldir (dashboard'da görünmez) | İstenirse yalnız eylem/sonuç kodlarıyla dashboard'a bildirme |
| R8 | P2 | Kamera süreci parolalı adresi bağlantı ömrü boyunca tutar (OpenCV/FFmpeg için gerekli) | Kabul |

## 13. Production GO / NO-GO ve Git

**NO-GO** (bu faz üretim dağıtımı değildir): R1, R2; 06-A/06-C engelleri (0007/0008 migration, imaj, supervisor).
Bu fazda: gerçek `.env` kayıtları okunmadı/taşınmadı/silinmedi (analizde yalnız anahtar adları), gerçek ad alanında
hiçbir kayıt oluşturulmadı (`cmdkey /list`: 0), kamera parolaları ve bağlantıları değişmedi, ana PostgreSQL ve
dashboard'a dokunulmadı, migration uygulanmadı, supervisor/Görev Zamanlayıcı etkinleştirilmedi, yedekler değişmedi,
başka projelerin container'larına erişilmedi.

Git: `integration/faz-01`, taban `9f11f05`; **tek commit**; push/PR/merge yok.

## 14. Sonraki faz önerileri

1. **Geçiş penceresi (operatör onaylı):** üretim makinesinde dedektörün çalışacağı hesap kararı → `migrate-credentials`
   kuru → uygula → `CAMERA_CREDENTIAL_SOURCE=store` → yeniden başlatma ve kamera doğrulaması → `clean-env-credentials`
   → kamera parolası rotasyonu → eski düz metin kopyaların imhası.
2. Yönetilmeyen (`VIDEO_SOURCES`) RTSP kameralarının dashboard'a aynı kimlikle alınması.
3. Dedektör bilgisayarından kimlik bilgili akış testi (`camconfig.py test <kimlik>`; sonuç yalnız kod olarak dashboard'a).
4. Gerçek RTSP kamera + CUDA dumanı (RAM uygun olduğunda).
