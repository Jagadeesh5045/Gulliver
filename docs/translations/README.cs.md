Rozhodující je [anglické README](../../README.md).

## Rychlý start (2 minuty, bez datového skladu)

Používáte Gulliver poprvé? Vyzkoušejte si [návod krok za krokem](../../docs/tutorial.md) na ukázkové databázi (inspect → preflight → lint → fix → rehearse → run → receipt).

```bash
pip install gulliver-mcp
gulliver demo                       # vytvoří gulliver_demo.duckdb s 5 miliony událostí
export GULLIVER_DSN=gulliver_demo.duckdb

gulliver inspect
gulliver preflight "select country, count(*) from events e join users u on e.user_id = u.user_id group by 1"
gulliver lint "select * from events e, users u"           # GV003: spojení bez podmínky -> zablokováno
gulliver preflight "select * from read_csv('/etc/passwd')" # GS004: soubor mimo povolené složky -> zablokováno
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id"
```

Poslední příkaz ukazuje typickou chybu agenta: spojí tabulku se sebou přes klíč, jehož hodnoty se opakují. Zkušební běh odhadne počet řádků v úplném výsledku (zhruba 255 milionů z tabulky s 5 miliony řádků) a před spuštěním vás upozorní, že dotaz násobí řádky.

Výstup níže je ukázkový; časy a zobrazené sloupce se mohou lišit.

```
| Sample | Runtime  | Output rows |
|--------|----------|-------------|
| 1%     | 0.4955s  | 2,538,840   |
| 3%     | 1.2153s  | 7,625,948   |
| 10%    | 4.0825s  | 25,531,916  |

Prediction for 100%: output rows 256,655,285 (range 179,658,700 - 384,982,928), confidence high
Warning: the query multiplies rows: about 256,655,285 output rows from at most 5,000,000 input rows per table (51x)
```

Při úplném spuštění dotaz skutečně vrátí 254 966 150 řádků.

K libovolnému příkazu přidejte `--json`, pokud potřebujete strojově čitelný výstup. Návratové kódy: `0` úspěch, `1` chyba, `2` zablokováno, `3` je potřeba zkušební běh nebo schválení, `4` kontrola neprošla (ať už jde o kontrolu dat, nebo o problém, který odhalil příkaz `verify-answer`). Díky tomu lze příkazy použít i jako kontrolu v CI.

## Instalace serveru MCP

Gulliver je server MCP (stdio nebo Streamable HTTP) dostupný na [PyPI](https://pypi.org/project/gulliver-mcp/) a [npm](https://www.npmjs.com/package/gulliver-mcp). Spustíte ho pomocí [uv](https://docs.astral.sh/uv/) nebo přes npx (ten na pozadí používá uv):

```bash
uvx gulliver-mcp --dsn path/to/warehouse.duckdb
npx -y gulliver-mcp --dsn path/to/warehouse.duckdb
```

Databázi určíte volbou `--dsn`. Pokud máte připojení a rozpočty v souboru [`gulliver.toml`](../../README.md#configuration), použijte `--config`. Nemáte vlastní datový sklad? Spusťte `gulliver demo` a použijte `gulliver_demo.duckdb`.

### Claude Code

```bash
claude mcp add gulliver -- uvx gulliver-mcp --dsn /abs/path/data.duckdb
```

Gulliver můžete také nainstalovat jako plugin. Ten přidá server MCP i dovednost s postupem pro zkušební běh:

```
/plugin marketplace add laaielichter/gulliver
/plugin install gulliver@gulliver
```
