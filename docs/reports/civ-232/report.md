# CIV-232 — İdare faaliyet raporu III.B.3

## Kullanım

1. Strateji hesabıyla idare raporunda III.B.3 bölümünü açın. Performans Değerlendirme XLSX dosyasını, Amaç ve Hedefler ile Göstergelerden Sorumlu Birimler DOCX belgelerini seçin. Excel formüllerinin güncel sonuçlarını kaydetmiş olun.
2. **Tabloları oluştur** düğmesiyle taslağı kaydedin. Üç kaynağın SHA-256 değerlerini, hedef ve gösterge sayısını, benzer ad eşleşmelerini ve hesaplanamayan satırları kontrol edin.
3. Her hedefi açarak görüşünüzü yazın. **Hedef değerlendirmelerini kaydet** düğmesiyle tüm görüşleri kaydedin. Genel bölüm durumunu Hazır seçip bölümü kaydedin. Yeni kaynak yüklemek yeni bir taslak açar. Eski değerlendirmeler geçmişte kalır.
4. Word veya PDF çıktısını kontrol edin. Onaylı birim sürümü değişirse taslakta gerçekleşmeler güncellenir. Dondurulan idare sürümü kendi kaynaklarını ve gerçekleşmelerini korur.

## Hesap ve kaynaklar

Hedef kimliği STRATEJİK HEDEF KODU sütunundan gelir. Gösterge kodu müdürlükler arasında tekrar edebilir. Amaç metni Word belgesinden alınır. SH10, SH24 ve SH45 sırasıyla S.A.2, S.A.5 ve S.A.7 ile ilişkilidir.

Program üyeliği için müdürlük içindeki normalleştirilmiş ad karşılaştırılır. Tam eşleşme önceliklidir. Yakın adlarda SequenceMatcher oranı en az 0,80 ise ve ilk 10 karakter aynıysa kalan farkın beşte biri puana eklenir. Kabul sınırı 0,85’tir. Aynı göstergeye ait birden çok program kaydı katkıyı çoğaltmaz. III.B.3 içe aktarımı PP kartı veya gerçekleşme yazmaz.

Son onaylı birim sürümünde doğrulanmış tek bir değer ve yön varsa Civensa kullanılır. Çelişen kartlar uyarı üretir. Alternatif kaynak gerçekleşen toplamı sütunudur. Excel’de yüzde biçimiyle saklanan kesirler yüzde puana çevrilir. CIV-229 durum sınıflandırması tam oranı kullanır. Ağırlıklandırma öncesinde oran %100 ile sınırlanır. Toplam en son yuvarlanır.

## 25.12.2026 örneği

Yerel, atılabilir PostgreSQL üzerinde gerçek kaynaklarla yükleme ve Word/PDF indirme doğrulandı. Kaynak belgeler ve belediyeye ait gösterge değerleri depoya eklenmedi.

- 7 amaç, 49 hedef, 227 gösterge. 177 göstergenin program bağlantısı var. Kalan 50 gösterge yalnız plan tablosunda.
- Word belgesinde 49 hedef tablosu var. Bağımsız hesap 45 hedefte aynı sonucu verdi. SH13 için 58–60. satırlarda hedef boş. SH21, SH23 ve SH34 için sırasıyla 97, 109 ve 166. satırlarda hedef sıfır. Bu dört hedefte sonuç tanımsız.
- ANALİZ!K3:K34 hücrelerinde müdürlük bazında metin sınıfı bulunuyor. K formülleri, H sütununu eşiklere göre sınıflandırıyor. H sütunu, aynı müdürlükteki veriler!V değerlerinin toplamını M sütunundaki gösterge sayısına bölüyor. Bu işlem 32 müdürlükte de doğrulandı. V sütununda sabitler ve sınıf puanı × etki formülleri birlikte kullanılmış. Hedef düzeyinde karşılaştırma için veriler!M, R ve J üzerinden hesap tekrarlandı.
