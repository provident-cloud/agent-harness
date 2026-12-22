# bin/bench: which model gets which job

One question: for each offload job (summarize, pull out action items, label an
issue), what is the cheapest model that is good enough on your own material?

It is not a leaderboard. Public benchmarks do not tell you whether a model keeps
the deadline in *your* meeting notes. Cases come from your work, with the right
answers written down before any model runs.

## Quick start

```sh
mkdir -p config/bench/cases
cp examples/acme/config/bench.yaml config/bench.yaml     # then edit candidates + judge
cp examples/acme/config/bench/cases/* config/bench/cases/ # replace with your own
sed -i '' 's#^cases: .*#cases: config/bench/cases#' config/bench.yaml

bin/bench --list                 # what will run, and where case text goes
bin/bench --repeat 3             # every case x every candidate, 3 times each
bin/bench --task summarize --candidate local-fast
bin/bench --report var/bench/<file>.jsonl   # reprint an earlier run
```

`config/` is gitignored, so your cases are not committed. That does not keep
them on your machine. Every call sends case text to its endpoint:

- a candidate gets the input;
- the judge gets the source, each candidate's output and the facts, for every
  candidate you run, local ones too;
- an alias goes through the proxy, then to the model behind each rung of its
  fallback ladder. On the stock tiers, `local-big` is hosted on 32gb, and on
  64gb and 128gb it falls back to the hosted `local-big-remote` when the local
  model fails. `local-fast` stays on this machine on every stock tier.

The acme starter config is local only on every stock tier: it runs
`local-fast`, with no judge. `local-big`, the shared-server candidates, the
frontier candidate and the judge are commented out as opt-in. Run `bin/bench
--list` before a real run. It prints each candidate's and the judge's
destination: `local`, `other machine` (a private address, such as a tailnet
server) or `hosted`. For an alias it reads the proxy address and every rung's
upstream (`api_base`, after `config/tier-overrides.yaml`) and reports the
farthest. A proxy on a non-loopback address counts as `other machine`, since
the bench cannot prove it is this one. A direct `openai` entry whose
`base_url` is the harness proxy uses the same authentication, cache controls and fallback checks as an alias. A rung whose
`api_base` is `os.environ/VAR` is never `local`: the proxy reads `VAR` from its
own environment, which the bench cannot see, so the label says `unverified`. A
run also warns for each endpoint that is not `local`.

## Candidates

Three kinds, set in `config/bench.yaml`:

| kind | what it calls | use it for |
|---|---|---|
| `alias` (default) | a harness alias through the LiteLLM proxy | what the tools use today: `local-big`, `local-fast` |
| `openai` | any OpenAI-compatible `/chat/completions`, directly | a model you are thinking of pinning, e.g. on a shared Ollama server (`http://<server-ip>:11434/v1`) |
| `anthropic` | the Anthropic Messages API | the ceiling to compare against, and the judge |

`params` is merged into the request (`reasoning_effort`, `max_tokens`,
`temperature`). It may not set `model`, `api_base`, `base_url` or `fallbacks`:
those choose where the request goes, so they belong in the entry itself. `metered: true` puts a candidate behind every free one in the
routing order; `anthropic` is metered by default.

Concrete model names live only in `config/bench.yaml`. When a candidate wins, pin
it the usual way, in `config/tier-overrides.yaml`.

For alias candidates the request asks the proxy to skip its response cache, so
a repeat is a real call. If a cached answer slips through anyway, it does not
count for score, latency, tok/s or spread: a replay may not even be this
model's answer. Its failures and made-up items still count against it.

An alias can also be answered by a fallback rung. The proxy reports the alias
name on a normal answer and the rung's model on a fallback (for example
`local-big` answered by `ollama/<tag>`, or by `local-big-degraded`). The bench
uses that rule (`h._is_fallback`, plus the ladder's `<alias>-` rung names). A
fallback answer belongs to another model, so it is left out of that
candidate's ranking.

Every case needs at least one live answer of the candidate's own (not cached,
not a fallback), or the candidate cannot route. Endpoints outside the harness proxy have no fallback ladder.

## Cases

One YAML file per case, or several under `cases:`. Input inline (`input:`) or
from a file next to it (`input_file:`).

**summarize**: `focus` (the same `--focus` text you give `bin/local summarize`;
the bench sends the exact prompt and token budget that tool sends, `max_words`
included), `facts` (what a good summary
must keep), `forbid` (regexes that mean something was made up).

- A fact with `match` regexes is checked by script first. A pattern must prove
  the whole fact: a date alone does not show who does what. Put owner, action
  and date in one pattern (the acme case uses lookaheads on one line), or give
  the fact no `match` and let the judge decide. If none match and a
  judge is set, the judge decides, since the fact may be there in other words.
- A fact with no `match` needs the judge. Without one it is reported unscored,
  never passed, and the run is not fully graded.
- The judge reply must name exactly the facts asked about, each `true` or
  `false` (not `"false"`), plus an `unsupported` list of strings, and be that
  JSON object alone: no other keys, no `NaN`. Any other reply counts as a judge
  failure: the run is not fully graded. So does an alias judge that a fallback
  rung answered.
- Every quoted span in the output (`"..."`, or a line starting with `>`) of two
  words or more must appear word for word in the source. A quoted single word
  is skipped: it is often a term, not a quote. That is the cheapest test there is for a
  made-up deadline.
- The judge also lists every claim the source does not support. Those, forbidden
  matches and bad quotes add up to `invented`.
- The judge reads the whole source or nothing. A source over 60,000 characters
  is not sent cut, because a correction near the end would then look made up.
  The case is reported not fully graded, so it cannot route.
- The bench sends one call. `bin/local summarize` splits input over 6,000
  characters into chunks and map-reduces them. A longer case is labeled `raw
  single call` in its result row. Its score is for the model on raw long
  context, not for the production path, so it shows only under `raw_score`
  and is kept out of routing. A candidate with only such cases cannot route.

**extract**: `expected` action items. Output must be a JSON array of objects
with exactly `owner`, `task` and `due`. Scored as F1. Extra items count as
invented. Answer items are paired with expected items one to one, as many as
possible, so the order of the answer does not change the score. An item counts
as found only if all three agree:

- `owner`: equal after case and space folding. `bob` does not match `Bobette`.
  List other spellings under `aliases`.
- `due`: a real `YYYY-MM-DD` calendar date or null, equal to the answer's. An answer item with no
  `due` key is a format failure and never matches `due: null`.
- `match`: every regex must hit the task text. An entry that is itself a list
  hits if any regex in it does: `match: [merge, [api, endpoint]]`. Name the
  action as well as its object, so "delete the runbook" is not credited for
  "update the runbook". Anchor the action at the start of the task, since the
  prompt asks for an imperative and a noun can look like a verb ("the draft
  plan"): `match: ['^\s*(updat|revis)', runbook]`.

**classify**: `fields` (name and allowed values) and `expected` labels. The
score is the share of fields you agree on. Values compare as JSON values, type
included, all the way down: with allowed values `[1, 2]`, the answer `"1"` or
`true` is wrong, and `1.0` is right (JSON has one number type).

**Strict format (extract and classify).** A run passes the format check only if
the whole answer is the JSON value and nothing else: exactly the requested
fields, allowed values only. One code fence around the whole answer is
accepted, because the harness's own consumers strip it. Prose around the JSON,
or an extra key, is a format failure. The bench still recovers JSON from inside
prose and scores it, so you can see the accuracy, but that run counts under
`fails` and blocks routing.

The acme cases include four email threads where the right item is the one the
thread ends on: a deadline corrected in the last reply, a proposal nobody
accepts, a task handed to another owner, and an accepted task with no date.
Add threads like these from your own mail.

Write the answers before you run anything. A case is only useful if you would
have marked the output the same way by hand.

## Reading the result

| column | meaning |
|---|---|
| served | requested model, then `-> <served>` when the endpoint reported another |
| cases | cases with a live answer of its own / cases run |
| score | mean per case, then mean over cases (0-1), live answers of its own only |
| worst | lowest single run, since a model that is usually right can still bite |
| spread | how much the same case moves between repeats (needs `--repeat 2+`) |
| facts | summary facts scored / facts required, over all runs |
| invented | made-up claims, forbidden matches, bad quotes, extra action items |
| fails | errors, empty answers, broken output format |
| cached, fallback | runs replayed from the proxy cache; runs a fallback rung answered |
| p50_ms, tok_s | latency (median per case, then mean over cases) and median generation speed, live answers only |
| raw_score | the same score for raw long-context summarize cases; not used for routing |

`bar` (config or `--bar`) must be a number from 0 to 1; anything else, NaN
included, is refused.

Routing picks, per task, the free-before-metered, then fastest, candidate with
`score >= bar`, no fails, nothing invented, and every run fully graded (all
facts scored, a valid judge verdict when a judge is set). The report lists each
candidate it held back, and why. "Nothing clears the bar" is a real
answer: keep that job on the frontier model.

Empty answers are almost always a reasoning model that spent its budget thinking
(see the note above `DEFAULT_MODELS` in `lib/harness_lib.py`). Try a lower
`reasoning_effort` or a higher `max_tokens` before ruling the model out.

A results file starts with the run's plan (cases, candidates, repeats, bar,
grading-rules version) and ends with an end marker. `--report` routes only
when the file has both, every planned repeat is present once, and
each run was graded under today's rules and says it was fully graded. It uses
the run's own bar unless you pass `--bar`. Anything else is reported, not
routed, with the reason: run the bench again.

The journal records each candidate call as `bench` and each judge call as
`bench:judge`. Full results and candidate outputs go to `var/bench/<UTC time>.jsonl`.

## Ideas for more cases

Start with the jobs you already offload, then add from this list as needed:

- log and stack-trace compression: plant the root-cause line in a few
  thousand lines and check the summary keeps it verbatim
- long context: one fact at 10%, 50% and 90% of a long document
- issue readiness: does this issue state a problem, impact, end state and repro?
- commit messages and PR descriptions from a diff
- redaction: planted names, emails and keys; count misses

The judge should be stronger than every candidate. Never let a model grade itself.
