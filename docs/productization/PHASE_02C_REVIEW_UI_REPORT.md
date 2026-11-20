# FAZ 02-C — İnsan İnceleme Arayüzü Raporu

| | |
|---|---|
| **Sonuç** | **TAMAM (izole ortamda).** İnsan inceleme arayüzü eklendi ve gerçek tarayıcıda test edildi. Üretimde hiçbir şey değişmedi |
| Kapsam | Yol haritası R-10'un arayüz kısmı (FAZ 10-A.6 raporu §10'daki 8 madde). Backend (0007, `db/reviews.py`, iki API ucu) FAZ 10-A.6'da hazırdı ve değiştirilmedi |
| Kapsam dışı | 0007'nin üretim DB'sine uygulanması, yeni imajın derlenmesi ve deploy (K6, K8). Push |
| Taban | `integration/faz-01` @ `20db3cc` |

## 1. Sonuç özeti

| Kontrol | Önce | Sonra |
|---|---|---|
| Dashboard pytest (izole PostgreSQL 17) | 427 PASS | 427 PASS |
| Edge tarayıcı testi (`ui_check.mjs`, sentetik fixture) | 30/30 | **42/42** (12 yeni inceleme kontrolü) |
| Chrome canlı fixture testi (`ui_check_10a7.py`) | 153/153 | 153/153 (değişmeyen ekranlarda gerileme yok) |

Testlerin hepsi `tools/reliability/isolated_dashboard_tests.py` ile koştu: geçici `postgres:17` container'ı, internal
ağ, rastgele parolalar, sentetik veri. Ana DB'ye ve gerçek görüntülere bağlanılmadı. Kod container'a salt okunur
bağlandı; `ppe-dashboard:latest` ve RC etiketleri değişmedi.

## 2. Yapılanlar (FAZ 10-A.6 §10 maddeleri)

| # | Madde | Durum |
|---|---|---|
| 1 | Listede inceleme rozeti ve `review_status` filtresi; özette `by_review_status` | ✅ Geçmiş tablosunda "İnceleme" sütunu (rozet + karar zamanı), "İnsan incelemesi" filtresi, "İnceleme bekleyenler" düğmesi (yalnız karar yetkisi olan rolde). İstatistikte ayrı "İnsan incelemesi" kutusu |
| 2 | Detayda karar paneli | ✅ Üç karar ve açıklamaları; not alanı (500 karakter, sayaç, kişisel veri uyarısı); kararı değiştirirken gerekçe zorunlu (istemci + sunucu); `expected_version`; gönderim sırasında düğme kilidi |
| 3 | 409 çakışma ve 503 yeniden deneme | ✅ Çakışmada "… tarafından … tarihinde … olarak değiştirildi" kutusu, güncel durum ve geçmiş yenilenir, kullanıcının seçimi ve notu korunur. Ağ hatası/503'te aynı içerik aynı `request_id` ile yeniden gönderilir (sunucu ikinci kez kaydetmez); içerik değişince yeni kimlik üretilir |
| 4 | Karar geçmişi, viewer'a gizli | ✅ Detayda en yeni üstte liste (karar, zaman, inceleyen, önceki karar, gerekçe). Viewer'da geçmiş ve form yok; API 403 |
| 5 | Viewer için salt okunur sonuç | ✅ Rozet ve zaman; inceleyen adı ve gerekçe gösterilmez (sunucu da göndermez) |
| 6 | Etiketleme adaylığı | ✅ Onay kutusu ve açıklaması: "görüntü bu işaretle eğitim verisi olmaz; aktarım ayrı onay gerektirir" |
| 7 | Klavye, 390 px, tarayıcı senaryoları | ✅ Yerel radyo/onay kutusu/metin alanı, `aria-live` durum satırı, `role=alert` çakışma kutusu. 390 px'te panel taşmıyor. Senaryolar §3 |
| 8 | Otomatik sayım ile insan kararının ayrılması | ✅ Otomatik "Doğrulanmış ihlal" → **"Kayıtlı ihlal"** (anlamı: başlangıç olayı kaydedilmiş). İnsan kararları ayrı kutuda ve açıklamalı; "Yanlış alarm" otomatik sayımı değiştirmez |

### Tasarım kararları ve plandan sapmalar

| Konu | Karar | Neden |
|---|---|---|
| Varsayılan görünüm | Geçmiş varsayılan olarak **tüm** ihlalleri gösterir; kuyruk "İnceleme bekleyenler" düğmesiyle açılır | §10.1 varsayılanı UNREVIEWED kuyruğu öneriyordu. "İhlal Geçmişi" sekmesinin anlamını değiştirmemek ve incelenmiş kayıtları gizlememek için düğme seçildi. Kolayca değiştirilebilir |
| `INCONCLUSIVE` etiketi | **"Karar verilemedi"** | Otomatik durumda "Belirsiz" (`unknown`) zaten var; aynı ekranda iki anlamlı tek kelime karışıyordu |
| `request_id` üretimi | `crypto.getRandomValues` ile UUID v4 | `crypto.randomUUID` yalnızca güvenli bağlamda (HTTPS/localhost) var; LAN'da düz HTTP kullanılırsa kırılırdı |
| Karar geçmişi biçimi | Liste (`<ol>`), tablo değil | Detay penceresindeki tablo satırları olay zaman çizelgesi olarak okunuyor; karışmasın |
| Canlı uyarı kartları | İnceleme gösterilmiyor | Kart canlı akıştır; karar geçmiş kaydına aittir. Detaya oradan gidilebiliyor |

## 3. Yeni tarayıcı kontrolleri (`dashboard/tests/ui/ui_check.mjs`)

1. Her satırda inceleme rozeti, başlangıçta "İncelenmedi"; otomatik durum rozetinden (`.pill`) ayrı sınıf.
2. "İnceleme bekleyenler" kuyruğu API'deki UNREVIEWED sayısını veriyor.
3. Karar paneli: 3 seçenek, 500 karakter sınırı ve sayaç, kişisel veri uyarısı, adaylık açıklaması.
4. Seçim yapılmadan gönderim yok (sunucuya istek gitmiyor).
5. "Yanlış alarm" + gerekçe: **çift tıklamada tek karar**; panel, liste satırı ve geçmiş güncelleniyor; gerekçedeki HTML metin olarak gösteriliyor; ekranda "null"/"undefined" metni yok.
6. Kararı değiştirme: gerekçesiz ve aynı karar istemcide duruyor; gerekçeyle sürüm 2, önceki karar geçmişte.
7. **Çakışma (409):** ikinci bir inceleyici (kapsamı cam1 olan kullanıcı) araya giriyor; panel onun kararını ve adını gösteriyor, kullanıcının seçimi korunuyor, yeniden kaydetme sürüm 4'ü yazıyor.
8. **Ağ kopması:** sunucu kararı işliyor ama yanıt istemciye ulaşmıyor; yeniden gönderim aynı `request_id` ile gidiyor, "zaten kaydedilmişti" yanıtı geliyor ve karar ikinci kez yazılmıyor.
9. İstatistikteki inceleme kutusu API ile aynı; otomatik "Kayıtlı ihlal" sayısı kararlardan etkilenmiyor.
10. 390 px: karar paneli, seçenekler ve not alanı pencereye sığıyor.
11. Viewer: sonuç salt okunur; form, inceleyen adı ve gerekçe yok; yazma ve geçmiş API'leri 403.
12. Kamera kapsamı: cam1 inceleyicisi kendi kamerasında karar verebiliyor; kapsam dışı ihlale yazma 404.

Test sırasında bulunan ve düzeltilen hata: karar satırında, seçmeli öğe boş olduğunda DOM'a düz "null" metni
yazılıyordu (`replaceChildren(null)`). Ekran görüntüsünde fark edildi, düzeltildi ve 5., 7. ve 11. kontrollere
"null/undefined metni yok" koşulu eklendi.

## 4. Güvenlik ve gizlilik

- İnceleme modülünde sunucudan gelen her değer `textContent` ile yazılıyor; `innerHTML` kullanılmadı. CSP değişmedi (script hash'i açılışta hesaplanıyor; satır içi olay işleyicisi yok).
- Yazma isteği `X-CSRF-Token` ve oturum çereziyle gidiyor; 401'de giriş ekranına dönülüyor, çıkışta panel ve önbellek temizleniyor (oturum kuşağı kontrolü).
- Yetki sunucuda: arayüzde gizlenen her şey API'de de reddediliyor (testler 11 ve 12).
- `docs/PRIVACY_READINESS.md`: kişisel veri envanterine inceleme kararı ve gerekçe satırları; inceleme akışına arayüz, uyarı ve saklama notu eklendi.

## 5. Üretime etkisi ve sonraki adımlar

**Bu fazda üretimde hiçbir şey yapılmadı.** Ana DB hâlâ 0006; arayüz yalnızca 0007'li bir DB ile anlamlı.

- **RC imajı bu arayüzü içermiyor.** `ppe-dashboard:0.10.7-rc.faz02a1`, `65fe6ba`'dan derlendi. Arayüzü üretime almak için yeni bir release imajı gerekir: K8 sürüm numarası kararı ve bu commit'ten temiz ağaçla derleme.
- **0007 penceresi (K6):** FAZ 10-A.6 §8 ve FAZ 02-A §7 adımları: güncel yedek ve `restore_check`, migration provası (11/11 PASS, 2026-11-18), 0007 + yeni imaj, `/health/ready` revision 0007, `db.roles check`. `scripts/ppe_ops.py` `TABLES` listesine iki inceleme tablosunun eklenmesi o pencerede yapılmalı.
- Açık riskler (FAZ 10-A.6 §9'dan devam): tek inceleyici yeterli (dört göz yok); `review` ucunda hız sınırı yok; gerekçe düzeltilemez; etiketleme adaylarının dışa aktarım süreci tasarlanmadı; saklama süresi (KVKK) kararı inceleme tablolarını da kapsamalı.

## 6. Değişen dosyalar

- `dashboard/static/index.html`: inceleme modülü, liste sütunu ve filtre, istatistik kutusu, etiket düzeltmeleri.
- `dashboard/tests/ui/ui_check.mjs`: 12 yeni kontrol; istatistik etiket beklentisi güncellendi.
- `docs/PRIVACY_READINESS.md`: envanter ve akış notu.
- Bu rapor.

Ekran görüntüleri yerel ve geçicidir; Git'e eklenmedi (sentetik veri, kişi görüntüsü yok).
