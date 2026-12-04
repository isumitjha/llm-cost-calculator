"""Add up the token usage in LLM API logs and price it with a rate card you provide."""

import argparse
import io
import json
import os
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import (
    MAX_EMAX,
    MAX_PREC,
    MIN_EMIN,
    ROUND_HALF_UP,
    Context,
    Decimal,
    InvalidOperation,
    localcontext,
)
from importlib.metadata import version
from pathlib import Path
from typing import NamedTuple

PRICES = ("input", "cached_input", "cache_write", "output")
OPTIONAL = ("cached_input", "cache_write")
COLUMNS = {
    "requests": "requests",
    "input": "input",
    "cached_input": "cached",
    "cache_write": "cache write",
    "output": "output",
}
# Adding and multiplying never round at this precision, so amounts stay exact until display.
EXACT = Context(prec=MAX_PREC, Emax=MAX_EMAX, Emin=MIN_EMIN)
DISPLAY = Decimal("0.0001")
MISSING = "(none)"
# Fields that hold the prompt in common API request and response shapes.
PROMPTS = {"input", "instructions", "messages", "prompt", "system"}


class InvalidRecord(ValueError):
    pass


class InvalidRates(ValueError):
    pass


class Row(NamedTuple):
    name: str
    counts: Counter[str]
    cost: Decimal


@dataclass(frozen=True)
class Rates:
    currency: str
    as_of: date
    models: dict[str, dict[str, Decimal]]


def printable(text: str) -> str:
    """Drop control characters, so a log cannot write escape codes to the terminal."""
    return "".join(char for char in text if char.isprintable())


def load_rates(path: Path) -> Rates:
    with path.open("rb") as file:
        data = tomllib.load(file, parse_float=Decimal)
    currency, as_of, models = data.get("currency"), data.get("as_of"), data.get("models")
    if not isinstance(currency, str) or not currency.strip():
        raise InvalidRates('currency must be a name such as "USD"')
    if not isinstance(as_of, date) or isinstance(as_of, datetime):
        raise InvalidRates("as_of must be a date such as 2026-01-31, without quotes")
    if not isinstance(models, dict) or not models:
        raise InvalidRates("no [models.NAME] tables")
    prices: dict[str, dict[str, Decimal]] = {}
    for model, table in models.items():
        where = f"models.{printable(model)}"
        if not isinstance(table, dict):
            raise InvalidRates(f"{where} must be a table")
        prices[model] = {}
        for kind in PRICES:
            value = table.get(kind)
            if value is None and kind in OPTIONAL:
                continue
            if value is None:
                raise InvalidRates(f"{where} has no {kind} price")
            number = isinstance(value, int | Decimal) and not isinstance(value, bool)
            if not (number and Decimal(value).is_finite() and value >= 0):
                raise InvalidRates(f"{where}.{kind} must be a number, 0 or more")
            # Exact costs have as many digits as the prices span, so keep them to a sane range.
            if not -30 <= Decimal(value).adjusted() <= 30:
                raise InvalidRates(f"{where}.{kind} is out of range")
            prices[model][kind] = Decimal(value)
    return Rates(currency, as_of, prices)


def lookup(data: dict, path: Iterable[str]) -> object:
    """The value at `path` in nested objects, or None if any part of it is missing."""
    value: object = data
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def count(usage: dict, *path: str) -> int:
    """The token count at `path` in `usage`. A missing or null count is 0."""
    value = lookup(usage, path)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 10**18:
        raise InvalidRecord(f"usage.{'.'.join(path)} is not a token count")
    return value


def tokens(usage: dict) -> Counter[str]:
    """Token counts by price, from either usage shape. `input` never includes cached tokens."""
    if usage.get("prompt_tokens") is not None:
        # prompt_tokens includes every cached token. Gateways that report cache writes in this
        # shape put them in prompt_tokens_details, next to it, or both; cache reads next to it
        # repeat prompt_tokens_details.cached_tokens. Each count is read from one place only.
        cached = count(usage, "prompt_tokens_details", "cached_tokens")
        writes = count(usage, "prompt_tokens_details", "cache_creation_tokens")
        writes = writes or count(usage, "cache_creation_input_tokens")
        uncached = count(usage, "prompt_tokens") - cached - writes
        output = count(usage, "completion_tokens")
    elif usage.get("input_tokens") is not None:
        # input_tokens includes the cached tokens in input_tokens_details, but not the cache
        # reads and writes next to it. A record with both lists the same cache reads twice.
        cached = count(usage, "input_tokens_details", "cached_tokens")
        writes = count(usage, "cache_creation_input_tokens")
        uncached = count(usage, "input_tokens") - cached
        cached = cached or count(usage, "cache_read_input_tokens")
        output = count(usage, "output_tokens")
    else:
        raise InvalidRecord("usage has no prompt_tokens or input_tokens")
    if uncached < 0:
        raise InvalidRecord("more cached tokens than input tokens")
    return Counter(
        requests=1, input=uncached, cached_input=cached, cache_write=writes, output=output
    )


def group(record: dict, field: str) -> str:
    """The value of `field` as a row name. Dots reach into objects, as in metadata.team."""
    value = lookup(record, field.split("."))
    if value is None:
        return MISSING
    if isinstance(value, bool) or not isinstance(value, str | int):
        # Objects and lists, such as the messages of a request, can hold prompt text.
        raise InvalidRecord(f"{field} is not a string or a whole number")
    return str(value)


def parse(line: str, group_by: str | None = None) -> tuple[str, str, Counter[str]]:
    """The row name, model and token counts of one record. Nothing else from the line is kept."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        raise InvalidRecord("not valid JSON") from None
    if not isinstance(record, dict):
        raise InvalidRecord("not a JSON object")
    model, usage = record.get("model"), record.get("usage")
    if not isinstance(model, str) or not model:
        raise InvalidRecord("no model name")
    if not isinstance(usage, dict):
        raise InvalidRecord("no usage object")
    return (group(record, group_by) if group_by else model), model, tokens(usage)


def tally(
    name: str,
    lines: Iterable[bytes],
    totals: defaultdict[tuple[str, str], Counter[str]],
    group_by: str | None,
) -> None:
    """Add each record's token counts to the totals for its row and model, one line at a time."""
    for number, line in enumerate(lines, 1):
        try:
            text = line.decode("utf-8-sig")
            if text.strip():
                key, model, counts = parse(text, group_by)
                totals[key, model].update(counts)
        except UnicodeDecodeError:
            raise InvalidRecord(f"{name}:{number}: not UTF-8 text") from None
        except InvalidRecord as exc:
            raise InvalidRecord(f"{name}:{number}: {exc}") from None


def unpriced(path: Path, model: str, counts: Counter[str], rates: Rates) -> list[str]:
    """What the rate card is missing to price this model's records."""
    if model not in rates.models:
        records = f"{counts['requests']:,} record{'' if counts['requests'] == 1 else 's'}"
        return [f"{path} has no price for model {printable(model)} ({records})"]
    return [
        f"{path} has no {kind} price for model {printable(model)}"
        for kind in OPTIONAL
        if counts[kind] and kind not in rates.models[model]
    ]


def cost(totals: Iterable[tuple[str, Counter[str]]], rates: Rates) -> Decimal:
    """The exact cost of (model, token counts) pairs. Prices are per million tokens."""
    with localcontext(EXACT):
        return sum(
            (
                counts[kind] * rates.models[model][kind]
                for model, counts in totals
                for kind in PRICES
                if counts[kind]
            ),
            Decimal(0),
        ).scaleb(-6)


def money(amount: Decimal) -> str:
    """Round for display only; amounts are exact everywhere else."""
    return f"{amount.quantize(DISPLAY, ROUND_HALF_UP, EXACT):,f}"


def table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return [
        "  ".join(
            cell.rjust(width) if i else cell.ljust(width)
            for i, (cell, width) in enumerate(zip(row, widths, strict=True))
        )
        for row in rows
    ]


def row(name: str, totals: list[tuple[str, Counter[str]]], rates: Rates) -> Row:
    counts = sum((model_counts for _, model_counts in totals), Counter())
    return Row(name, counts, cost(totals, rates))


def summary(totals: dict[tuple[str, str], Counter[str]], rates: Rates) -> tuple[list[Row], Row]:
    """One row per model, or per value of the --group-by field, each priced per model; the total."""
    groups: defaultdict[str, list[tuple[str, Counter[str]]]] = defaultdict(list)
    for (name, model), counts in totals.items():
        groups[name].append((model, counts))
    rows = [row(name, groups[name], rates) for name in sorted(groups)]
    return rows, row("total", [(model, counts) for (_, model), counts in totals.items()], rates)


def report(rows: list[Row], total: Row, rates: Rates, label: str) -> str:
    cells = [[label, *COLUMNS.values(), "cost"]]
    for name, counts, amount in [*rows, total]:
        cells.append([printable(name), *(f"{counts[key]:,}" for key in COLUMNS), money(amount)])
    heading = f"Prices as of {rates.as_of}, costs in {printable(rates.currency)}"
    return "\n".join([heading, *table(cells)])


def fields(entry: Row) -> dict[str, int | str]:
    # A string keeps the cost exact; JSON readers would turn a number into a binary float.
    exact = f"{entry.cost.normalize(EXACT):f}"
    return {**{key: entry.counts[key] for key in COLUMNS}, "cost": exact}


def report_json(rows: list[Row], total: Row, rates: Rates, label: str) -> str:
    return json.dumps(
        {
            "as_of": rates.as_of.isoformat(),
            "currency": rates.currency,
            "group_by": label,
            "rows": [{"name": entry.name, **fields(entry)} for entry in rows],
            "total": fields(total),
        },
        indent=2,
    )


def budget(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite() or amount < 0:
        raise argparse.ArgumentTypeError("must be a number, 0 or more")
    if not -30 <= amount.adjusted() <= 30:
        raise argparse.ArgumentTypeError("is out of range")
    return amount


def field_name(name: str) -> str:
    parts = name.split(".")
    if "" in parts:
        raise argparse.ArgumentTypeError("must be a field name such as metadata.team")
    if PROMPTS.intersection(parts):
        raise argparse.ArgumentTypeError(f"{name} can hold prompts, which are never printed")
    return name


def read_rates(parser: argparse.ArgumentParser, path: Path) -> Rates:
    try:
        return load_rates(path)
    except OSError as exc:
        parser.exit(2, f"llm-cost: cannot read {path}: {exc.strerror}\n")
    except UnicodeDecodeError:
        parser.exit(2, f"llm-cost: {path} is not UTF-8 text\n")
    except (tomllib.TOMLDecodeError, InvalidRates) as exc:
        parser.exit(2, f"llm-cost: {path}: {exc}\n")
    except (ValueError, ArithmeticError):
        # From numbers that tomllib cannot read, such as 1e-99999999999999999999.
        parser.exit(2, f"llm-cost: {path}: a number is out of range\n")


def show(text: str) -> int:
    """Print `text`; 141, the shell's status for a broken pipe, if nothing reads it any more."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        # Escape what the terminal's encoding cannot show, such as a currency sign.
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        print(text, flush=True)
    except BrokenPipeError:
        # Python flushes stdout again at exit; send that to devnull so it does not fail too.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="llm-cost",
        description="Add up the token usage in JSON Lines logs of LLM API responses and price "
        "it with your own rate card. Prompts and completions are never printed.",
        epilog="Exit status: 0 when every record was priced, 1 when the rate card has no price "
        "for some of them, 2 on errors, 3 when the total is above --max-cost.",
    )
    parser.add_argument(
        "files",
        nargs="*",
        metavar="FILE",
        help="JSON Lines file with one API response or usage record per line (default: stdin)",
    )
    parser.add_argument(
        "--rates",
        type=Path,
        required=True,
        metavar="TOML",
        help="rate card with your prices per million tokens, a currency and an as_of date",
    )
    parser.add_argument(
        "--max-cost",
        type=budget,
        metavar="AMOUNT",
        help="exit with status 3 if the total is above AMOUNT, in the rate card's currency",
    )
    parser.add_argument(
        "--group-by",
        type=field_name,
        metavar="FIELD",
        help="one row per value of FIELD instead of per model, with the values printed as row "
        "names; dots reach into objects",
    )
    parser.add_argument(
        "--json", action="store_true", help="print the report as JSON, with exact costs"
    )
    parser.add_argument(
        "--version", action="version", version=version("isumitjha-llm-cost-calculator")
    )
    args = parser.parse_args(argv)
    if not args.files and sys.stdin.isatty():
        parser.error("give a file, or pipe usage records to stdin")
    rates = read_rates(parser, args.rates)
    totals: defaultdict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    for name in args.files or ["-"]:
        try:
            if name == "-":
                tally("<stdin>", sys.stdin.buffer, totals, args.group_by)
            else:
                with open(name, "rb") as file:
                    tally(name, file, totals, args.group_by)
        except OSError as exc:
            parser.exit(2, f"llm-cost: cannot read {name}: {exc.strerror}\n")
        except InvalidRecord as exc:
            parser.exit(2, f"llm-cost: {exc}\n")
    if not totals:
        parser.exit(2, "llm-cost: the input has no usage records\n")
    models: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for (_, model), counts in totals.items():
        models[model].update(counts)
    problems = [
        problem
        for model, counts in sorted(models.items())
        for problem in unpriced(args.rates, model, counts, rates)
    ]
    for problem in problems:
        print(f"llm-cost: {problem}", file=sys.stderr)
    if problems:
        return 1
    rows, total = summary(totals, rates)
    render = report_json if args.json else report
    status = show(render(rows, total, rates, args.group_by or "model"))
    if args.max_cost is not None and total.cost > args.max_cost:
        currency = printable(rates.currency)
        shown = money(total.cost)
        if total.cost.quantize(DISPLAY, ROUND_HALF_UP, EXACT) <= args.max_cost:
            shown = f"{total.cost.normalize(EXACT):f}"  # the rounded total would not show why
        print(
            f"llm-cost: total {shown} {currency} is over --max-cost {args.max_cost:f} {currency}",
            file=sys.stderr,
        )
        return 3
    return status


if __name__ == "__main__":
    raise SystemExit(main())
