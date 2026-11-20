# Aydınlatma metni — TEKNİK TASLAK (hukuki onay YOK)

> **Bu metin hukuki görüş değildir ve bu hâliyle kullanılamaz.** Amacı, veri sorumlusunun hukuk birimine sistemin
> gerçekte ne yaptığını doğru anlatan bir başlangıç vermektir. `[KÖŞELİ PARANTEZ]` alanlarını veri sorumlusu doldurur;
> hukuki sebep, saklama süreleri ve aktarım bilgileri hukuk biriminin kararıdır. Bkz. [PRIVACY_READINESS.md](../PRIVACY_READINESS.md).
> Referans: KVKK md. 10, Aydınlatma Yükümlülüğünün Yerine Getirilmesinde Uyulacak Usul ve Esaslar Hakkında Tebliğ,
> KVKK "İş yerlerinde güvenlik kamerası sistemi kullanımında dikkat edilecek hususlar" duyurusu.

## 1. Saha levhası (kamera alanlarının girişinde, okunaklı)

> **Bu alanda iş güvenliği amacıyla kamera ile izleme yapılmaktadır.**
> Kameralar baret ve yelek kullanımını tespit etmek için kullanılır; yüz tanıma ve kişi kimliklendirme yapılmaz.
> Eksiklik tespit edildiğinde görüntü yetkili iş güvenliği personeline gösterilir ve [N] gün sonra silinir.
> Veri sorumlusu: [ŞİRKET UNVANI]. Ayrıntılı bilgi ve başvuru: [BAŞVURU KANALI / QR].

## 2. Ayrıntılı aydınlatma metni

**Veri sorumlusu:** [ŞİRKET UNVANI, ADRES, MERSİS NO, VERBİS KAYDI]

**İşlenen kişisel veriler**
- Kamera görüntüsü: canlı yayın (kalıcı olarak kaydedilmez) ve kişisel koruyucu donanım eksikliği tespit edilen anın
  tek kare görüntüsü.
- Eksikliğe ilişkin kayıt: kamera, tarih-saat, eksik ekipman türü (baret/yelek), ihlalin başlangıç ve bitişi.
- Sistemin geçici takip numarası: yalnız aynı kayıt içinde aynı kişiyi izlemek için kullanılan, kimlikle
  ilişkilendirilmeyen sayı.
- Yetkili personelin inceleme kararı (doğrulandı / yanlış alarm / karar verilemedi), inceleyenin kullanıcı adı ve
  gerekçesi.
- Sistem kullanıcılarının hesap ve erişim kayıtları (kullanıcı adı, rol, IP adresi, işlem zamanı).

**Yapılmayanlar:** yüz tanıma, biyometrik şablon çıkarma, kişi kimliklendirme, performans veya verimlilik puanlama,
ses kaydı, dinlenme/soyunma/tuvalet alanlarının izlenmesi. Sistem çıktısı tek başına disiplin işlemine dayanak
yapılmaz; her uyarı yetkili bir kişi tarafından incelenir.

**Amaç:** iş sağlığı ve güvenliği tedbirlerinin uygulanması, kişisel koruyucu donanım eksikliğinin yerinde
giderilmesi ve iş kazalarının önlenmesi. [Hukuk birimi tarafından teyit edilecek.]

**Hukuki sebep:** [Hukuk birimi belirleyecek; ör. 6331 sayılı İş Sağlığı ve Güvenliği Kanunu kapsamındaki
yükümlülükler (KVKK md. 5/2-ç), meşru menfaat (md. 5/2-f). İşveren-çalışan ilişkisinde açık rıza tek dayanak olarak
uygun olmayabilir.]

**Toplama yöntemi:** sabit kameralar ve otomatik görüntü işleme; veriler [ŞANTİYE/İŞ YERİ] içindeki sunucuda işlenir.

**Saklama süreleri**
- Eksiklik anı görüntüsü: [N] gün; süre dolunca otomatik olarak imha edilir ve imha kaydı tutulur.
- Eksiklik kayıtları ve inceleme kararları: [M ay/yıl].
- Yedekler: [süre ≤ N gün veya ayrı karar].
- Erişim ve denetim kayıtları: [süre].

**Kimler erişebilir:** canlı yayın ve görüntüler yalnız yetkili iş güvenliği personeline, atandıkları kameralar
için açıktır. Yönetim raporları görüntü içermez. Sistem yöneticisi kullanıcı hesaplarını ve denetim kayıtlarını
yönetir. [Rol listesi ve kişi sayıları veri sorumlusunca onaylanacak.]

**Aktarım:** [Veriler yurt içinde ve yurt dışında üçüncü kişilere aktarılmaz / aktarılıyorsa alıcı grupları ve
dayanak.] Sistem bulut hizmeti kullanmaz; yedekler [YEDEK YERİ].

**Haklarınız (KVKK md. 11):** kişisel verinizin işlenip işlenmediğini öğrenme, bilgi talep etme, amacını öğrenme,
aktarıldığı kişileri bilme, düzeltme, silme veya yok edilmesini isteme, bunların aktarılan kişilere bildirilmesini
isteme, otomatik analiz sonucu aleyhinize çıkan sonuca itiraz etme ve zararın giderilmesini talep etme.
Görüntü erişim taleplerinde diğer kişilerin görüntüleri [maskelenir / maskeleme süreci tanımlanacak].

**Başvuru:** [ADRES / KEP / E-POSTA]; Veri Sorumlusuna Başvuru Usul ve Esasları Hakkında Tebliğ'e göre en geç 30 gün
içinde yanıtlanır.

## 3. Teknik eşleştirme (hukuk birimi için; metne girmez)

| Metindeki ifade | Sistemde karşılığı |
|---|---|
| Canlı yayın kalıcı kaydedilmez | Dashboard RAM'de yalnız son kareyi tutar; video dosyası yazılmaz |
| Eksiklik anı görüntüsü | `data/snapshots/alert_<uuid>.jpg`, ihlal başlangıcında tek kare |
| [N] gün sonra otomatik imha | `SNAPSHOT_RETENTION_DAYS` + `RETENTION_AUTO=1` + günlük zamanlayıcı; imha kaydı `audit_log` `retention_purge` ([DATABASE.md](../DATABASE.md) "Görüntü imhası") |
| Yalnız yetkili personel, atandığı kameralar | `supervisor` rolü + kamera kapsamı; `viewer` görüntü görmez |
| Geçici takip numarası | ByteTrack iz no; run (kayıt) içinde geçerli, kimlik değil |
| Yüz tanıma yok | Model kişi ve koruyucu donanım sınıflarını (baret, yelek; model eldiven de algılıyor) bulur; yüz şablonu çıkarılmaz, kimlik eşleştirmesi yoktur |
| Henüz yok | Olay kaydı ve inceleme gerekçesi imhası, görüntü maskeleme aracı, yedek rotasyonu |
