Asıl kaynak İngilizce README'dir; bu çeviriyle çelişirse o geçerlidir: [README.md](../../README.md)

> **0.6.0 ile gelenler:** cevap doğrulama; bir yeni MCP aracı (toplam 22) ve bir yeni prompt.
> `gulliver verify-answer` (MCP `gulliver_verify_answer`, prompt `verified-answer`) bir sayının arkasındaki SQL'i
> alır ve sorgu hatasız çalışsa bile sayıyı yanlış yapan tuzakları gerçek veri üzerinde ölçer: satırları tekrarlayan
> (fan-out, chasm trap) ya da satır kaybettiren join'ler, `LEFT JOIN`'i inner join'e çeviren bir `WHERE`, NULL
> döndüren bir alt sorgu üzerinde `NOT IN`, grain başına birden fazla satır ve bilinen bir sayıdan ya da ikinci bir
> sorgudan farklı çıkan toplam (GA001-GA008). Her kontrol bütçe kapısından geçen ve yalnızca sayım döndüren bir
> sorgudur; sonuç bir makbuzla (receipt) kaydedilir. `fail`, o sayının sunulmaması gerektiği anlamına gelir.
> Ayrıntılar: [verify-answer rehberi](../../docs/features/verify-answer.md) (İngilizce).
>
> **0.5.0 ile gelenler:** beş yeni MCP aracı, toplam 21. `gulliver_explain` sorgu planını bulgular olarak okur
> (GX001-GX005) ve indeks önerir, `gulliver_profile` bir sütunda ne olduğunu gösterir, `gulliver_query` bir insanın
> `gulliver.toml` içine kaydettiği adlandırılmış sorguları çalıştırır, `gulliver_test` bir modeli CSV örnek
> satırlarıyla sınar, `gulliver_migration_lint` ise DDL'i çalışmadan önce denetler (GM001-GM012). Ayrıca:
> `diff --values` ve `--profile`, `inspect --search`, dbt kurulu olmadan dbt Jinja (ya da `--compiled`), `USING` ve
> `NATURAL JOIN` üzerinden lineage, `lineage --format openlineage|mermaid`, kontrolün kendi geçmişine göre anomali
> kontrolleri, dbt proje kuralları GP001-GP004 ve sonuç koruması için özel desenler ile `deny_columns`.
> Ayrıntılar: [değişiklik günlüğü](../../CHANGELOG.md) (İngilizce).

## Hızlı başlangıç (2 dakika, veri ambarı gerekmez)

Gulliver'ı ilk kez mi kullanıyorsun? Demo veritabanı üzerindeki [adım adım rehberle](../../docs/tutorial.md) başla (inspect → preflight → lint → fix → rehearse → run → receipt).

```bash
pip install gulliver-mcp
gulliver demo                       # 5 milyon olaylık gulliver_demo.duckdb dosyasını oluşturur
export GULLIVER_DSN=gulliver_demo.duckdb

gulliver inspect
gulliver preflight "select country, count(*) from events e join users u on e.user_id = u.user_id group by 1"
gulliver lint "select * from events e, users u"           # GV003: koşulsuz join -> engellendi
gulliver preflight "select * from read_csv('/etc/passwd')" # GS004: izin verilen klasörlerin dışında bir dosya -> engellendi
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id"
```

Sonuncusu, ajanların en sık yaptığı hatadır: benzersiz olmayan bir anahtar üzerinden tablonun kendisiyle birleştirilmesi
(self-join). Prova, sorguyu çalıştırmadan önce tam sonucu tahmin eder (5 milyon satırlık bir tablodan yaklaşık 255 milyon
satır) ve sorgunun satırları katladığını haber verir.

```
| Sample | Runtime  | Output rows |
|--------|----------|-------------|
| 1%     | 0.4955s  | 2,538,840   |
| 3%     | 1.2153s  | 7,625,948   |
| 10%    | 4.0825s  | 25,531,916  |

Prediction for 100%: output rows 256,655,285 (range 179,658,700 - 384,982,928), confidence high
Warning: the query multiplies rows: about 256,655,285 output rows from at most 5,000,000 input rows per table (51x)
```

Gerçek tam çalıştırma 254,966,150 satır döndürür.

Makinenin okuyabileceği çıktı için her komuta `--json` ekle. Çıkış kodları: `0` tamam, `1` hata, `2` engellendi,
`3` prova ya da onay gerekiyor, `4` bir kontrol başarısız oldu (bir veri kontrolü ya da `verify-answer`'ın
ölçtüğü bir tuzak); bu sayede CI kontrolü olarak da kullanılabilir.

## MCP sunucusunu kurma

Gulliver bir MCP sunucusudur (stdio ya da Streamable HTTP); [PyPI](https://pypi.org/project/gulliver-mcp/) ve
[npm](https://www.npmjs.com/package/gulliver-mcp) üzerinde yayınlanır. [uv](https://docs.astral.sh/uv/) ile ya da
npx ile çalıştır (npx de arka planda uv kullanır):

```bash
uvx gulliver-mcp --dsn path/to/warehouse.duckdb
npx -y gulliver-mcp --dsn path/to/warehouse.duckdb
```

`--dsn` ile bir veritabanı göster ya da `--config` ile bağlantıları ve bütçeleri içeren bir
[`gulliver.toml`](../../README.md#configuration) dosyası ver. Henüz veri ambarın yok mu? `gulliver demo` çalıştır ve
`gulliver_demo.duckdb` dosyasını kullan.

### Claude Code

```bash
claude mcp add gulliver -- uvx gulliver-mcp --dsn /abs/path/data.duckdb
```

Ya da eklenti olarak kur; bu, MCP sunucusunu ve prova akışını anlatan bir skill'i birlikte ekler:

```
/plugin marketplace add laaielichter/gulliver
/plugin install gulliver@gulliver
```
