from datetime import UTC, datetime

import pytest
import yaml

from conftest import PKG_DIR, pnd, tariff

CFG = yaml.safe_load((PKG_DIR / "cenik_default.yaml").read_text("utf-8"))
T = tariff.Tariff(CFG)
TZ = pnd.TZ


def loc(*a):
    return datetime(*a, tzinfo=TZ)


def test_vt_boundary_quarter_weekday():
    # Po 4. 1. 2027, 07:45–08:00: VT od 07:50 -> 10 min VT
    assert T.vt_seconds(loc(2027, 1, 4, 7, 45), loc(2027, 1, 4, 8, 0)) == 600
    # celý pracovní den: 4 okna × 60 min
    assert T.vt_seconds(loc(2027, 1, 4), loc(2027, 1, 5)) == 4 * 3600


def test_vt_weekend():
    # So 2. 1. 2027, 15:00–16:00 je VT jen o víkendu
    assert T.vt_seconds(loc(2027, 1, 2, 15), loc(2027, 1, 2, 16)) == 3600
    assert T.vt_seconds(loc(2027, 1, 4, 15), loc(2027, 1, 4, 16)) == 0


def day_rows(day_start: datetime, kwh=1.0):
    s = day_start.astimezone(UTC)
    return [(s + pnd.QUARTER * i, kwh) for i in range(96)]


def test_full_day_price_matches_note():
    start, end = loc(2027, 1, 4), loc(2027, 1, 5)
    b = T.compute(day_rows(start), start, end)
    assert b.kwh == pytest.approx(96)
    assert b.kwh_vt == pytest.approx(16)  # 4 h × 4 čtvrthodiny
    assert b.kwh_nt == pytest.approx(80)
    assert b.days == pytest.approx(1)
    assert b.missing_prices == []
    # vzorec z poznámky: VT × 4,29683 + NT × 3,39653 + 1 110,63 / 31 × dny (s DPH)
    expected = 16 * 4.29683 + 80 * 3.39653 + 1110.63 / 31
    assert b.total == pytest.approx(expected, abs=0.01)


def test_partial_period_proportional():
    # 07:55–08:05: 5 min z čtvrthodiny 07:45 a 5 min z 08:00, obojí VT
    start, end = loc(2027, 1, 4, 7, 55), loc(2027, 1, 4, 8, 5)
    rows = [(loc(2027, 1, 4, 7, 45).astimezone(UTC), 1.5),
            (loc(2027, 1, 4, 8, 0).astimezone(UTC), 1.5)]
    b = T.compute(rows, start, end)
    assert b.kwh_vt == pytest.approx(1.0)
    assert b.kwh_nt == pytest.approx(0)
    assert b.days == pytest.approx(10 / (24 * 60))


def test_missing_price_reported():
    start, end = loc(2025, 12, 30), loc(2026, 1, 2)
    b = T.compute(day_rows(start), start, end)
    assert b.missing_prices == ["2025-12-30..2025-12-31"]
    # 2026 se počítá cenami 2027
    start, end = loc(2026, 12, 7), loc(2026, 12, 8)
    assert T.compute(day_rows(start), start, end).missing_prices == []


def test_dst_day_length():
    # 28. 3. 2027 (změna na letní čas) má 23 h -> pořád 1 den
    start, end = loc(2027, 3, 28), loc(2027, 3, 29)
    assert T.compute([], start, end).days == pytest.approx(1)


def test_missing_hdo_raises():
    t = tariff.Tariff({"hdo": [], "ceny": []})
    with pytest.raises(ValueError):
        t.vt_seconds(loc(2027, 1, 4), loc(2027, 1, 5))
