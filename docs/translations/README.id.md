Versi asli — README berbahasa Inggris (sumber kebenaran): https://github.com/laaielichter/Gulliver/blob/main/README.md

> **Baru di 0.6.0:** verifikasi jawaban, satu tool MCP baru (total 22) dan satu prompt baru.
> `gulliver verify-answer` (MCP `gulliver_verify_answer`, prompt `verified-answer`) mengambil SQL di balik sebuah
> angka dan mengukur di data yang sebenarnya jebakan yang membuat angka itu salah walaupun query tetap berjalan:
> join yang mengulang baris (fan-out, chasm trap) atau membuang baris, `WHERE` yang mengubah `LEFT JOIN` menjadi
> inner join, `NOT IN` atas NULL, lebih dari satu baris per grain, dan total yang berbeda dari angka yang diketahui
> atau dari query kedua (GA001-GA008). Setiap pemeriksaan adalah query yang melewati budget gate dan hanya
> mengembalikan jumlah baris, dan hasilnya disertai receipt. `fail` berarti angka itu jangan disajikan.
> Panduan: [verify-answer](../../docs/features/verify-answer.md) (bahasa Inggris).
>
> **Di 0.5.0:** lima tool MCP baru, total 21. `gulliver_explain` membaca query plan sebagai temuan
> (GX001-GX005) dan mengusulkan index, `gulliver_profile` menunjukkan isi sebuah kolom, `gulliver_query` menjalankan
> query bernama yang disimpan manusia di `gulliver.toml`, `gulliver_test` menguji model dengan baris fixture CSV,
> dan `gulliver_migration_lint` memeriksa DDL sebelum dijalankan (GM001-GM012). Juga: `diff --values` dan
> `--profile`, `inspect --search`, dbt Jinja tanpa dbt (atau `--compiled`), lineage lewat `USING` dan
> `NATURAL JOIN`, `lineage --format openlineage|mermaid`, pemeriksaan anomali terhadap riwayat check itu sendiri,
> aturan proyek dbt GP001-GP004, serta pola kustom dan `deny_columns` untuk result guard.
> Selengkapnya: [changelog](../../CHANGELOG.md) (bahasa Inggris).


## Mulai cepat (2 menit, tanpa warehouse)

Baru mengenal Gulliver? Mulai dengan [tutorial langkah demi langkah](../../docs/tutorial.md) di database demo (inspect → preflight → lint → fix → rehearse → run → receipt).

```bash
pip install gulliver-mcp
gulliver demo                       # membuat gulliver_demo.duckdb dengan 5M events
export GULLIVER_DSN=gulliver_demo.duckdb

gulliver inspect
gulliver preflight "select country, count(*) from events e join users u on e.user_id = u.user_id group by 1"
gulliver lint "select * from events e, users u"           # GV003: join tanpa kondisi -> diblokir
gulliver preflight "select * from read_csv('/etc/passwd')" # GS004: file di luar folder yang diizinkan -> diblokir
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id"
```

Perintah terakhir adalah kesalahan klasik agen: self-join pada key yang tidak unik. Rehearsal memprediksi hasil
penuh (sekitar 255 juta baris dari tabel berisi 5 juta baris) dan memperingatkan bahwa query melipatgandakan baris, sebelum Anda menjalankannya.

```
| Sample | Runtime  | Output rows |
|--------|----------|-------------|
| 1%     | 0.4955s  | 2,538,840   |
| 3%     | 1.2153s  | 7,625,948   |
| 10%    | 4.0825s  | 25,531,916  |

Prediction for 100%: output rows 256,655,285 (range 179,658,700 - 384,982,928), confidence high
Warning: the query multiplies rows: about 256,655,285 output rows from at most 5,000,000 input rows per table (51x)
```

Eksekusi penuh yang sebenarnya mengembalikan 254,966,150 baris.

Tambahkan `--json` ke perintah apa pun untuk output yang bisa dibaca mesin. Kode exit: `0` berhasil, `1` error,
`2` diblokir, `3` perlu rehearsal atau approval, `4` sebuah pemeriksaan gagal (pemeriksaan data, atau jebakan
yang diukur `verify-answer`), jadi bisa juga dipakai sebagai CI check.

## Memasang MCP server

Gulliver adalah MCP server (stdio atau Streamable HTTP), diterbitkan di [PyPI](https://pypi.org/project/gulliver-mcp/)
dan [npm](https://www.npmjs.com/package/gulliver-mcp/). Jalankan dengan [uv](https://docs.astral.sh/uv/), atau lewat npx
(yang memakai uv di balik layar):

```bash
uvx gulliver-mcp --dsn path/to/warehouse.duckdb
npx -y gulliver-mcp --dsn path/to/warehouse.duckdb
```

Arahkan ke database dengan `--dsn`, atau ke [`gulliver.toml`](../../README.md#configuration) yang berisi connections dan budgets
(`--config`). Belum punya warehouse? Jalankan `gulliver demo` dan pakai `gulliver_demo.duckdb`.

### Claude Code

```bash
claude mcp add gulliver -- uvx gulliver-mcp --dsn /abs/path/data.duckdb
```

Atau pasang sebagai plugin, yang menambahkan MCP server beserta skill berisi alur rehearsal:

```
/plugin marketplace add laaielichter/gulliver
/plugin install gulliver@gulliver
```
