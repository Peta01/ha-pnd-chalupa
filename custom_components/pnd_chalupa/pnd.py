"""Klient Portálu naměřených dat (PND) ČEZ Distribuce.

Bez závislosti na Home Assistantu – jde pustit i samostatně (tools/pnd_dev.py).
Přihlášení: Apereo CAS (mepas.cez.cz) -> OIDC -> session cookies PND.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from http.cookies import CookieError, Morsel
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

TZ = ZoneInfo("Europe/Prague")
BASE = "https://pnd.cezdistribuce.cz/cezpnd2/"
DATA_URL = BASE + "external/data"
DEFINITION_URL = BASE + "external/dashboard/window/definition"
CAS_LOGIN = "mepas.cez.cz/cas/login"
ASSEMBLY_PLUS_A = -1001  # profil +A (odběr)
QUARTER = timedelta(minutes=15)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "cs,en;q=0.8"}
JSON_HEADERS = {
    **HEADERS,
    "Content-Type": "application/json;charset=UTF-8",
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://pnd.cezdistribuce.cz",
    "Referer": BASE + "external/dashboard/view",
}
TIMEOUT = aiohttp.ClientTimeout(total=60)
# znaky blokační / challenge stránky F5 BIG-IP ASM
F5_SIGNS = ("Request Rejected", "The requested URL was rejected",
            "support ID", "TSPD", "bobcmn")
BAD_CREDENTIALS = "Neplatné přihlašovací údaje"
LOGIN_ATTEMPTS = 3
MAX_HOPS = 15
REDIRECTS = (301, 302, 303, 307, 308)


class PndError(Exception):
    """Obecná chyba PND."""


class PndAuthError(PndError):
    """Špatné přihlašovací údaje."""


class PndBlockedError(PndError):
    """Odpověď vypadá jako blokace F5 WAF."""


@dataclass(frozen=True, slots=True)
class Interval:
    """Jedna čtvrthodina odběru."""

    start: datetime  # začátek intervalu, UTC
    kwh: float | None  # None = bez hodnoty (stav 64)
    status: int | None  # 32 platná, 16 náhradní?, 64 bez hodnoty


# ---------------------------------------------------------------- parsování


def local_midnight_utc(day: date) -> datetime:
    """Místní půlnoc daného dne jako UTC."""
    return datetime.combine(day, time(0), TZ).astimezone(UTC)


def _parse_label(label: str) -> datetime:
    """'10.12.2026 24:00' -> naivní místní datetime (24:00 = půlnoc dalšího dne)."""
    d, hm = label.split(" ")
    h, m = (int(x) for x in hm.split(":"))
    day = datetime.strptime(d, "%d.%m.%Y")
    return day + timedelta(hours=h, minutes=m)


def _to_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    return float(str(raw).replace("\xa0", "").replace(" ", "").replace(",", "."))


def _value_column(payload: dict[str, Any]) -> tuple[str, str]:
    """Najde id sloupce s časem a s hodnotou +A."""
    cols = payload.get("columns") or []
    time_col = next((c["id"] for c in cols if c.get("name") == "Datum"), "1000")
    value_col = next(
        (c["id"] for c in cols if str(c.get("name", "")).startswith("+A")), None
    ) or next((c["id"] for c in cols if c["id"] != time_col), None)
    if value_col is None:
        raise PndError(f"V odpovědi PND chybí sloupec s hodnotou: {cols}")
    return time_col, value_col


def parse_values(payload: dict[str, Any], day_from: date, day_to: date) -> list[Interval]:
    """Převede odpověď external/data na čtvrthodiny (začátky v UTC).

    Hodnota je průměrný výkon v kW za čtvrthodinu -> kWh = kW * 0,25.
    Čas v odpovědi je KONEC intervalu. Pokud sedí počet hodnot s délkou
    rozsahu (i přes přechod letní/zimní čas: 92/100 čtvrthodin), bere se
    pořadí; jinak se čas čte z popisku.
    """
    if not payload.get("hasData"):
        return []
    values = payload.get("values") or []
    time_col, value_col = _value_column(payload)
    start_utc = local_midnight_utc(day_from)
    expected = int((local_midnight_utc(day_to) - start_utc) / QUARTER)
    sequential = len(values) == expected
    if not sequential:
        _LOGGER.warning("PND vrátilo %s hodnot, čekáno %s – čtu časy z popisků",
                        len(values), expected)

    out: list[Interval] = []
    prev_end: datetime | None = None
    for i, row in enumerate(values):
        cell = row.get(value_col) or {}
        if sequential:
            end = start_utc + QUARTER * (i + 1)
        else:
            naive = _parse_label(row[time_col]["v"])
            end = naive.replace(tzinfo=TZ).astimezone(UTC)
            if prev_end is not None and end <= prev_end:  # zopakovaná hodina v říjnu
                end = naive.replace(tzinfo=TZ, fold=1).astimezone(UTC)
            prev_end = end
        kw = _to_float(cell.get("v"))
        out.append(Interval(
            start=end - QUARTER,
            kwh=None if kw is None else round(kw * 0.25, 6),
            status=cell.get("s"),
        ))
    return out


def month_chunks(day_from: date, day_to: date) -> list[tuple[date, date]]:
    """Rozdělí [od, do) na kusy po kalendářních měsících."""
    chunks = []
    cur = day_from
    while cur < day_to:
        nxt = (cur.replace(day=1) + timedelta(days=32)).replace(day=1)
        end = min(nxt, day_to)
        chunks.append((cur, end))
        cur = end
    return chunks


# ------------------------------------------------------------------- klient


class PndClient:
    """Asynchronní klient PND. Session musí mít vlastní cookie jar."""

    def __init__(self, session: aiohttp.ClientSession, username: str, password: str) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._logged_in = False

    @staticmethod
    def _check_f5(text: str, step: str) -> None:
        hits = [k for k in F5_SIGNS if k in text]
        if hits:
            raise PndBlockedError(f"{step}: odpověď vypadá jako blokace F5 WAF ({hits})")

    async def login(self) -> None:
        """Přihlášení přes CAS. Při výpadku spojení zkusí celý tok znovu."""
        self._session.cookie_jar.clear()
        last: Exception | None = None
        for attempt in range(1, LOGIN_ATTEMPTS + 1):
            try:
                await self._login_once()
                self._logged_in = True
                return
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as err:
                last = err
                _LOGGER.debug("PND login pokus %s: %r", attempt, err)
                self._session.cookie_jar.clear()
                await asyncio.sleep(3 * attempt)
        raise PndError(f"Přihlášení do PND selhalo ({LOGIN_ATTEMPTS}×): {last!r}")

    def _store_missing_cookies(self, r: aiohttp.ClientResponse) -> tuple[list[str], list[str]]:
        """Ověří, že cookies z odpovědi jsou v jaru s novou hodnotou; jinak je doplní.

        aiohttp (Python 3.14) některé Set-Cookie zahodí – typicky novou JSESSIONID
        PND po přihlášení – a pak vznikne smyčka PND <-> CAS.
        Vrací (názvy nastavovaných cookies, názvy doplněných ručně).
        """
        host = (r.url.host or "").lower()
        seen, fixed = [], []
        for raw in r.headers.getall("Set-Cookie", []):
            first, *attrs = raw.split(";")
            name, _, value = first.partition("=")
            name, value = name.strip(), value.strip()
            if not name:
                continue
            opts = {}
            for a in attrs:
                k, _, v = a.strip().partition("=")
                if k.lower() in ("path", "domain"):
                    opts[k.lower()] = v.strip()
            domain = opts.get("domain", "").lstrip(".").lower()
            if domain and host != domain and not host.endswith("." + domain):
                continue  # cizí doména (např. .cez.cz z cezdistribuce.cz) – prohlížeč ji taky zahodí
            seen.append(name)
            want_domain = domain or host
            ok = any(
                c.key == name and value in (c.value, c.coded_value)
                and (c["domain"] or "").lstrip(".").lower() in (want_domain, "")
                for c in self._session.cookie_jar
            )
            if ok or not value:
                continue
            fixed.append(name)
            try:
                m: Morsel = Morsel()
                m.set(name, value, value)
                for k, v in opts.items():
                    m[k] = v
                self._session.cookie_jar.update_cookies({name: m}, response_url=r.url)
            except (CookieError, ValueError) as err:
                _LOGGER.warning("PND: cookie %s nelze uložit: %s", name, err)
        return seen, fixed

    async def _follow(self, method: str, url: URL | str, data: Any = None
                      ) -> tuple[int, URL, str]:
        """Ruční sledování přesměrování (Location beze změny kódování, jako requests)."""
        url = URL(url) if isinstance(url, str) else url
        chain: list[str] = []
        for _ in range(MAX_HOPS):
            async with self._session.request(
                method, url, data=data, headers=HEADERS,
                allow_redirects=False, timeout=TIMEOUT,
            ) as r:
                seen, fixed = self._store_missing_cookies(r)
                hop = f"{r.status} {method} {url.host}{url.path}"
                if seen:
                    hop += f" set={seen}"
                if fixed:
                    hop += f" doplněno={fixed}"
                chain.append(hop)
                _LOGGER.debug("PND %s", hop)
                if r.status not in REDIRECTS:
                    return r.status, r.url, await r.text()
                loc = URL(r.headers.get("Location", ""), encoded=True)
                url = loc if loc.is_absolute() else r.url.join(loc)
                if r.status in (301, 302, 303):
                    method, data = "GET", None
        raise PndError(f"Příliš mnoho přesměrování: {chain}")

    async def _login_once(self) -> None:
        # 1) PND -> OIDC -> CAS přihlašovací formulář
        _status, form_url, text = await self._follow("GET", BASE)
        self._check_f5(text, "CAS formulář")
        if CAS_LOGIN not in str(form_url):
            raise PndError(f"PND nepřesměrovalo na CAS login, ale na {form_url.with_query(None)}")
        m = re.search(r'name="execution"\s+value="([^"]+)"', text)
        if not m:
            raise PndError("Ve formuláři CAS chybí token 'execution'")

        # 2) odeslání formuláře; redirecty CAS -> callback -> PND
        form = {
            "username": self._username,
            "password": self._password,
            "execution": unescape(m.group(1)),
            "_eventId": "submit",
            "geolocation": "",
        }
        status, final, text = await self._follow("POST", form_url, data=form)
        if BAD_CREDENTIALS in text:
            raise PndAuthError("CAS: neplatné přihlašovací údaje")
        self._check_f5(text, "CAS přihlášení")
        if final.host != "pnd.cezdistribuce.cz":
            raise PndError(f"Po přihlášení jsme skončili na {final.with_query(None)} "
                           f"(HTTP {status})")

    async def _json(self, method: str, url: str, body: Any = None) -> Any:
        """Volání JSON API; při ztrátě session se jednou přihlásí znovu."""
        for retry in (False, True):
            if not self._logged_in:
                await self.login()
            headers = JSON_HEADERS if body is not None else {
                k: v for k, v in JSON_HEADERS.items() if k != "Content-Type"}
            async with self._session.request(
                method, url, json=body, headers=headers,
                allow_redirects=False, timeout=TIMEOUT,
            ) as r:
                ctype = r.headers.get("Content-Type", "")
                text = await r.text()
                where = url.removeprefix(BASE)
                _LOGGER.debug("PND %s %s -> %s %s (%s B)", method, where, r.status,
                              ctype, len(text))
                if r.status in (301, 302, 303, 307, 308, 401):
                    # session vypršela -> přihlásit znovu
                    self._logged_in = False
                    if retry:
                        loc = r.headers.get("Location", "").split("?")[0]
                        raise PndError(f"{where}: HTTP {r.status} -> {loc} i po přihlášení")
                    continue
                self._check_f5(text, where)
                if r.status >= 400:
                    raise PndError(f"{where}: HTTP {r.status} {ctype} {text[:200]!r}")
                try:
                    return json.loads(text)
                except ValueError as err:
                    raise PndError(f"{where}: HTTP {r.status} {ctype}, není JSON: "
                                   f"{text[:200]!r}") from err
        raise AssertionError("unreachable")

    async def definition(self) -> Any:
        """Seznam sestav, množin a elektroměrů účtu."""
        return await self._json("GET", DEFINITION_URL)

    async def fetch_raw(self, elm: str, day_from: date, day_to: date) -> dict[str, Any]:
        fmt = "%d.%m.%Y 00:00"
        body = {
            "format": "table", "idAssembly": ASSEMBLY_PLUS_A, "idDeviceSet": None,
            "intervalFrom": day_from.strftime(fmt), "intervalTo": day_to.strftime(fmt),
            "compareFrom": None, "opmId": None, "electrometerId": elm,
        }
        return await self._json("POST", DATA_URL, body)

    async def fetch(self, elm: str, day_from: date, day_to: date) -> list[Interval]:
        """Čtvrthodiny +A pro dny [day_from, day_to)."""
        payload = await self.fetch_raw(elm, day_from, day_to)
        return parse_values(payload, day_from, day_to)
