# llm-cost-calculator

[![CI](https://github.com/isumitjha/llm-cost-calculator/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/llm-cost-calculator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Find out what a batch job, a test run or last week's traffic cost, from the `usage` block that LLM API responses carry. `llm-cost` reads responses saved as JSON Lines, adds up the tokens per model and prices them with a rate card you write. It ships no prices of its own: prices change often, so you copy them into a small TOML file together with the date you did, and that date is printed on every report.

## Install

Requires Python 3.13+. No third-party dependencies.

```sh
uv tool install git+https://github.com/isumitjha/llm-cost-calculator
```

## Usage

```console
$ llm-cost --rates rates.toml responses.jsonl
Prices as of 2026-01-01, costs in USD
model          requests      input     cached  cache write     output     cost
example-large       187    404,387    450,000      222,000    149,156  14.9001
example-small     2,123  8,504,528  1,337,344            0    973,277  12.5314
total             2,310  8,908,915  1,787,344      222,000  1,122,433  27.4315
```

Each line of the input is one API response, or any JSON object with `model` and `usage` at the top level. Several files are added up together; with no file, or `-`, records are read from stdin. If your logs wrap each response in an envelope, unwrap it first:

```sh
jq -c '.response.body' results.jsonl | llm-cost --rates rates.toml
```

In scripts and CI jobs, run `set -o pipefail` first: otherwise a `jq` that stops at a broken line hides its error, and `llm-cost` prices the lines before it and exits 0.

`input` counts input tokens billed at the full price, `cached` counts input tokens read from a prompt cache, and `cache write` counts input tokens written to one. `output` includes reasoning tokens. Costs are computed exactly and rounded to 4 decimal places (half up) only when printed, so a row can differ from the total in the last digit.

`llm-cost` never guesses a price. If the rate card has no price for a model, or for cached or cache-write tokens that a model's records have, every gap is listed and no report is printed:

```console
$ llm-cost --rates rates.toml responses.jsonl
llm-cost: rates.toml has no price for model example-xl (12 records)
$ echo $?
1
```

### Splitting the cost

`--group-by FIELD` prints one row per value of a field in the records instead of one per model. A dotted name reads a field inside an object, such as `metadata.job`, and records without the field, or with `null` in it, are counted under `(none)`. Each row is still priced per model, so the total does not change. Chat completion responses carry a Unix timestamp in `created`; to see what each day cost, add a `day` field with `jq` first:

```console
$ jq -c 'if .created then .day = (.created | strftime("%Y-%m-%d")) else . end' responses.jsonl | llm-cost --rates rates.toml --group-by day
Prices as of 2026-01-01, costs in USD
day         requests      input     cached  cache write   output     cost
2026-11-24       680  2,742,920    450,560            0  321,195   4.0728
2026-11-25       735  2,923,703    445,440            0  351,373   4.3737
2026-11-26       702  2,808,965    453,632            0  324,751   4.1533
total          2,117  8,475,588  1,349,632            0  997,319  12.5998
```

Records without `created` are counted under `(none)`. In scripts, run `set -o pipefail` first so that an error in `jq` is not hidden.

The values of the field are printed as row names, so pick one that is safe to share. Only strings and whole numbers are used: a field that holds an object or a list stops the run instead of being printed, and fields that hold the prompt in common API shapes (`input`, `instructions`, `messages`, `prompt`, `system`) are refused. Values are compared as text, so `7` and `"7"` share a row, as do a missing field and the string `"(none)"`; a value `total` gets a row of its own above the total, which is always the last row.

### JSON

`--json` prints the same report as JSON for scripts and dashboards, with the same exit codes. Costs are exact decimal strings, not rounded numbers:

```console
$ llm-cost --rates rates.toml --json responses.jsonl | jq .total
{
  "requests": 2310,
  "input": 8908915,
  "cached_input": 1787344,
  "cache_write": 222000,
  "output": 1122433,
  "cost": "27.4314804"
}
```

The object has `as_of`, `currency`, `group_by` (`"model"`, or the `--group-by` field), `rows` and `total`. Each row has a `name` and the same counts and cost as `total`.

### In CI

`--max-cost` fails the run when the total is above a budget, in the rate card's currency, so a test suite that suddenly uses far more tokens does not go unnoticed:

```yaml
- name: Check what the test run cost
  run: uvx --from git+https://github.com/isumitjha/llm-cost-calculator llm-cost --rates rates.toml --max-cost 5 test-run.jsonl
```

The report is still printed, followed by a line such as `llm-cost: total 27.4315 USD is over --max-cost 20 USD`. The exact total is compared, not the rounded one; when rounding would hide the difference, the line shows the exact total.

| Exit code | Meaning |
| --------- | ------- |
| 0 | Every record was priced |
| 1 | The rate card has no price for some records; the gaps are listed |
| 2 | Invalid arguments, an unreadable or invalid rate card or input file, a line that is not a usage record, or no records at all |
| 3 | The total is above `--max-cost` |

## Rate card

```toml
currency = "USD"
as_of = 2026-01-01  # the day you copied the prices

[models.example-small]
input = 1
cached_input = 0.1
output = 4

[models."example-large-1.5"]
input = 10
cached_input = 1
cache_write = 20
output = 40
```

| Key | Required | Meaning |
| --- | -------- | ------- |
| `currency` | yes | Printed with the report, such as `"USD"`. Nothing is converted |
| `as_of` | yes | The date you copied the prices, unquoted |
| `input`, `output` | yes | Price per million input or output tokens |
| `cached_input` | when records have cached tokens | Price per million input tokens read from a prompt cache |
| `cache_write` | when records have cache-write tokens | Price per million input tokens written to a prompt cache |

Model names must match the `model` field of the records exactly. APIs often answer with a dated version of the name you asked for, so copy the name from a response. Quote names that contain dots, as above. Prices are read as exact decimals: `0.1` is one tenth, not the nearest binary fraction.

Each provider publishes its per-token prices on a public pricing page. Copy the numbers for the models you use and set `as_of` to that day. If your account has its own prices, or a job ran at batch or priority rates, use a rate card with those numbers. [examples/rates.toml](examples/rates.toml) is a starting point; its models and prices are made up.

## Supported records

- `usage.prompt_tokens` and `usage.completion_tokens`, with cached tokens in `usage.prompt_tokens_details.cached_tokens`: OpenAI Chat Completions and the many APIs compatible with it. Embedding responses, which have no completion tokens, work too. Gateways that return other providers' responses in this shape count cache writes in `prompt_tokens` and report them in `usage.prompt_tokens_details.cache_creation_tokens` or `usage.cache_creation_input_tokens`; they are priced as cache writes.
- `usage.input_tokens` and `usage.output_tokens`, with cache reads and writes in `usage.cache_read_input_tokens` and `usage.cache_creation_input_tokens` (Anthropic Messages), or cached tokens in `usage.input_tokens_details.cached_tokens` (OpenAI Responses). A record with cached tokens in both places is counted once, from `input_tokens_details`.

Blank lines and a UTF-8 byte order mark are skipped. Any other line that is not such a record stops the run with its line number, so logs in a shape `llm-cost` does not know cannot quietly add up to zero.

Only token counts are priced. Rates that depend on more than the kind of token, such as a higher price above a certain prompt length or a separate price for audio tokens, and per-request fees such as web search, are not modelled. All cache writes are priced at `cache_write`, also when the usage splits them by how long the cache lasts (as in `usage.cache_creation.ephemeral_1h_input_tokens`) and the longer one costs more.

## Privacy

- Only `model`, the token counts under `usage` and the value of the `--group-by` field are kept from each record. Everything else on the line, such as prompts and completions, is never stored or printed.
- Errors name the file and line number, never the line's content, since logs can contain prompts and secrets.
- The values of the field passed to `--group-by` are printed, whatever text they hold. Objects, lists and fields that hold the prompt in common API shapes are refused.
- Model names and `--group-by` values are printed with control characters removed (escaped in JSON), so a log cannot send escape codes to your terminal.
- Input is read one line at a time, so memory use grows with the number of models and rows and with the longest line, not with the size of the logs.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
