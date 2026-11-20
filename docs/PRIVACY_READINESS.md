# KVKK hazırlık değerlendirmesi (teknik taslak)

> **Bu belge hukuki görüş değildir ve hukuki onay verilmemiştir.** Veri sorumlusu (işveren), KVKK uyum sorumlusu /
> hukuk birimi ve İSG uzmanı tarafından incelenip onaylanmadan sistem gerçek çalışanların bulunduğu sahada
> kullanılmamalıdır. Durum: **NO-GO (hukuki inceleme bekleniyor)**.
> Referans: KVKK, "İş yerlerinde güvenlik kamerası sistemi kullanımında dikkat edilecek hususlar" kamuoyu duyurusu —
> https://www.kvkk.gov.tr/Icerik/8770/

## Amaç ve kapsam sınırı

Amaç: şantiyede baret/yelek eksikliğini **iş sağlığı ve güvenliği** amacıyla yetkili kişiye bildirmek ve insan
incelemesine sunmak. Kapsam dışı (sistemde YOK ve eklenmemeli): yüz tanıma, kişi kimliklendirme, personel puanlama,
otomatik disiplin/yaptırım, performans takibi, ses kaydı, işyeri dışı izleme.

## Kişisel veri envanteri

| Veri | Kişisel veri mi | Nerede | Saklama (bugün) | Erişim |
|---|---|---|---|---|
| Canlı video kareleri | Evet (görüntü) | RAM, ağ (WS/MJPEG) | yalnız son kare, kalıcı değil | supervisor+, kapsamlı |
| İhlal snapshot'ları | Evet (görüntü) | `data/snapshots`, yedekler | **süresiz** — imha aracı hazır (FAZ 03), süre tanımlanınca N gün; yedekler ayrı | supervisor+, kapsamlı |
| İz ID (ByteTrack) | Dolaylı (run içinde takma ad) | DB | süresiz | viewer+ |
| Eksik ekipman, zaman, kamera | Dolaylı (görüntüyle birleşince) | DB | süresiz | viewer+ |
| Kişi (iz) raporu | Dolaylı | DB | süresiz | viewer+ |
| Kullanıcı hesabı | Evet (çalışan/yetkili) | `app_users` | hesap süresince | admin |
| Denetim kaydı (kullanıcı, IP, olay) | Evet | `audit_log` | süresiz | admin |
| İnsan inceleme kararı, inceleyen, zaman | Evet (inceleyen çalışan) | `incident_reviews`, `incident_review_history` | süresiz, yalnız ekleme (geçmiş düzeltilemez) | sonuç ve zaman viewer+; inceleyen ve gerekçe supervisor+, kapsamlı |
| İnceleme gerekçesi (serbest metin, ≤ 500 karakter) | Olabilir (yazan kişiye bağlı) | aynı tablolar | süresiz, düzeltilemez | supervisor+, kapsamlı |

Biyometrik işleme yapılmaz (yüz şablonu çıkarılmaz). Görüntüler yine de kişisel veridir.

## Değerlendirilmesi gerekenler (veri sorumlusu)

1. **Hukuki dayanak** (KVKK md. 5): olası dayanaklar (ör. 6331 sayılı İSG Kanunu kapsamındaki yükümlülükler, meşru
   menfaat) hukuk birimince belirlenmeli; açık rıza işveren-çalışan ilişkisinde tek dayanak olarak uygun olmayabilir.
2. **Aydınlatma** (md. 10): kamera konumları, amaç, saklama süresi, erişen roller, haklar ve başvuru kanalı; sahada
   görünür levha ve yazılı bildirim. Teknik taslak (FAZ 03): [AYDINLATMA_METNI_TASLAK.md](legal/AYDINLATMA_METNI_TASLAK.md)
   — hukuk birimi onaylamadan kullanılmaz.
3. **Ölçülülük**: kamera açıları yalnız çalışma alanı; dinlenme/soyunma/WC alanları kesinlikle kapsam dışı.
4. **Saklama ve imha**: görüntü imhası için araç hazır (FAZ 03, `maintenance.retention`; [DATABASE.md](DATABASE.md)
   "Görüntü imhası"): süre `SNAPSHOT_RETENTION_DAYS` ile verilir, elle imha onay adedi ister, otomatik mod ayrıca
   açılır, her imha `audit_log`'a imha kaydı (`retention_purge`) olarak yazılır. **Süre henüz tanımlanmadı; bugün
   hiçbir görüntü silinmiyor.** Karar gerekenler: görüntü süresi N gün (ör. 30), olay kayıtları ve inceleme
   gerekçeleri için M ay, yedek saklama süresi (≤ N), imha kayıtlarının saklama süresi ve periyodik imha sıklığı
   (KVKK Kişisel Verilerin Silinmesi Yönetmeliği). Olay kaydı ve gerekçe imhası için araç yok.
5. **VERBİS** kaydı ve kişisel veri işleme envanterine eklenmesi.
6. **İlgili kişi hakları** (md. 11): başvuru alma, görüntü erişim talebi süreci (başka kişilerin maskelenmesi gerekir —
   araç yok).
7. **Yurt dışı aktarım**: sistem yerel çalışır; bulut yedek kullanılırsa ayrıca değerlendirilmeli.
8. **Veri güvenliği** (md. 12): aşağıdaki teknik tedbirler + idari tedbirler (yetki matrisi onayı, eğitim, gizlilik
   taahhüdü).

## Teknik tedbirler (uygulandı, FAZ 6)

Rol bazlı erişim (viewer görüntü/canlı yayın göremez), kamera kapsamı, oturum süresi, parola özeti, denetim kaydı,
localhost varsayılanı, TLS tasarımı, en az yetkili DB rolü, gizli bilgi maskeleme, çıkışta tarayıcıdaki verinin
temizlenmesi.

**Eksik:** yedek şifrelemesi, otomatik saklama/imha, görüntüde üçüncü kişi maskeleme, denetim kaydı saklama süresi,
denetim kaydının kurcalanmaya dayanıklı (WORM) saklanması.

## Rol matrisi (önerilen sahiplik)

| Rol | Kim | Görür |
|---|---|---|
| viewer | yönetim, raporlama | istatistik, ihlal listesi (görüntüsüz) |
| supervisor | İSG uzmanı / saha güvenlik sorumlusu | + canlı yayın, ihlal görüntüleri (yalnız atanan kameralar) |
| admin | BT/sistem yöneticisi (az sayıda) | + kullanıcı yönetimi, denetim kaydı |

## İnsan inceleme akışı (önerilen)

Uyarı → supervisor görüntüyü inceler → gerçek ihlalse **yerinde, sözlü İSG müdahalesi** (eğitim/uyarı) → yanlış alarmsa
not edilir. FAZ 02-C: karar arayüzde verilir (İhlal detayı → "İnsan incelemesi": ihlal doğrulandı / yanlış alarm / karar
verilemedi). Gerekçe alanının altında kişisel veri yazılmaması uyarısı gösterilir; gerekçe ve karar geçmişi silinmez ve
düzeltilmez, bu yüzden saklama süresi kararı (madde 4) bu tabloları da kapsamalıdır. "Etiketleme adayı" işareti
görüntüyü eğitim verisine dönüştürmez; aktarım için ayrı onay ve süreç tanımlanmadı. Sistem çıktısı tek başına disiplin işlemine dayanak yapılmaz; model hatalı olabilir (FAZ 8 ölçümü
yapılmadı). Kamera/sistem arızasında mevcut İSG prosedürü aynen geçerlidir.
