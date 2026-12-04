ఇంగ్లీషు README యే అసలు మూలం; ఈ అనువాదంతో ఏదైనా విభేదం ఉంటే ఇంగ్లీషుదే వర్తిస్తుంది: [README.md](../../README.md)

> **0.6.0లో కొత్తవి:** జవాబు ధృవీకరణ, ఒక కొత్త MCP టూల్ (మొత్తం 22) మరియు ఒక కొత్త ప్రాంప్ట్.
> `gulliver verify-answer` (MCP `gulliver_verify_answer`, ప్రాంప్ట్ `verified-answer`) ఒక సంఖ్య వెనుక ఉన్న SQLను
> తీసుకుని, క్వెరీ నడుస్తున్నా ఆ సంఖ్యను తప్పు చేసే ఉచ్చులను అసలు డేటాపై కొలుస్తుంది: వరుసలను పునరావృతం
> చేసే (fan-out, chasm trap) లేదా వరుసలను వదిలేసే జాయిన్‌లు, `LEFT JOIN`ను inner joinగా మార్చే `WHERE`,
> NULLపై `NOT IN`, grainకు ఒకటి కంటే ఎక్కువ వరుసలు, మరియు తెలిసిన సంఖ్య నుండి లేదా రెండో క్వెరీ నుండి
> భిన్నంగా వచ్చే మొత్తం (GA001-GA008). ప్రతి తనిఖీ బడ్జెట్ గేట్ దాటిన, కేవలం లెక్కలు మాత్రమే తిరిగి ఇచ్చే
> క్వెరీ; ఫలితానికి ఒక రసీదు (receipt) ఉంటుంది. `fail` అంటే ఆ సంఖ్యను చూపించకూడదు.
> వివరాలు: [verify-answer గైడ్](../../docs/features/verify-answer.md) (ఇంగ్లీషులో).
>
> **0.5.0లో:** ఐదు కొత్త MCP టూళ్లు, మొత్తం 21. `gulliver_explain` క్వెరీ ప్లాన్‌ను ఫలితాలుగా చదివి
> (GX001-GX005) ఇండెక్స్‌లను సూచిస్తుంది, `gulliver_profile` ఒక కాలమ్‌లో ఏముందో చూపిస్తుంది, `gulliver_query`
> ఒక వ్యక్తి `gulliver.toml`లో సేవ్ చేసిన పేరున్న క్వెరీలను నడుపుతుంది, `gulliver_test` ఒక మోడల్‌ను CSV నమూనా
> వరుసలపై యూనిట్-టెస్ట్ చేస్తుంది, మరియు `gulliver_migration_lint` DDL నడవకముందే దాన్ని తనిఖీ చేస్తుంది
> (GM001-GM012). అలాగే: `diff --values` మరియు `--profile`, `inspect --search`, dbt లేకుండా dbt Jinja
> రెండరింగ్ (లేదా `--compiled`), `USING` మరియు `NATURAL JOIN` ద్వారా lineage,
> `lineage --format openlineage|mermaid`, తనిఖీ యొక్క సొంత చరిత్రపై అసాధారణత (anomaly) తనిఖీలు, dbt
> ప్రాజెక్ట్ నియమాలు GP001-GP004 మరియు `impact` మరియు `review`లలో exposures, మరియు result guard కోసం
> కస్టమ్ నమూనాలు మరియు `deny_columns`. సరిచేసినవి: పొడవైన సెల్‌లు మరియు విస్తృత SELECTలపై result guard
> మరియు lint వేగంగా పనిచేస్తాయి, SQL ఇకపై DuckDB ద్వారా `gulliver.toml` లేదా రహస్య ఫైళ్లను చదవలేదు,
> కోట్స్ అవసరమయ్యే టేబుల్ పేర్లు పనిచేస్తాయి, loopback కాని హోస్ట్‌పై HTTPకి టోకెన్ అవసరం, MCP టూళ్లు
> తెలియని ఆర్గ్యుమెంట్లను తిరస్కరిస్తాయి, మరియు ఒక కాల్‌ను రద్దు చేస్తే DuckDB క్వెరీ ఆగిపోతుంది.
> చూడండి: [changelog](../../CHANGELOG.md) (ఇంగ్లీషులో).

## త్వరిత ప్రారంభం (2 నిమిషాలు, వేర్‌హౌస్ అవసరం లేదు)

Gulliverకు కొత్తవారా? డెమో డేటాబేస్‌పై [దశలవారీ ట్యుటోరియల్](../../docs/tutorial.md)తో ప్రారంభించండి (inspect → preflight → lint → fix → rehearse → run → receipt).

```bash
pip install gulliver-mcp
gulliver demo                       # 5M ఈవెంట్లతో gulliver_demo.duckdb ఫైల్‌ను సృష్టిస్తుంది
export GULLIVER_DSN=gulliver_demo.duckdb

gulliver inspect
gulliver preflight "select country, count(*) from events e join users u on e.user_id = u.user_id group by 1"
gulliver lint "select * from events e, users u"           # GV003: షరతు లేని join -> నిరోధించబడింది
gulliver preflight "select * from read_csv('/etc/passwd')" # GS004: అనుమతించిన ఫోల్డర్ల వెలుపల ఉన్న ఫైల్ -> నిరోధించబడింది
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id"
```

చివరిది ఏజెంట్లు చేసే సాధారణ పొరపాటు: ప్రత్యేకం కాని (non-unique) కీపై self-join. మీరు దాన్ని
నడపకముందే, రిహార్సల్ పూర్తి ఫలితాన్ని అంచనా వేస్తుంది (5 మిలియన్ వరుసల టేబుల్ నుండి సుమారు 255 మిలియన్
వరుసలు) మరియు క్వెరీ వరుసలను గుణిస్తుందని హెచ్చరిస్తుంది.

```
| Sample | Runtime  | Output rows |
|--------|----------|-------------|
| 1%     | 0.4955s  | 2,538,840   |
| 3%     | 1.2153s  | 7,625,948   |
| 10%    | 4.0825s  | 25,531,916  |

Prediction for 100%: output rows 256,655,285 (range 179,658,700 - 384,982,928), confidence high
Warning: the query multiplies rows: about 256,655,285 output rows from at most 5,000,000 input rows per table (51x)
```

అసలు పూర్తి రన్ 254,966,150 వరుసలను తిరిగి ఇస్తుంది.

మెషిన్ చదవగలిగే అవుట్‌పుట్ కోసం ఏ కమాండ్‌కైనా `--json` జోడించండి. నిష్క్రమణ కోడ్‌లు (exit codes): `0` సరే,
`1` లోపం, `2` నిరోధించబడింది, `3` రిహార్సల్ లేదా ఆమోదం అవసరం, `4` ఒక తనిఖీ విఫలమైంది (డేటా తనిఖీ,
లేదా `verify-answer` కొలిచిన ఒక ఉచ్చు); కాబట్టి ఇది CI తనిఖీగా కూడా పనిచేస్తుంది.

## MCP సర్వర్‌ను ఇన్‌స్టాల్ చేయండి

Gulliver ఒక MCP సర్వర్ (stdio లేదా Streamable HTTP); ఇది [PyPI](https://pypi.org/project/gulliver-mcp/) మరియు
[npm](https://www.npmjs.com/package/gulliver-mcp)లలో ప్రచురించబడింది. దీన్ని [uv](https://docs.astral.sh/uv/)తో,
లేదా npx ద్వారా నడపండి (npx లోపల uvనే ఉపయోగిస్తుంది):

```bash
uvx gulliver-mcp --dsn path/to/warehouse.duckdb
npx -y gulliver-mcp --dsn path/to/warehouse.duckdb
```

`--dsn`తో ఒక డేటాబేస్‌ను చూపించండి, లేదా కనెక్షన్‌లు మరియు బడ్జెట్‌లు ఉన్న
[`gulliver.toml`](../../README.md#configuration)ను `--config`తో ఇవ్వండి. ఇంకా వేర్‌హౌస్ లేదా? `gulliver demo`
నడిపి `gulliver_demo.duckdb`ను ఉపయోగించండి.

### Claude Code

```bash
claude mcp add gulliver -- uvx gulliver-mcp --dsn /abs/path/data.duckdb
```

లేదా దీన్ని ప్లగిన్‌గా ఇన్‌స్టాల్ చేయండి; అది MCP సర్వర్‌ను మరియు రిహార్సల్ వర్క్‌ఫ్లో ఉన్న ఒక skillను జోడిస్తుంది:

```
/plugin marketplace add laaielichter/gulliver
/plugin install gulliver@gulliver
```
