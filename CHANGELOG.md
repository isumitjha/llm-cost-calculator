# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `--max-cost AMOUNT` exits with status 3 when the total is above a budget, for CI. The report is still printed.
- `--group-by FIELD` prints one row per value of a record field, such as a day, job or team, instead of one per model. Dotted names reach into objects. The values are printed; fields that hold the prompt in common API shapes are refused.
- `--json` prints the report as JSON, with exact costs as decimal strings and the same exit codes.

## [0.1.0]

### Added

- Price JSON Lines logs of LLM API responses with a TOML rate card you write: input, output, cached-input and cache-write prices per million tokens for each model, a currency, and an `as_of` date that is printed with every report.
- Read both common usage shapes (`prompt_tokens`/`completion_tokens` and `input_tokens`/`output_tokens`), including cached and cache-write tokens (also cache writes that gateways report in `prompt_tokens`-shaped usage), from files or stdin, one line at a time.
- Exact decimal arithmetic; costs are rounded to 4 decimal places only when printed.
- Models or token types without a price are listed and fail the run instead of being guessed. Lines that are not usage records are reported by line number only.
- Prompts and completions are never printed. Exit codes for CI: 0 when every record was priced, 1 when prices are missing, 2 on errors.
