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


class CookieStore:
    """Jednoduché úložiště cookies ve stylu prohlížeče (doména + cesta).

    Hodnoty se posílají přesně tak, jak přišly. Úložiště v aiohttp v HA (Python 3.14)
    session cookie PND (WebLogic JSESSIONID) zpět neposílalo -> smyčka PND <-> CAS.
    Session pro PndClient proto musí mít aiohttp.DummyCookieJar.
    """

    def __init__(self) -> None:
        # (doména, jen_host, cesta, název) -> hodnota
        self._c: dict[tuple[str, bool, str, str], str] = {}

    def clear(self) -> None:
        self._c.clear()

    def __len__(self) -> int:
        return len(self._c)

    @staticmethod
    def _default_path(path: str) -> str:
        if not path.startswith("/") or path.count("/") <= 1:
            return "/"
        return path[: path.rindex("/")]

    def update(self, url: URL, headers: Any) -> list[str]:
        """Uloží Set-Cookie z odpovědi. Vrací názvy uložených cookies."""
        host = (url.host or "").lower()
        names = []
        for raw in headers.getall("Set-Cookie", []):
            first, *attrs = raw.split(";")
            name, _, value = first.partition("=")
            name, value = name.strip(), value.strip()
            if not name:
                continue
            opts: dict[str, str] = {}
            for a in attrs:
                k, _, v = a.strip().partition("=")
                opts[k.strip().lower()] = v.strip()
            domain = opts.get("domain", "").lstrip(".").lower()
            if domain and host != domain and not host.endswith("." + domain):
                continue  # cizí doména (např. .cez.cz z cezdistribuce.cz) – prohlížeč ji zahodí
            path = opts.get("path") or self._default_path(url.path)
            key = (domain or host, not domain, path, name)
            max_age = opts.get("max-age", "")
            if max_age.lstrip("-").isdigit() and int(max_age) <= 0:
                self._c.pop(key, None)
                continue
            self._c[key] = value
            names.append(name)
        return names

    def header(self, url: URL) -> str | None:
        """Hodnota hlavičky Cookie pro požadavek (delší cesta dřív, jako prohlížeč)."""
        host = (url.host or "").lower()
        path = url.path or "/"
        items = []
        for (domain, host_only, cpath, name), value in self._c.items():
            if host_only:
                if host != domain:
                    continue
            elif host != domain and not host.endswith("." + domain):
                continue
            if not (path == cpath or cpath == "/" or path.startswith(cpath.rstrip("/") + "/")):
                continue
            items.append((len(cpath), name, value))
        items.sort(key=lambda x: -x[0])
        return "; ".join(f"{n}={v}" for _, n, v in items) or None


class PndClient:
    """Asynchronní klient PND. Session má mít aiohttp.DummyCookieJar (cookies řeší CookieStore)."""

    def __init__(self, session: aiohttp.ClientSession, username: str, password: str) -> None:
        self._session = session
        self._cookies = CookieStore()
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
        self._cookies.clear()
        last: Exception | None = None
        for attempt in range(1, LOGIN_ATTEMPTS + 1):
            try:
                await self._login_once()
                self._logged_in = True
                return
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as err:
                last = err
                _LOGGER.debug("PND login pokus %s: %r", attempt, err)
                self._cookies.clear()
                await asyncio.sleep(3 * attempt)
        raise PndError(f"Přihlášení do PND selhalo ({LOGIN_ATTEMPTS}×): {last!r}")

    def _headers(self, url: URL, base: dict[str, str]) -> dict[str, str]:
        cookie = self._cookies.header(url)
        return {**base, "Cookie": cookie} if cookie else dict(base)

    async def _follow(self, method: str, url: URL | str, data: Any = None
                      ) -> tuple[int, URL, str]:
        """Ruční sledování přesměrování (Location beze změny kódování, jako requests)."""
        url = URL(url) if isinstance(url, str) else url
        chain: list[str] = []
        for _ in range(MAX_HOPS):
            sent = self._headers(url, HEADERS).get("Cookie", "")
            async with self._session.request(
                method, url, data=data, headers=self._headers(url, HEADERS),
                allow_redirects=False, timeout=TIMEOUT,
            ) as r:
                seen = self._cookies.update(r.url, r.headers)
                hop = f"{r.status} {method} {url.host}{url.path}"
                hop += f" sent={[c.split('=')[0] for c in sent.split('; ') if c]}"
                if seen:
                    hop += f" set={seen}"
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
            base = JSON_HEADERS if body is not None else {
                k: v for k, v in JSON_HEADERS.items() if k != "Content-Type"}
            target = URL(url)
            async with self._session.request(
                method, target, json=body, headers=self._headers(target, base),
                allow_redirects=False, timeout=TIMEOUT,
            ) as r:
                self._cookies.update(r.url, r.headers)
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
