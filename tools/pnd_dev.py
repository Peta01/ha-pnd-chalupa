r"""Vývojový test klienta integrace (aiohttp) mimo Home Assistant.

    $env:PND_USER = "..."; $env:PND_PASS = "..."; $env:PND_ELM = "..."
    py tools\pnd_dev.py                 # předevčírem + definice + DST dny
    py tools\pnd_dev.py 2026-12-10

Uloží local/definition.json (struktura účtu – obsahuje EAN/adresy, nikam neposílat
celý) a vypíše shrnutí. Hesla nikde nevypisuje.
"""
import asyncio
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).parent))
from _load import pnd  # noqa: E402

ELM = os.environ.get("PND_ELM", "")
OUT = Path(__file__).resolve().parents[1] / "local"


def shape(obj, depth=0, maxdepth=4):
    """Kostra JSONu: klíče a typy, bez hodnot."""
    if depth >= maxdepth:
        return "…"
    if isinstance(obj, dict):
        return {k: shape(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [shape(obj[0], depth + 1), f"×{len(obj)}"] if obj else []
    return type(obj).__name__


async def main():
    user, pw = os.environ.get("PND_USER"), os.environ.get("PND_PASS")
    if not user or not pw or not ELM:
        sys.exit("Nastav PND_USER, PND_PASS a PND_ELM.")
    day = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date.today() - timedelta(days=2)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as s:
        c = pnd.PndClient(s, user, pw)
        await c.login()
        print("[1] přihlášení OK (aiohttp)")

        d = await c.definition()
        OUT.mkdir(exist_ok=True)
        (OUT / "definition.json").write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
        print(f"[2] definition uložena do {OUT / 'definition.json'}; ELM {ELM} "
              f"{'NALEZEN' if ELM in str(d) else 'NENALEZEN'}")
        print("    kostra:", json.dumps(shape(d), ensure_ascii=False)[:1500])

        res = await c.fetch(ELM, day, day + timedelta(days=1))
        kwh = sum(r.kwh or 0 for r in res)
        st = {}
        for r in res:
            st[r.status] = st.get(r.status, 0) + 1
        print(f"[3] {day}: {len(res)} čtvrthodin, {kwh:.2f} kWh, stavy {st}, "
              f"první začátek {res[0].start if res else '-'} UTC")

        for dst in (date(2026, 3, 29), date(2026, 10, 25)):
            raw = await c.fetch_raw(ELM, dst, dst + timedelta(days=1))
            vals = raw.get("values") or []
            labels = [v["1000"]["v"] for v in vals]
            print(f"[4] DST {dst}: hasData={raw.get('hasData')} {len(vals)} hodnot, "
                  f"popisky 6..14: {labels[6:14]}")


asyncio.run(main())
