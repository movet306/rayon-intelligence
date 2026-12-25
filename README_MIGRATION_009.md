# Nebim V3 • ALIŞ ve SATIŞ yükleme kılavuzu

Bu işlem, Excel dışa aktarımından PostgreSQL'e tam faturalar yükler. Nebim'e bağlanmaz.
Ana veritabanı bağlantısını `RAYON_DATABASE_URL` ile sağlayın. İhale veritabanı ayrı çalışır.
Bağlantı değerlerini, çalışma kitaplarını ve yerel çıktıları Git'e eklemeyin.

## Kurulum ve yükseltme

Python 3.12 ve PostgreSQL 16 ile test edildi. Komutlar depo kökünden çalışır.

```powershell
python -m pip install -r requirements.txt
```

**Mevcut Operations kurulumu** için 009–026 serisinin, 016b ve 020b dahil, uygulanmış olduğunu doğrulayın.
Önce yedekteki bir kopyada deneyin. Eski yükleyiciyi durdurun. 035 mevcut veriyi kontrol eder, tabloları
kilitler ve yeni sütun ile indeksleri oluşturur. 036 raporları günceller. Aşağıdaki PowerShell komutları
`psql` ve oturumda tanımlı bağlantı değişkenini kullanır.

```powershell
if (-not $env:RAYON_DATABASE_URL) { throw "RAYON_DATABASE_URL eksik" }
psql -X -v ON_ERROR_STOP=1 -d "$env:RAYON_DATABASE_URL" -f migrations/035_nebim_lineage.sql
if ($LASTEXITCODE) { throw "035 başarısız" }
psql -X -v ON_ERROR_STOP=1 -d "$env:RAYON_DATABASE_URL" -f migrations/036_nebim_reporting.sql
if ($LASTEXITCODE) { throw "036 başarısız" }
python scripts/verify_nebim_load.py --database-only
```

Her dosyanın işlemi bağımsızdır. 035 bir kez uygulanır. 036 başarısız olursa sorun giderildikten
sonra yalnızca 036 tekrar çalıştırılır. Yeni sunucu ve yükleyici iki geçişi de gerektirir.
Geri alma için uygulama sürümüyle uyumlu veritabanı yedeğini kullanın.

**Boş bir Operations kurulumu** için yalnızca aşağıdaki betiği kullanın. Betik Operations
dosyalarını adlarıyla seçer. Aynı numaralı ihale dosyalarını çalıştırmaz. 009 mevcut tablo bulursa durur.

```powershell
if (-not $env:RAYON_DATABASE_URL) { throw "RAYON_DATABASE_URL eksik" }
psql -X -v ON_ERROR_STOP=1 -d "$env:RAYON_DATABASE_URL" -f scripts/setup_nebim.sql
```

## Aylık aktarım

```powershell
python scripts/classify_nebim_v3.py "data/alis-satis.xlsx"
if ($LASTEXITCODE) { throw "Kaynak hazırlığı başarısız" }
python scripts/etl_nebim_load.py
if ($LASTEXITCODE) { throw "Yükleme geri alındı" }
python scripts/verify_nebim_load.py
```

1. Çalışma kitabı `ALIŞ` ve `SATIŞ` sayfalarını ve `BRONZE_COL_MAP` içindeki 17 sütunu içermelidir.
   Kimlikleri Excel'de metin olarak saklayın. Önceden kaybedilmiş baştaki sıfırlar kurtarılamaz.
   Fatura tarihi ve TL tutarı zorunludur. Raporlama tutarı `net_tutar_y` alanıdır.
2. İlk betik `outputs/v3` altında aynı aktarım kimliğini taşıyan iki ham pickle üretir.
   Yalnızca kendi oluşturduğunuz güvenilir pickle dosyalarını kullanın. Temiz kopyalar ön izlemedir.
3. Yükleyici, aynı yön ve cari kimliğindeki belge numarasını tek fatura sayar. Numara yoksa aynı
   günün numarasız satırlarını birlikte değerlendirir. Kimlik, vergi numarasına ve bu yoksa kırpılmış
   unvana dayanır. Kimlik değişirse aynı belgenin tanınacağı garanti edilemez.
4. Karşılaştırma PostgreSQL veri tiplerine çevrilmiş 17 alanın tümünü ve satırların tekrar sayısını
   kullanır. Sıralama değişebilir. Tam eşleşen belgeler atlanır. Aynı belge içinde iki eş satır korunur.
   Yeni faturalar eklenir. Eksik veya değişen bir belge iki sayfanın yüklemesini de durdurur. Kaynaktan
   kaybolan kayıtlar otomatik silinmez. Bu yöntem canlı güncelleme veya iptal takibi sağlamaz.
5. Silver sınıflandırması Bronze'dan okunur. Kaynak sıra numarası sıfırdan başlar ve yalnızca sayfa
   ve yükleme kimliğiyle birlikte anlamlıdır. Tamamlanan yüklemede `dim_counterparty_mv` aynı işlem
   içinde yenilenir. Eşzamanlı yükleyiciler aynı işlem kilidini kullanır.
6. Doğrulama ham girdinin veritabanında yer aldığını, geçmiş kayıtların bire bir bağlantısını,
   sınıflandırmaları, cari özetleri ve net gelir aritmetiğini denetler. Hata durumunda sıfırdan farklı
   çıkış kodu döner. Doğrulama bağımsızdır ve daha önce tamamlanmış bir yüklemeyi geri almaz.

## Çakışmalar ve yeniden sınıflandırma

035, eksik eşleşme, kaynak değerlerinde fark veya birden fazla yüklemede görülen belge bulursa
veri silmeden durur. İlgili yüklemeleri kaynak ERP ile karşılaştırın. Eski yüklemeleri topluca silmek
geçerli fatura satırlarını kaybettirebilir. Örneğin alış tarafında şüpheli kayıtlar aşağıdaki sorguyla bulunur.

```sql
SELECT load_batch_id, count(*) AS lines, sum(net_tutar_y) AS amount_tl
FROM bronze_nebim_alis_raw
GROUP BY load_batch_id;
```

Kural değişiklikleri için önce mevcut raporların, SQL ve Python sürümlerinin yedeğini alın.
Aşağıdaki komut, saklanmış Bronze kayıtlarından Silver'ın türetilmiş alanlarını yerinde günceller.
Eski sınıflandırmaların ayrı bir arşivini oluşturmaz. Ham kayıtlar ve kaynak anahtarları korunur.

```powershell
python scripts/etl_nebim_load.py --reclassify
python scripts/verify_nebim_load.py --database-only
```

## Entegrasyon testleri

`TEST_DATABASE_URL` yalnızca geçici bir PostgreSQL veritabanına işaret etmelidir.
Her test ayrı bir şema açar ve sonunda kendi şemasını kaldırır.

```powershell
python -m unittest discover -s tests -p "test_nebim.py" -v
```
