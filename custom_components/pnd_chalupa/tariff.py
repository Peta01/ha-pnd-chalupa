"""HDO (VT/NT) a ceník – výpočet spotřeby a ceny za období. Bez závislosti na HA.

Konfigurace je slovník načtený z YAML (viz cenik_default.yaml):
- hdo:  seznam rozpisů s `platnost_od`; `vt` = okna blokace (VT) pro
        `pracovni_den` (Po–Pá) a `vikend` (So–Ne), zbytek dne je NT
- ceny: seznam ceníků s `platnost_od`/`platnost_do`; složky v Kč/MWh
        (vt/nt) a stálé měsíční platby v Kč, vše bez DPH
- dph:  sazba DPH (uživatel není plátce -> cena s DPH)
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from .pnd import QUARTER, TZ, local_midnight_utc


def _d(v: Any) -> date:
    return v if isinstance(v, date) else date.fromisoformat(str(v))


def _windows(spec: list[str]) -> list[tuple[time, time | None]]:
    """'07:50-08:50' -> (07:50, 08:50); konec '24:00' -> None (= půlnoc)."""
    out = []
    for item in spec:
        a, b = (s.strip() for s in str(item).split("-"))
        out.append((time.fromisoformat(a), None if b == "24:00" else time.fromisoformat(b)))
    return out


@dataclass
class Breakdown:
    kwh_vt: float = 0.0
    kwh_nt: float = 0.0
    energy_czk: float = 0.0  # proměnná část bez DPH
    fixed_czk: float = 0.0  # stálé platby poměrem, bez DPH
    days: float = 0.0  # délka období ve dnech
    vat: float = 0.0
    missing_prices: list[str] = field(default_factory=list)  # dny bez ceníku

    @property
    def kwh(self) -> float:
        return self.kwh_vt + self.kwh_nt

    @property
    def total_excl_vat(self) -> float:
        return self.energy_czk + self.fixed_czk

    @property
    def total(self) -> float:
        return self.total_excl_vat * (1 + self.vat)


class Tariff:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.vat = float(cfg.get("dph", 0.21))
        self._hdo = sorted(
            ((_d(h["platnost_od"]),
              {"pracovni_den": _windows(h["vt"]["pracovni_den"]),
               "vikend": _windows(h["vt"]["vikend"])})
             for h in cfg.get("hdo", [])),
            key=lambda x: x[0],
        )
        self._prices = []
        for p in cfg.get("ceny", []):
            mwh = p.get("za_mwh_bez_dph", {})
            self._prices.append({
                "od": _d(p["platnost_od"]),
                "do": _d(p["platnost_do"]) if p.get("platnost_do") else date.max,
                "vt": sum(float(c.get("vt", 0)) for c in mwh.values()) / 1000,  # Kč/kWh
                "nt": sum(float(c.get("nt", 0)) for c in mwh.values()) / 1000,
                "monthly": sum(float(v) for v in p.get("mesicne_bez_dph", {}).values()),
            })

    # -------------------------------------------------------------- HDO

    def _vt_windows(self, day: date) -> list[tuple[time, time | None]]:
        rules = None
        for since, r in self._hdo:
            if since <= day:
                rules = r
        if rules is None:
            raise ValueError(f"Chybí rozpis HDO platný pro {day}")
        return rules["vikend" if day.weekday() >= 5 else "pracovni_den"]

    def vt_seconds(self, start: datetime, end: datetime) -> float:
        """Kolik sekund z [start, end) spadá do VT (podle místního času)."""
        total = 0.0
        day = start.astimezone(TZ).date()
        last = (end - timedelta(microseconds=1)).astimezone(TZ).date()
        while day <= last:
            for a, b in self._vt_windows(day):
                w_start = datetime.combine(day, a, TZ).astimezone(UTC)
                w_end = (local_midnight_utc(day + timedelta(days=1)) if b is None
                         else datetime.combine(day, b, TZ).astimezone(UTC))
                overlap = (min(end, w_end) - max(start, w_start)).total_seconds()
                if overlap > 0:
                    total += overlap
            day += timedelta(days=1)
        return total

    # ------------------------------------------------------------- ceník

    def _price(self, day: date) -> dict[str, Any] | None:
        for p in self._prices:
            if p["od"] <= day <= p["do"]:
                return p
        return None

    # ------------------------------------------------------------ výpočet

    def compute(self, rows: list[tuple[datetime, float]],
                start: datetime, end: datetime) -> Breakdown:
        """rows = [(začátek čtvrthodiny UTC, kWh)]; období [start, end)."""
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        b = Breakdown(vat=self.vat)
        missing: set[date] = set()

        for q_start, kwh in rows:
            q_end = q_start + QUARTER
            a, z = max(q_start, start), min(q_end, end)
            if z <= a or kwh is None:
                continue
            part = kwh * ((z - a) / QUARTER)  # hraniční čtvrthodina poměrně
            vt_share = self.vt_seconds(a, z) / (z - a).total_seconds()
            vt, nt = part * vt_share, part * (1 - vt_share)
            b.kwh_vt += vt
            b.kwh_nt += nt
            day = a.astimezone(TZ).date()
            price = self._price(day)
            if price is None:
                missing.add(day)
            else:
                b.energy_czk += vt * price["vt"] + nt * price["nt"]

        # stálé platby: měsíční částka / dny v měsíci, poměrem podle času
        day = start.astimezone(TZ).date()
        while local_midnight_utc(day) < end:
            d0, d1 = local_midnight_utc(day), local_midnight_utc(day + timedelta(days=1))
            frac = (min(end, d1) - max(start, d0)) / (d1 - d0)
            if frac > 0:
                b.days += frac
                price = self._price(day)
                if price is None:
                    missing.add(day)
                else:
                    days_in_month = calendar.monthrange(day.year, day.month)[1]
                    b.fixed_czk += price["monthly"] / days_in_month * frac
            day += timedelta(days=1)

        b.missing_prices = _ranges(sorted(missing))
        return b


def _ranges(days: list[date]) -> list[str]:
    """[1.,2.,3.,7.] -> ['2026-12-01..2026-12-03', '2026-12-07']."""
    out: list[str] = []
    i = 0
    while i < len(days):
        j = i
        while j + 1 < len(days) and days[j + 1] - days[j] == timedelta(days=1):
            j += 1
        out.append(days[i].isoformat() if i == j else f"{days[i]}..{days[j]}")
        i = j + 1
    return out
