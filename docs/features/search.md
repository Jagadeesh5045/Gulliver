# `gulliver inspect --search`: find a table without listing the warehouse

**The problem.** A warehouse can have thousands of tables. Listing them all, with columns, fills the agent's
context before it has written any SQL. Search answers in three sizes, and the agent asks for the next size only
for the tables it needs.

```bash
gulliver inspect --search order --detail names        # names, and which columns matched
gulliver inspect --search order                       # summary: rows, bytes, partitioning, clustering
gulliver inspect --search "fact_*" --detail columns   # plus columns, types and sensitivity tags
gulliver inspect --search order --limit 10 --offset 10 --json
```

MCP: `gulliver_inspect` with `search`, `detail` (`names`, `summary`, `columns`), `limit` and `offset`.

- **Matching.** Case-insensitive, on table names and column names. Plain text matches as a part of the name;
  `*` and `?` are wildcards. The text is only compared with catalog names, never put into SQL.
- **Ranking.** An exact table name first, then names that start with the text, then names that contain it, then
  tables where only a column matches. Inside each group the biggest tables come first, partitioned before
  unpartitioned at the same size.
- **Paging.** `search.total` is the number of matches, `search.next_offset` the offset of the next page (null on
  the last one). A page holds at most 200 tables, 50 with `detail: columns`, and at most 100 columns per table.
- **Cost.** Catalog metadata only; no table data is read.

Without `--search`, `--detail` or `--offset`, `inspect` behaves as before.

## Limits

- The biggest 1,000 tables of the connection are searched (200 on BigQuery, in the configured dataset). The
  result says so in `notes` when the cap was reached.
- Where the catalog listing has no columns, column names are looked up for the first 100 tables that did not
  match by name, biggest first; `notes` says when that cap was reached.
