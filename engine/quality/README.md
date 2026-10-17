# TXT synthetic regression, version 1

Only fully reviewed, invented UTF-8 TXT cases belong here. Address values use
reserved `example.com`/`.org`/`.net` or `.test` domains; phone values are invented.
This is a regression
set, not a sample of real documents and not a claim about precision or recall in
use. In particular, a zero false-positive count here would not establish safety.
The current detector returns `possible` candidates; this measures suggestions
before human decisions. `coverage: complete` refers to TXT extraction, not to
complete detection of sensitive information.

Run from `engine/` with `python -m quality.evaluate`. The command prints only
aggregate counts and metrics. To save an aggregate JSON report, pass
`--output /path/to/report.json`. Fixture values, paths, contexts and individual
predictions never enter the report. Do not add real data to this repository or
send a real corpus through CI. The evaluator uses temporary files and deletes
them after analysis.

Each fixture follows `schema.json`. `text` excludes an initial byte-order mark.
When `bom` is true, the source bytes are `EF BB BF` plus UTF-8 text and the
decoded source begins with U+FEFF. Gold `[start,end)` offsets count Python
Unicode code points in **that decoded source**, including U+FEFF and counting
an emoji as one code point. `surface` must equal the exact source slice. Every
in-scope occurrence needs its own gold entry, including duplicates. An empty
`gold` array states that the entire fixture was reviewed and contains no
in-scope email or phone. The schema and runtime validator check structure and
positions; `fully_reviewed` remains a human assertion. No uncertain semantic
negative or disputed category policy is asserted by these examples.

Predictions match gold one-to-one only if category and exact half-open offsets
agree. A boundary or category mistake contributes one FP and one FN. Undefined
precision/recall/false-negative rate is `N/A`, never 100%. Counts are grouped
by category, profile and channel. The output is marked `synthetic_only` and has
no inferential intervals. A future real assessment needs authorized documents,
independent annotation, group-separated train/dev/closed test, and intervals
clustered by source/template family; it must not tune on the closed test.

