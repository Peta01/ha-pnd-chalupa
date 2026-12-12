from datetime import UTC, date, datetime, timedelta

import pytest

from conftest import pnd, storage


def payload(labels_values, elm="1000000001"):
    return {
        "hasData": True,
        "size": len(labels_values),
        "columns": [{"id": "1000", "name": "Datum", "unit": None},
                    {"id": "1001", "name": f"+A/{elm}", "unit": "kW"}],
        "values": [{"1000": {"v": lab}, "1001": v} for lab, v in labels_values],
    }


def day_labels(day: date, n: int):
    """Popisky konců intervalů pro běžný den: 00:15 .. 24:00."""
    out = []
    for i in range(1, n + 1):
        m = 15 * i
        out.append(f"{day:%d.%m.%Y} {m // 60:02d}:{m % 60:02d}")
    return out


def test_normal_day():
    d = date(2026, 12, 10)
    labs = day_labels(d, 96)
    vals = [{"v": "1,885", "s": 32}] * 95 + [{"v": None, "s": 64}]
    res = pnd.parse_values(payload(list(zip(labs, vals))), d, d + timedelta(days=1))
    assert len(res) == 96
    # 00:00–00:15 místního času = 23:00 UTC předchozího dne (zima, UTC+1)
    assert res[0].start == datetime(2026, 12, 9, 23, 0, tzinfo=UTC)
    assert res[0].kwh == pytest.approx(1.885 * 0.25)
    assert res[0].status == 32
    assert labs[-1].endswith("24:00")
    assert res[-1].start == datetime(2026, 12, 10, 22, 45, tzinfo=UTC)
    assert res[-1].kwh is None and res[-1].status == 64


def test_label_24_00_is_next_midnight():
    assert pnd._parse_label("10.12.2026 24:00") == datetime(2026, 12, 11, 0, 0)


@pytest.mark.parametrize("day,n", [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100)])
def test_dst_days_sequential(day, n):
    vals = [{"v": "1", "s": 32}] * n
    res = pnd.parse_values(payload([("x", v) for v in vals]), day, day + timedelta(days=1))
    assert len(res) == n
    starts = [r.start for r in res]
    assert all(b - a == pnd.QUARTER for a, b in zip(starts, starts[1:]))
    assert starts[0] == pnd.local_midnight_utc(day)
    assert starts[-1] + pnd.QUARTER == pnd.local_midnight_utc(day + timedelta(days=1))


def test_fallback_to_labels_when_count_differs():
    d = date(2026, 12, 10)
    labs = day_labels(d, 96)[:4]  # jen 4 hodnoty místo 96
    res = pnd.parse_values(payload([(lab, {"v": "2", "s": 32}) for lab in labs]),
                           d, d + timedelta(days=1))
    assert [r.start.minute for r in res] == [0, 15, 30, 45]
    assert res[0].start == datetime(2026, 12, 9, 23, 0, tzinfo=UTC)


def test_october_repeated_hour_by_labels():
    d = date(2026, 10, 25)
    labs = ["25.10.2026 02:45", "25.10.2026 02:15", "25.10.2026 02:30"]
    res = pnd.parse_values(payload([(lab, {"v": "1", "s": 32}) for lab in labs]),
                           d, d + timedelta(days=1))
    # 02:45 CEST (00:45 UTC) -> 02:15 se opakuje jako CET (01:15 UTC)
    assert [r.start + pnd.QUARTER for r in res] == [
        datetime(2026, 10, 25, 0, 45, tzinfo=UTC),
        datetime(2026, 10, 25, 1, 15, tzinfo=UTC),
        datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
    ]


def test_no_data():
    assert pnd.parse_values({"hasData": False}, date(2026, 1, 1), date(2026, 1, 2)) == []


def test_decimal_formats():
    assert pnd._to_float("1 234,5") == 1234.5
    assert pnd._to_float("") is None


def test_month_chunks():
    assert pnd.month_chunks(date(2026, 11, 20), date(2027, 1, 5)) == [
        (date(2026, 11, 20), date(2026, 12, 1)),
        (date(2026, 12, 1), date(2027, 1, 1)),
        (date(2027, 1, 1), date(2027, 1, 5)),
    ]
    assert pnd.month_chunks(date(2026, 12, 12), date(2026, 12, 12)) == []


def _q(h, m, kwh, s=32):
    return pnd.Interval(datetime(2026, 12, 10, h, m, tzinfo=UTC), kwh, s)


def test_store(tmp_path):
    st = storage.IntervalStore(str(tmp_path / "t.sqlite3"))
    st.init()
    elm = "1"
    st.upsert(elm, [_q(10, 0, 1.0), _q(10, 15, 1.0), _q(10, 30, 1.0, 16), _q(10, 45, None, 64)])
    # opakovaný zápis přepíše (odhad -> měření), nevznikne duplicita
    st.upsert(elm, [_q(10, 30, 2.0)])
    assert st.last_end(elm) == datetime(2026, 12, 10, 10, 45, tzinfo=UTC)
    t = lambda h, m: datetime(2026, 12, 10, h, m, tzinfo=UTC)  # noqa: E731
    assert st.sum_between(elm, t(10, 0), t(11, 0)) == pytest.approx(4.0)
    # 10:05–10:20: 10 min z 1. čtvrthodiny + 5 min z 2.
    assert st.sum_overlap(elm, t(10, 5), t(10, 20)) == pytest.approx(10 / 15 + 5 / 15)
    base, hours = st.hourly_since(elm, t(10, 15))
    assert base == pytest.approx(1.0)
    assert hours == [(t(10, 0), pytest.approx(3.0))]


class _H:
    def __init__(self, *cookies):
        self._c = list(cookies)

    def getall(self, _name, _default=None):
        return self._c


def test_cookie_store_weblogic_and_paths():
    from yarl import URL
    st = pnd.CookieStore()
    pnd_url = URL("https://pnd.cezdistribuce.cz/cezpnd2/login/oauth2/code/x")
    st.update(pnd_url, _H(
        "JSESSIONID=AbC!-123456!789; path=/cezpnd2; secure; HttpOnly",
        "TS_userip=x; Path=/; Domain=.cez.cz",          # cizí doména -> zahodit
        "BIGip=1; path=/",
    ))
    st.update(URL("https://mepas.cez.cz/cas/login"), _H("JSESSIONID=cas1; Path=/cas"))
    h = st.header(URL("https://pnd.cezdistribuce.cz/cezpnd2/external/data"))
    assert h == "JSESSIONID=AbC!-123456!789; BIGip=1"  # hodnota beze změny, delší cesta první
    assert st.header(URL("https://mepas.cez.cz/cas/oidc/x")) == "JSESSIONID=cas1"
    # nová hodnota přepíše starou, Max-Age=0 smaže
    st.update(pnd_url, _H("JSESSIONID=new; path=/cezpnd2", "BIGip=; Max-Age=0; path=/"))
    assert st.header(URL("https://pnd.cezdistribuce.cz/cezpnd2/")) == "JSESSIONID=new"


def test_cookie_store_default_path():
    from yarl import URL
    st = pnd.CookieStore()
    st.update(URL("https://h.cz/a/b/c"), _H("x=1"))
    assert st.header(URL("https://h.cz/a/b/d")) == "x=1"
    assert st.header(URL("https://h.cz/a/z")) is None
