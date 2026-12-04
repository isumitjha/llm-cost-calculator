import io
import json
import os
import subprocess
import sys
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from llm_cost_calculator.cli import cost, load_rates, main, money, tokens

RATES = str(Path(__file__).parent.parent / "examples" / "rates.toml")
FIXTURES = Path(__file__).parent / "fixtures"
USAGE = [str(FIXTURES / "chat.jsonl"), str(FIXTURES / "messages.jsonl")]
SECRET = "s3cr3t"
CARD = 'currency = "USD"\nas_of = 2026-01-01\n'
REPORT = """\
Prices as of 2026-01-01, costs in USD
model          requests  input  cached  cache write  output    cost
example-large         2  3,319   6,000        6,000   1,233  0.2085
example-small         3  3,169   1,536            0   1,711  0.0102
total                 5  6,488   7,536        6,000   2,944  0.2187
"""


def run(capsys, *argv):
    try:
        code = main(list(argv))
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, out, err


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def record(model, **usage):
    return json.dumps({"model": model, "usage": usage or {"input_tokens": 1}}) + "\n"


def test_report_for_both_usage_shapes_never_shows_text(capsys):
    assert SECRET in Path(USAGE[0]).read_text() + Path(USAGE[1]).read_text()
    assert run(capsys, "--rates", RATES, *USAGE) == (0, REPORT, "")


@pytest.mark.parametrize("args", [[], ["-"]])
def test_reads_stdin(capsys, monkeypatch, args):
    data = b"".join(Path(path).read_bytes() for path in USAGE)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert run(capsys, "--rates", RATES, *args) == (0, REPORT, "")


def test_terminal_stdin_needs_a_file(capsys, monkeypatch):
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", Terminal())
    code, _, err = run(capsys, "--rates", RATES)
    assert code == 2 and "give a file" in err


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (
            {
                "prompt_tokens": 1840,
                "completion_tokens": 412,
                "prompt_tokens_details": {"cached_tokens": 1536},
            },
            {"input": 304, "cached_input": 1536, "output": 412},
        ),
        ({"prompt_tokens": 64, "total_tokens": 64}, {"input": 64}),
        (
            {
                "prompt_tokens": 7000,
                "completion_tokens": 10,
                "prompt_tokens_details": {"cached_tokens": 6000},
                "cache_read_input_tokens": 6000,
            },
            {"input": 1000, "cached_input": 6000, "output": 10},
        ),
        (
            {
                "input_tokens": 50,
                "output_tokens": 10,
                "cache_read_input_tokens": 4000,
                "cache_creation_input_tokens": None,
            },
            {"input": 50, "cached_input": 4000, "output": 10},
        ),
        (
            {"input_tokens": 3105, "output_tokens": 845, "cache_creation_input_tokens": 6000},
            {"input": 3105, "cache_write": 6000, "output": 845},
        ),
        (
            {
                "input_tokens": 900,
                "output_tokens": 200,
                "input_tokens_details": {"cached_tokens": 512},
            },
            {"input": 388, "cached_input": 512, "output": 200},
        ),
        (
            {
                "input_tokens": 900,
                "output_tokens": 200,
                "input_tokens_details": {"cached_tokens": 512},
                "cache_read_input_tokens": 512,
            },
            {"input": 388, "cached_input": 512, "output": 200},
        ),
        (
            {"prompt_tokens": None, "input_tokens": 50, "output_tokens": 10},
            {"input": 50, "output": 10},
        ),
        (
            {
                "prompt_tokens": 4100,
                "completion_tokens": 10,
                "prompt_tokens_details": {"cached_tokens": 1000, "cache_creation_tokens": 3000},
                "cache_creation_input_tokens": 3000,
                "cache_read_input_tokens": 1000,
            },
            {"input": 100, "cached_input": 1000, "cache_write": 3000, "output": 10},
        ),
        (
            {
                "prompt_tokens": 4100,
                "prompt_tokens_details": {"cached_tokens": 1000, "cache_creation_tokens": 3000},
            },
            {"input": 100, "cached_input": 1000, "cache_write": 3000},
        ),
        (
            {
                "prompt_tokens": 4100,
                "prompt_tokens_details": {"cached_tokens": 1000},
                "cache_creation_input_tokens": 3000,
            },
            {"input": 100, "cached_input": 1000, "cache_write": 3000},
        ),
    ],
)
def test_token_counts_by_price(usage, expected):
    assert tokens(usage) == Counter(requests=1, **expected)


def test_cache_writes_in_prompt_tokens_are_priced_as_cache_writes(tmp_path, capsys):
    usage = {
        "prompt_tokens": 4100,
        "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 1000, "cache_creation_tokens": 3000},
        "cache_creation_input_tokens": 3000,
        "cache_read_input_tokens": 1000,
    }
    lines = record("example-large", **usage)
    code, out, _ = run(capsys, "--rates", RATES, write(tmp_path, "usage.jsonl", lines))
    assert code == 0 and out.endswith(" 0.0624\n")
    lines = record("example-small", prompt_tokens=9, cache_creation_input_tokens=5)
    error = f"llm-cost: {RATES} has no cache_write price for model example-small\n"
    assert run(capsys, "--rates", RATES, write(tmp_path, "usage.jsonl", lines)) == (1, "", error)


def test_costs_are_exact_and_only_rounded_for_display(tmp_path):
    card = write(tmp_path, "rates.toml", CARD + "[models.m]\ninput = 0.1\noutput = 0.2\n")
    rates = load_rates(Path(card))
    assert rates.models["m"] == {"input": Decimal("0.1"), "output": Decimal("0.2")}
    # As binary floats, 0.1 + 0.2 is 0.30000000000000004.
    assert cost([("m", Counter(input=1, output=1))], rates) == Decimal("0.0000003")
    # More digits than the default 28-digit decimal context keeps.
    rates.models["m"]["input"] = Decimal("1.000000000000000000000000001")
    assert cost([("m", Counter(input=10**30))], rates) == Decimal("1000000000000000000000000.001")
    assert money(Decimal("1234.56785")) == "1,234.5679"
    assert money(Decimal("0.00005")) == "0.0001"
    assert money(Decimal("0.0000499")) == "0.0000"
    assert money(Decimal("1e30")) == f"1{',000' * 10}.0000"


def test_unknown_models_are_listed_and_nothing_is_priced(tmp_path, capsys):
    lines = record("example-small") + record("mystery") * 2 + record("odd\u001b[2Jname")
    errors = (
        f"llm-cost: {RATES} has no price for model mystery (2 records)\n"
        f"llm-cost: {RATES} has no price for model odd[2Jname (1 record)\n"
    )
    assert run(capsys, "--rates", RATES, write(tmp_path, "usage.jsonl", lines)) == (1, "", errors)


def test_cached_tokens_need_their_own_price(tmp_path, capsys):
    card = 'currency = "EUR"\nas_of = 2026-06-30\n[models.m]\ninput = 1\noutput = 2\n'
    rates = write(tmp_path, "rates.toml", card)
    usage = write(tmp_path, "usage.jsonl", record("m", input_tokens=1, cache_read_input_tokens=5))
    error = f"llm-cost: {rates} has no cached_input price for model m\n"
    assert run(capsys, "--rates", rates, usage) == (1, "", error)
    usage = write(tmp_path, "usage.jsonl", record("m", input_tokens=1, output_tokens=1))
    code, out, _ = run(capsys, "--rates", rates, usage)
    assert code == 0 and out.startswith("Prices as of 2026-06-30, costs in EUR\n")


def test_currency_is_printed_without_control_characters_or_encoding_errors(tmp_path, monkeypatch):
    card = 'currency = "\u20ac\\u001b[2J\\u009b"\nas_of = 2026-01-01\n'
    rates = write(tmp_path, "rates.toml", card + "[models.m]\ninput = 1\noutput = 1\n")
    stdout = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(stdout, encoding="ascii"))
    assert main(["--rates", rates, write(tmp_path, "usage.jsonl", record("m"))]) == 0
    assert stdout.getvalue().startswith(b"Prices as of 2026-01-01, costs in \\u20ac[2J\n")


def test_a_reader_that_stops_early_gives_the_broken_pipe_status():
    reader, writer = os.pipe()
    os.close(reader)
    command = [sys.executable, "-m", "llm_cost_calculator.cli", "--rates", RATES, *USAGE]
    with os.fdopen(writer, "wb") as pipe:
        done = subprocess.run(command, check=False, stdout=pipe, stderr=subprocess.PIPE, timeout=60)
    assert (done.returncode, done.stderr) == (141, b"")


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        (f'{{"model": "m", "usage": {SECRET}}}', "not valid JSON"),
        (f'["{SECRET}"]', "not a JSON object"),
        (f'{{"usage": {{"input_tokens": 1}}, "prompt": "{SECRET}"}}', "no model name"),
        ('{"model": "", "usage": {"input_tokens": 1}}', "no model name"),
        (f'{{"model": "m", "choices": ["{SECRET}"]}}', "no usage object"),
        (
            f'{{"model": "m", "usage": {{"note": "{SECRET}"}}}}',
            "usage has no prompt_tokens or input_tokens",
        ),
        (
            f'{{"model": "m", "usage": {{"input_tokens": "{SECRET}"}}}}',
            "usage.input_tokens is not a token count",
        ),
        (
            '{"model": "m", "usage": {"input_tokens": -1}}',
            "usage.input_tokens is not a token count",
        ),
        (
            '{"model": "m", "usage": {"input_tokens": 1.0}}',
            "usage.input_tokens is not a token count",
        ),
        (
            '{"model": "m", "usage": {"input_tokens": 1000000000000000000}}',
            "usage.input_tokens is not a token count",
        ),
        (
            '{"model": "m", "usage": {"prompt_tokens": null, "completion_tokens": 1}}',
            "usage has no prompt_tokens or input_tokens",
        ),
        (
            '{"model": "m", "usage": {"prompt_tokens": true}}',
            "usage.prompt_tokens is not a token count",
        ),
        (
            '{"model": "m", "usage": {"prompt_tokens": 1, "prompt_tokens_details": {"cached_tokens": 2}}}',
            "more cached tokens than input tokens",
        ),
        (
            '{"model": "m", "usage": {"prompt_tokens": 9, "cache_creation_input_tokens": 10}}',
            "more cached tokens than input tokens",
        ),
        ("[" * 100_000, "not valid JSON"),
    ],
)
def test_invalid_lines_are_reported_by_number_only(tmp_path, capsys, line, problem):
    usage = write(tmp_path, "usage.jsonl", record("example-small") + "\n" + line + "\n")
    assert run(capsys, "--rates", RATES, usage) == (2, "", f"llm-cost: {usage}:3: {problem}\n")


def test_non_utf8_input_is_reported_by_line_and_a_bom_is_ignored(tmp_path, capsys):
    usage = tmp_path / "usage.jsonl"
    usage.write_bytes(("\ufeff" + record("example-small")).encode() + b'{"model": "\xff"}\n')
    error = f"llm-cost: {usage}:2: not UTF-8 text\n"
    assert run(capsys, "--rates", RATES, str(usage)) == (2, "", error)


@pytest.mark.parametrize("text", ["", "\n \r\n"])
def test_input_without_records_is_an_error(tmp_path, capsys, text):
    usage = write(tmp_path, "usage.jsonl", text)
    error = "llm-cost: the input has no usage records\n"
    assert run(capsys, "--rates", RATES, usage) == (2, "", error)


@pytest.mark.parametrize("name", ["missing.jsonl", "."])
def test_unreadable_input_exits_two(tmp_path, monkeypatch, capsys, name):
    monkeypatch.chdir(tmp_path)
    code, out, err = run(capsys, "--rates", RATES, name)
    assert (code, out) == (2, "") and err.startswith(f"llm-cost: cannot read {name}: ")


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("as_of = 2026-01-01\n", 'currency must be a name such as "USD"'),
        ('currency = " "\nas_of = 2026-01-01\n', 'currency must be a name such as "USD"'),
        (
            'currency = "USD"\nas_of = "2026-01-01"\n',
            "as_of must be a date such as 2026-01-31, without quotes",
        ),
        (
            'currency = "USD"\nas_of = 2026-01-01T00:00:00\n',
            "as_of must be a date such as 2026-01-31, without quotes",
        ),
        (CARD, "no [models.NAME] tables"),
        (CARD + "models.m = 3\n", "models.m must be a table"),
        (CARD + "[models.m]\ninput = 1\n", "models.m has no output price"),
        (CARD + '[models."m-1.5"]\noutput = 1\n', "models.m-1.5 has no input price"),
        (
            CARD + "[models.m]\ninput = -1\noutput = 1\n",
            "models.m.input must be a number, 0 or more",
        ),
        (
            CARD + "[models.m]\ninput = nan\noutput = 1\n",
            "models.m.input must be a number, 0 or more",
        ),
        (
            CARD + "[models.m]\ninput = inf\noutput = 1\n",
            "models.m.input must be a number, 0 or more",
        ),
        (CARD + "[models.m]\ninput = 1e31\noutput = 1\n", "models.m.input is out of range"),
        (CARD + "[models.m]\ninput = 1\noutput = 1e-31\n", "models.m.output is out of range"),
        (CARD + "[models.m]\ninput = 1e-999999999999999999999\n", "a number is out of range"),
        (CARD + f"[models.m]\ninput = {'9' * 5000}\n", "a number is out of range"),
        (
            CARD + '[models.m]\ninput = "1"\noutput = 1\n',
            "models.m.input must be a number, 0 or more",
        ),
        (
            CARD + "[models.m]\ninput = 1\noutput = 1\ncache_write = true\n",
            "models.m.cache_write must be a number, 0 or more",
        ),
    ],
)
def test_invalid_rate_cards_exit_two(tmp_path, capsys, text, problem):
    rates = write(tmp_path, "rates.toml", text)
    usage = write(tmp_path, "usage.jsonl", record("m"))
    assert run(capsys, "--rates", rates, usage) == (2, "", f"llm-cost: {rates}: {problem}\n")


def test_unreadable_rate_cards_exit_two(tmp_path, capsys):
    usage = write(tmp_path, "usage.jsonl", record("m"))
    duplicate = write(tmp_path, "duplicate.toml", 'currency = "USD"\ncurrency = "EUR"\n')
    code, _, err = run(capsys, "--rates", duplicate, usage)
    assert code == 2 and err.startswith(f"llm-cost: {duplicate}: ") and "line 2" in err
    binary = tmp_path / "binary.toml"
    binary.write_bytes(b'currency = "\xff"\n')
    error = f"llm-cost: {binary} is not UTF-8 text\n"
    assert run(capsys, "--rates", str(binary), usage) == (2, "", error)
    code, _, err = run(capsys, "--rates", str(tmp_path / "missing.toml"), usage)
    assert code == 2 and err.startswith("llm-cost: cannot read ")


def test_rates_are_required(capsys):
    code, _, err = run(capsys, *USAGE)
    assert code == 2 and "--rates" in err


def test_example_rate_card_is_valid():
    rates = load_rates(Path(RATES))
    assert (rates.currency, rates.as_of) == ("USD", date(2026, 1, 1))
    assert rates.models == {
        "example-small": {"input": 1, "cached_input": Decimal("0.1"), "output": 4},
        "example-large": {"input": 10, "cached_input": 1, "cache_write": 20, "output": 40},
    }


@pytest.mark.parametrize(("budget", "code"), [("1", 0), ("0.2186766", 0), ("2.186765e-1", 3)])
def test_max_cost_compares_the_exact_total(capsys, budget, code):
    over = "llm-cost: total 0.2187 USD is over --max-cost 0.2186765 USD\n"
    expected = (code, REPORT, over if code else "")
    assert run(capsys, "--rates", RATES, "--max-cost", budget, *USAGE) == expected


def test_max_cost_shows_the_exact_total_when_rounding_hides_it(tmp_path, capsys):
    lines = record("example-small", prompt_tokens=3, prompt_tokens_details={"cached_tokens": 3})
    args = ["--rates", RATES, "--max-cost", "1e-7", write(tmp_path, "usage.jsonl", lines)]
    over = "llm-cost: total 0.0000003 USD is over --max-cost 0.0000001 USD\n"
    code, _, err = run(capsys, *args)
    assert (code, err) == (3, over)


def test_max_cost_follows_the_report_even_when_stdout_is_closed():
    command = [sys.executable, "-m", "llm_cost_calculator.cli", "--rates", RATES, *USAGE]
    command += ["--max-cost", "0.1"]
    over = "llm-cost: total 0.2187 USD is over --max-cost 0.1 USD\n"
    done = subprocess.run(
        command, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60
    )
    assert (done.returncode, done.stdout.decode()) == (3, REPORT + over)
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb") as pipe:
        done = subprocess.run(command, check=False, stdout=pipe, stderr=subprocess.PIPE, timeout=60)
    assert (done.returncode, done.stderr.decode()) == (3, over)


@pytest.mark.parametrize(
    ("budget", "problem"),
    [
        ("-1", "must be a number, 0 or more"),
        ("nan", "must be a number, 0 or more"),
        ("inf", "must be a number, 0 or more"),
        ("ten", "must be a number, 0 or more"),
        ("", "must be a number, 0 or more"),
        ("1e31", "is out of range"),
        ("1e-999999999", "is out of range"),
    ],
)
def test_max_cost_must_be_an_amount(capsys, budget, problem):
    code, out, err = run(capsys, "--rates", RATES, "--max-cost", budget, *USAGE)
    assert (code, out) == (2, "") and f"--max-cost: {problem}" in err


def test_group_by_prices_each_row_per_model(tmp_path, capsys):
    records = [
        ("example-small", 500_000, {"team": "search"}),
        ("example-large", 100_000, {"team": "search"}),
        ("example-small", 2_000_000, {"team": 7}),
        ("example-small", 1_000_000, {"team": "7"}),
        ("example-small", 250_000, None),
    ]
    lines = "".join(
        json.dumps({"model": model, "usage": {"input_tokens": count}, "metadata": metadata}) + "\n"
        for model, count, metadata in records
    )
    args = ["--rates", RATES, "--group-by", "metadata.team", write(tmp_path, "usage.jsonl", lines)]
    code, out, err = run(capsys, *args)
    assert (code, err) == (0, "")
    assert out.splitlines()[1:] == [
        "metadata.team  requests      input  cached  cache write  output    cost",
        "(none)                1    250,000       0            0       0  0.2500",
        "7                     2  3,000,000       0            0       0  3.0000",
        "search                2    600,000       0            0       0  1.5000",
        "total                 5  3,850,000       0            0       0  4.7500",
    ]
    assert run(capsys, *args, "--max-cost", "4.7")[0] == 3


def test_group_by_counts_unknown_models_across_rows(tmp_path, capsys):
    lines = json.dumps({"model": "mystery", "usage": {"input_tokens": 1}, "job": "a"}) + "\n"
    lines += json.dumps({"model": "mystery", "usage": {"input_tokens": 1}, "job": "b"}) + "\n"
    usage = write(tmp_path, "usage.jsonl", lines)
    error = f"llm-cost: {RATES} has no price for model mystery (2 records)\n"
    assert run(capsys, "--rates", RATES, "--group-by", "job", usage) == (1, "", error)


@pytest.mark.parametrize("value", [[{"role": "user", "content": SECRET}], {"text": SECRET}, True])
def test_group_by_only_prints_strings_and_numbers(tmp_path, capsys, value):
    line = json.dumps({"model": "example-small", "usage": {"input_tokens": 1}, "tags": value})
    usage = write(tmp_path, "usage.jsonl", record("example-small") + line + "\n")
    error = f"llm-cost: {usage}:2: tags is not a string or a whole number\n"
    assert run(capsys, "--rates", RATES, "--group-by", "tags", usage) == (2, "", error)


def test_group_by_values_are_printed_without_control_characters(tmp_path, capsys):
    line = json.dumps({"model": "example-small", "usage": {"input_tokens": 1}, "job": "a\u001b[2J"})
    args = ["--rates", RATES, "--group-by", "job", write(tmp_path, "usage.jsonl", line + "\n")]
    code, out, _ = run(capsys, *args)
    assert code == 0 and out.splitlines()[2].startswith("a[2J ")


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("", "must be a field name such as metadata.team"),
        ("metadata.", "must be a field name such as metadata.team"),
        ("instructions", "instructions can hold prompts, which are never printed"),
        ("request.messages", "request.messages can hold prompts, which are never printed"),
    ],
)
def test_group_by_needs_a_field_that_holds_no_prompts(capsys, name, problem):
    code, out, err = run(capsys, "--rates", RATES, "--group-by", name, *USAGE)
    assert (code, out) == (2, "") and err.endswith(f"argument --group-by: {problem}\n")


def test_json_output_has_exact_costs(capsys):
    code, out, err = run(capsys, "--rates", RATES, "--json", *USAGE)
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "as_of": "2026-01-01",
        "currency": "USD",
        "group_by": "model",
        "rows": [
            {
                "name": "example-large",
                "requests": 2,
                "input": 3319,
                "cached_input": 6000,
                "cache_write": 6000,
                "output": 1233,
                "cost": "0.20851",
            },
            {
                "name": "example-small",
                "requests": 3,
                "input": 3169,
                "cached_input": 1536,
                "cache_write": 0,
                "output": 1711,
                "cost": "0.0101666",
            },
        ],
        "total": {
            "requests": 5,
            "input": 6488,
            "cached_input": 7536,
            "cache_write": 6000,
            "output": 2944,
            "cost": "0.2186766",
        },
    }


def test_json_output_keeps_exit_codes_and_escapes_names(tmp_path, capsys):
    records = [
        {"model": "example-small", "usage": {"input_tokens": 300}, "job": "a\u001b[2J\u009b"},
        {"model": "example-small", "usage": {"input_tokens": 100_000_000}, "job": "b"},
    ]
    lines = "".join(json.dumps(line) + "\n" for line in records)
    usage = write(tmp_path, "usage.jsonl", lines)
    args = ["--json", "--group-by", "job", "--max-cost", "100", usage]
    code, out, err = run(capsys, "--rates", RATES, *args)
    assert (code, err) == (3, "llm-cost: total 100.0003 USD is over --max-cost 100 USD\n")
    assert "\x1b" not in out and "\x9b" not in out
    report = json.loads(out)
    assert report["group_by"] == "job"
    rows = [(row["name"], row["cost"]) for row in report["rows"]]
    assert rows == [("a\u001b[2J\u009b", "0.0003"), ("b", "100")]
    assert report["total"]["cost"] == "100.0003"
    code, out, _ = run(capsys, "--rates", RATES, "--json", write(tmp_path, "x.jsonl", record("x")))
    assert (code, out) == (1, "")
