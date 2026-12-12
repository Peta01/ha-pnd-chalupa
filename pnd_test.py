"""Test prihlaseni do PND CEZ Distribuce (Apereo CAS) a stazeni 1 dne dat chalupy.

Spusteni (Windows PowerShell):
    pip install requests
    $env:PND_USER = "tvuj@email.cz"
    $env:PND_PASS = "heslo"
    $env:PND_ELM = "cislo elektromeru"
    python pnd_test.py              # predevcirem (D-2)
    python pnd_test.py 2026-12-10   # konkretni den
    python pnd_test.py --waf        # jen test pruchodu F5/CAS, bez udaju

Heslo se nikam neuklada, bere se jen z promenne prostredi.
"""
import os
import re
import sys
import time
from datetime import date, timedelta
from html import unescape

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

PND = "https://pnd.cezdistribuce.cz/cezpnd2/"
DATA_URL = PND + "external/data"
ELM_CHALUPA = os.environ.get("PND_ELM", "")  # cislo elektromeru z PND
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
# znaky blokacni / challenge stranky F5 BIG-IP ASM
F5_SIGNS = ("Request Rejected", "The requested URL was rejected",
            "support ID", "TSPD", "bobcmn")


def new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "cs,en;q=0.8"})
    # F5 obcas zavre spojeni bez odpovedi -> opakovat (jen GET, POST ne)
    retry = Retry(total=3, connect=3, read=3, backoff_factor=1,
                  allowed_methods=frozenset({"GET"}))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


def check_f5(r: requests.Response, step: str):
    hits = [k for k in F5_SIGNS if k in r.text]
    if hits:
        sys.exit(f"{step}: odpoved vypada jako blokace F5 WAF ({hits}).")


def open_cas(s: requests.Session) -> tuple[str, str]:
    """PND -> OIDC -> CAS login stranka. Vraci (url formulare, execution)."""
    r = s.get(PND, timeout=30)
    for h in r.history:
        print(f"      redirect {h.status_code} {h.url.split('?')[0]}")
    print(f"[1] GET PND -> {r.status_code} {r.url.split('?')[0]}")
    check_f5(r, "[1]")
    if "mepas.cez.cz/cas/login" not in r.url:
        sys.exit("Necekane: PND nepresmerovalo na CAS login (WAF? zmena?).")
    m = re.search(r'name="execution"\s+value="([^"]+)"', r.text)
    if not m:
        sys.exit("Ve formulari chybi 'execution' token.")
    return r.url, unescape(m.group(1))


def login(user: str, password: str) -> requests.Session:
    # execution je jednorazovy -> pri vypadku spojeni zacit od zacatku
    for attempt in range(1, 4):
        s = new_session()
        try:
            return _login_once(s, user, password)
        except requests.ConnectionError as e:
            print(f"    pokus {attempt}: spojeni preruseno ({e.__class__.__name__})")
            time.sleep(3 * attempt)
    sys.exit("Prihlaseni se nepodarilo ani na 3 pokusy (spojeni padaji).")


def _login_once(s: requests.Session, user: str, password: str) -> requests.Session:
    # 1) PND -> OIDC -> CAS login stranka
    form_url, execution = open_cas(s)

    # 2) Odeslani formulare; requests sleduje redirecty CAS -> callback -> PND
    r = s.post(form_url, data={
        "username": user,
        "password": password,
        "execution": execution,
        "_eventId": "submit",
        "geolocation": "",
    }, timeout=30)
    for h in r.history:
        print(f"      redirect {h.status_code} {h.url.split('?')[0]}")
    print(f"[2] POST CAS login -> {r.status_code} {r.url.split('?')[0]}")
    check_f5(r, "[2]")
    if "Neplatné přihlašovací údaje" in r.text:
        sys.exit("CAS: Neplatne prihlasovaci udaje.")
    if "pnd.cezdistribuce.cz" not in r.url:
        sys.exit("Po prihlaseni jsme neskoncili v PND - viz vypis vyse.")
    print("    cookies:", sorted({c.name for c in s.cookies}))
    return s


def fetch_day(s: requests.Session, day: date) -> dict:
    fmt = "%d.%m.%Y 00:00"
    body = {"format": "table", "idAssembly": -1001, "idDeviceSet": None,
            "intervalFrom": day.strftime(fmt),
            "intervalTo": (day + timedelta(days=1)).strftime(fmt),
            "compareFrom": None, "opmId": None, "electrometerId": ELM_CHALUPA}
    r = s.post(DATA_URL, json=body, timeout=30, allow_redirects=False,
               headers={"Content-Type": "application/json;charset=UTF-8",
                        "Accept": "application/json, text/plain, */*",
                        "Origin": "https://pnd.cezdistribuce.cz",
                        "Referer": PND + "external/dashboard/view"})
    print(f"[3] POST external/data -> {r.status_code} "
          f"{r.headers.get('Content-Type', '')}")
    if r.is_redirect:
        sys.exit("Data: presmerovani (session neplatna?) -> "
                 + r.headers.get("Location", "").split("?")[0])
    check_f5(r, "[3]")
    r.raise_for_status()
    return r.json()


def main():
    args = sys.argv[1:]
    if args[:1] == ["--waf"]:
        _, execution = open_cas(new_session())
        print(f"OK: F5 pustil requests az na CAS formular "
              f"(execution {len(execution)} znaku).")
        return

    user, password = os.environ.get("PND_USER"), os.environ.get("PND_PASS")
    if not user or not password or not ELM_CHALUPA:
        sys.exit("Nastav PND_USER, PND_PASS a PND_ELM (nebo spust s --waf).")
    day = (date.fromisoformat(args[0]) if args
           else date.today() - timedelta(days=2))
    s = login(user, password)
    j = fetch_day(s, day)
    if not j.get("hasData"):
        sys.exit(f"PND: pro {day} zadna data (hasData=false).")
    cols = {c["id"]: c["name"] for c in j.get("columns", [])}
    print("    sloupce:", cols)
    vals = j.get("values", [])
    kwh, statuses = 0.0, {}
    for v in vals:
        cell = v.get("1001", {})
        statuses[cell.get("s")] = statuses.get(cell.get("s"), 0) + 1
        if cell.get("v"):
            kwh += float(cell["v"].replace(",", ".")) * 0.25
    first = vals[0]["1000"]["v"] if vals else "-"
    last = vals[-1]["1000"]["v"] if vals else "-"
    print(f"OK: {day} -> {len(vals)} ctvrthodin ({first} .. {last}), "
          f"{kwh:.2f} kWh, stavy s={statuses}")


if __name__ == "__main__":
    main()