from __future__ import annotations

import pytest

from shadowdesk.fx import FxError, StaticFx, at_ts, build_fx


def test_csv_fx_loads_dated_rates_and_converts_at_two_dates(tmp_path):
    csv_path = tmp_path / "fx.csv"
    csv_path.write_text(
        "date,pair,rate\n2024-01-02,USDINR,83.2\n2024-07-01,USDINR,84.0\n",
        encoding="utf-8",
    )

    fx = StaticFx.load_csv(csv_path)
    assert isinstance(fx, StaticFx)
    assert fx.source == "fx.csv"
    assert fx.rate("USD", "INR", at_ts("2024-03-15T00:00:00Z")) == 83.2
    assert fx.rate("USD", "INR", at_ts("2024-08-01T00:00:00Z")) == 84.0
    assert fx.rate("INR", "USD", at_ts("2024-08-01T00:00:00Z")) == pytest.approx(1.0 / 84.0)
    with pytest.raises(FxError):
        fx.rate("USD", "INR", at_ts("2023-12-31T00:00:00Z"))


def test_build_fx_selects_format_from_suffix_or_fx_format(tmp_path):
    csv_content = "date,pair,rate\n2024-01-02,USDINR,83.2\n"
    (tmp_path / "rates.csv").write_text(csv_content, encoding="utf-8")
    (tmp_path / "rates.txt").write_text(csv_content, encoding="utf-8")
    (tmp_path / "as_yaml.csv").write_text("rates:\n  USDINR: 82.5\n", encoding="utf-8")

    from_suffix = build_fx({"path": "rates.csv"}, lambda p: tmp_path / p)
    assert isinstance(from_suffix, StaticFx)
    assert from_suffix.rate("USD", "INR", at_ts("2024-02-01T00:00:00Z")) == 83.2

    from_format = build_fx({"path": "rates.txt", "format": "csv"}, lambda p: tmp_path / p)
    assert isinstance(from_format, StaticFx)
    assert from_format.rate("USD", "INR", at_ts("2024-02-01T00:00:00Z")) == 83.2

    yaml_override = build_fx({"path": "as_yaml.csv", "format": "yaml"}, lambda p: tmp_path / p)
    assert yaml_override.rate("USD", "INR", at_ts("2024-02-01T00:00:00Z")) == 82.5

    with pytest.raises(ValueError, match="unsupported fx format"):
        build_fx({"path": "rates.csv", "format": "toml"}, lambda p: tmp_path / p)


@pytest.mark.parametrize(
    ("body", "line_no", "snippet"),
    [
        ("date,pair\n2024-01-02,USDINR\n", 1, "missing columns"),
        ("date,pair,rate\n2024-01-02,USDINR,83.2\nnot-a-date,EURUSD,1.1\n", 3, "invalid date"),
        ("date,pair,rate\n2024-01-02,USDINR,83.2\n2024-01-03,EURUSD,abc\n", 3, "invalid rate"),
        (
            "date,pair,rate\n2024-01-02,USDINR,83.2\n2024-01-03,EURUSD,1.1\n2024-01-04,USDJPY,0\n",
            4,
            "finite and > 0",
        ),
        (
            "date,pair,rate\n2024-01-02,USDINR,83.2\n2024-01-03,EURUSD\n",
            3,
            "expected 3 columns, got 2",
        ),
        (
            "date,pair,rate\n2024-01-02,USDINR,1,083.2\n",
            2,
            "expected 3 columns, got 4",
        ),
        (
            "date,pair,rate\n2024-01-02,USD/INR,83.2\n",
            2,
            "invalid currency pair",
        ),
    ],
)
def test_csv_bad_rows_report_line_numbers(tmp_path, body, line_no, snippet):
    csv_path = tmp_path / "bad.csv"
    csv_path.write_text(body, encoding="utf-8")

    with pytest.raises(ValueError, match=rf":{line_no}:.*{snippet}"):
        StaticFx.load_csv(csv_path)


def test_csv_duplicate_currency_pair(tmp_path):
    multi_date = tmp_path / "multi_date.csv"
    multi_date.write_text(
        "date,pair,rate\n2024-07-01,USDINR,84.0\n2024-01-02,USDINR,83.2\n",
        encoding="utf-8",
    )
    fx = StaticFx.load_csv(multi_date)
    assert fx.rate("USD", "INR", at_ts("2024-02-01T00:00:00Z")) == 83.2
    assert fx.rate("USD", "INR", at_ts("2024-07-01T00:00:00Z")) == 84.0

    dup_same_date = tmp_path / "dup.csv"
    dup_same_date.write_text(
        "date,pair,rate\n2024-01-02,USDINR,83.2\n2024-01-02,EURUSD,1.1\n2024-01-02,USDINR,83.5\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r":4:.*duplicate currency pair USDINR on 2024-01-02"):
        StaticFx.load_csv(dup_same_date)


def test_csv_empty_file(tmp_path):
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match=r":1:.*empty FX CSV file"):
        StaticFx.load_csv(empty)

    header_only = tmp_path / "header_only.csv"
    header_only.write_text("date,pair,rate\n", encoding="utf-8")
    fx = StaticFx.load_csv(header_only)
    assert fx.rate("USD", "USD", at_ts("2024-01-02T00:00:00Z")) == 1.0
    with pytest.raises(FxError):
        fx.rate("USD", "INR", at_ts("2024-01-02T00:00:00Z"))
