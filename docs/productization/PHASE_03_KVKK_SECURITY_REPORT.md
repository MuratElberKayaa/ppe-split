# FAZ 03 — KVKK ve Güvenlik Operasyonu Raporu (03-A)

| | |
|---|---|
| **Sonuç** | **Teknik kısım TAMAM (izole ortamda).** Görüntü imha aracı, imha kaydı, API/arayüz desteği ve aydınlatma taslağı hazır; LAN/TLS profili güncel kodla yeniden doğrulandı. **Saklama süresi tanımlanmadığı için bugün hiçbir görüntü silinmiyor** |
| Yol haritası | R-07 (KVKK: saklama, imha, şifreleme) ve R-12 (TLS/LAN) |
| Kapsam dışı | Saklama sürelerinin seçimi (hukuk), şifreli yedek (K3 anahtarları), `.env` yedeklerinin silinmesi (K9), üretimde etkinleştirme, push |
| Taban | `integration/faz-01` @ `8482b62` |

## 1. Sonuç özeti

| Kontrol | Önce | Sonra |
|---|---|---|
| Dashboard pytest (izole PostgreSQL 17; `lan_profile_check` dahil) | 427 | **443** (16 yeni imha testi) |
| Edge tarayıcı testi (`ui_check.mjs`) | 42/42 | 42/42 |
| Chrome canlı fixture testi (`ui_check_10a7.py`) | 153/153 | 153/153 |
| LAN TLS smoke (`deploy/lan/lan_smoke.py`, gerçek TLS, Caddy) | 21/21 (FAZ 6) | **21/21** (güncel kod) |

Hepsi izole koştu: geçici `postgres:17` (tmpfs), ayrı compose projesi (`ppe-split-test`), ayrı ağlar, rastgele
parolalar, sentetik veri. Ana DB'ye ve üretim projesine komut gönderilmedi; koşulardan sonra container/ağ kalmadı.

## 2. Görüntü imhası (`dashboard/maintenance/retention.py`)

**Neden yalnız görüntü:** ihlal anı görüntüleri (snapshot) sistemdeki en hassas kişisel veridir. Olay kayıtları kimlik
içermez; sayımlar, durumlar ve insan inceleme kararları onlardan hesaplanır. Olay kaydı imhası ayrı bir karar ve
özetleme işi gerektirir (`docs/DATABASE.md` "Olay kaydı saklama").

**Tasarım**

| Konu | Karar |
|---|---|
| Varsayılan | KAPALI. `SNAPSHOT_RETENTION_DAYS` tanımlı değilse araç "KAPALI" der, hiçbir modda süre kendiliğinden seçilmez |
| Süre | 1–3650 gün; geçersiz değer hata verir (dashboard açılışı da durur, sessizce yok sayılmaz) |
| Ölçüt | Görüntüyü anan olayın zamanı, DB saatiyle hesaplanan kesimden eski. `snapshot_path` tekildir (her görüntü tek olay) |
| Elle imha | `--days N --apply --confirm <adet>`; adet DRY RUN'daki sayıyla aynı değilse hiçbir şey silinmez |
| Otomatik imha | `--auto` yalnız `RETENTION_AUTO=1` + süre tanımlıysa; aday sayısı `RETENTION_AUTO_MAX`'ı (5000) aşarsa hiçbir şey silinmez, çıkış 2 (yanlış saat/süre koruması; ilk büyük imha elle) |
| Güvenlik | Yalnız `snapshots/alert_<uuid>.jpg`; sembolik bağ, klasör ve dışarı çözülen yol atlanır; silmeden hemen önce aynı kesimle DB'de yeniden denetlenir |
| DB | Satırlar silinmez/değişmez; `ppe_app` rolüne DELETE gerekmez (araç bu rolle test edildi) |
| İmha kaydı | `audit_log` `retention_purge`: mod, süre, kesim, imha edilen/başarısız adet, bayt, en eski/en yeni görüntü zamanı. Dosya adı ve görüntü yazılmaz |
| Görünürlük | API `snapshot_expired: true` (dosyası beklenmedik biçimde eksik olandan ayrı); arayüz "süresi doldu, imha edildi" / "saklama süresi doldu; görüntü imha edildi. Olay kaydı korunuyor." |

**Testler (`dashboard/tests/test_retention.py`, 16):** süresiz kapalı; geçersiz süreler (5 değer); DRY RUN hiçbir
şeyi değiştirmiyor; yanlış onay adedi; uygulama: dosyalar silinir, kayıtlar ve yollar kalır, imha kaydı doğru ve
dosya adı içermez, ikinci çalıştırma aday bulmaz; uygulama rolünde DELETE yok ama araç çalışır; şema değişmezi
(tekil yol); plan ile uygulama arasında değişen kayıt korunur; sembolik bağ ve klasör izlenmez; otomatik mod
(kapalı, süresiz, `--days` reddi, sınır aşımı, geçersiz sınır, başarılı imha); API imha edilen ile eksik dosyayı
ayırır; CLI JSON çıktısı.

**Yapılandırma:** `docker-compose.yml` dashboard ortamına `SNAPSHOT_RETENTION_DAYS` (boş), `RETENTION_AUTO` (0),
`RETENTION_AUTO_MAX` (5000); `.env.example` açıklamalı. Kullanım ve Görev Zamanlayıcı örneği: `docs/DATABASE.md`
"Görüntü imhası". Geri dönüş sonrası yeniden imha adımı: `docs/BACKUP_RESTORE.md`.

## 3. LAN / TLS profili (R-12)

FAZ 6'da hazırlanan profil (Caddy ters vekil, `docker-compose.lan.yml`, `SECURITY_PROFILE=lan`) güncel kodla yeniden
doğrulandı: `lan_smoke.py` 21/21 (HTTP→HTTPS, sertifika doğrulama, HSTS, CSP, `__Host-` güvenli çerez, yabancı Origin
403, WSS, ingest token, sahte `X-Forwarded-Proto` 403…) ve `lan_profile_check` (pytest içinde) PASS. Kod
değişikliği gerekmedi. **Etkinleştirilmedi:** gerçek LAN istemcisi, kurum sertifikası, güvenlik duvarı ve KVKK onayı
`docs/LAN_DEPLOYMENT.md` ön koşullarında açık.

## 4. Belgeler

- `docs/legal/AYDINLATMA_METNI_TASLAK.md` (yeni): saha levhası ve ayrıntılı metin taslağı, `[yer tutucular]`, sistemin
  gerçekte yaptığı/yapmadığıyla teknik eşleştirme tablosu. **Hukuki onay yok; bu hâliyle kullanılamaz.**
- `docs/PRIVACY_READINESS.md`: envanterde görüntü satırı, aydınlatma ve saklama/imha maddeleri güncellendi; karar
  bekleyen süreler listelendi.
- `docs/DATABASE.md`: "Görüntü imhası" bölümü; olay kaydı saklama önerisi ayrı başlıkta korundu.
- `docs/BACKUP_RESTORE.md`: geri dönüş sonrası imha adımı ve yedek saklama süresi notu.

**Düzeltme (FAZ 02-C):** inceleme panelindeki kişisel veri uyarısı "gerekçe … denetim kaydında saklanır" diyordu;
gerekçe denetim kaydına yazılmaz (`auth/store.py` izin listesi), yalnız inceleme geçmişinde durur. Metin düzeltildi.

## 5. R-07 kabul ölçütleri

| Ölçüt (PHASE_00 §10) | Durum |
|---|---|
| Otomatik imha testi | ✅ Araç + otomatik mod + 16 test. Üretimde etkin değil: süre kararı bekleniyor |
| Şifreli yedek + `restore_check` PASS | ⏳ Araç FAZ 02-A'da hazır; saklayıcı anahtarlar (K3) onay bekliyor. 2026-11-18 yedeği şifresiz |
| `backups/env-*` temizliği | ⏳ Üretim klasöründe `backups/env-20261028T172010Z/` (2 dosya: `root.env`, `detector.env`, 2026-10-27/28). İçerik okunmadı. Silme veya şifreli arşive taşıma kullanıcı kararı (K9 parola rotasyonuyla birlikte) |
| Aydınlatma metni | 🟡 Teknik taslak hazır; hukuk onayı gerekir |

## 6. Karar bekleyenler

1. **Saklama süreleri (hukuk / veri sorumlusu):** görüntü N gün, olay kayıtları ve inceleme gerekçeleri M ay, yedekler
   (≤ N), imha kayıtları, periyodik imha sıklığı.
2. **Etkinleştirme:** süre belirlenince `.env`'e `SNAPSHOT_RETENTION_DAYS`, ilk imha elle (`--apply --confirm`),
   sonra isteğe bağlı `RETENTION_AUTO=1` + günlük zamanlayıcı. Yeni release imajı (K8) gerekir; RC bu aracı içermez.
3. **K3:** saklayıcı anahtarlar ve mevcut yedeğin şifrelenmesi. **K9:** `.env` yedekleri ve parola rotasyonu.
4. Olay kaydı / gerekçe imhası, görüntü maskeleme (ilgili kişi erişim talebi) ve yedek rotasyonu: sonraki iş.

## 7. Değişen dosyalar

Yeni: `dashboard/maintenance/retention.py`, `dashboard/tests/test_retention.py`,
`docs/legal/AYDINLATMA_METNI_TASLAK.md`, bu rapor.
Güncellenen: `dashboard/app.py` (`snapshot_expired`, süre ayarı), `dashboard/auth/store.py` (imha kaydı alanları),
`dashboard/static/index.html` (imha mesajları, uyarı düzeltmesi), `docker-compose.yml`, `.env.example`,
`docs/DATABASE.md`, `docs/PRIVACY_READINESS.md`, `docs/BACKUP_RESTORE.md`.
