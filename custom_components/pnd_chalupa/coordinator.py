"""Koordinátor: denní stažení dat z PND, SQLite, statistiky, výpočet za období."""
from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

import aiohttp
import yaml
from datetime import UTC, date, datetime, timedelta

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import EnergyConverter

from .const import (
    CONF_ELM,
    CONF_HISTORY_FROM,
    DOMAIN,
    FETCH_TIME,
    REFETCH_DAYS,
    RETRY_DELAY,
    RETRY_MAX,
    TARIFF_FILE,
)
from .pnd import TZ, PndAuthError, PndClient, PndError, local_midnight_utc, month_chunks
from .storage import IntervalStore
from .tariff import Breakdown, Tariff

_LOGGER = logging.getLogger(__name__)


@dataclass
class PndData:
    last_end: datetime | None = None  # konec poslední čtvrthodiny s daty
    last_day: date | None = None  # poslední celý den s daty
    last_day_kwh: float | None = None
    month_kwh: float | None = None  # aktuální měsíc (podle posledních dat)


@dataclass
class Period:
    """Uživatelem zvolené období (entity datetime) a výsledek za ně."""

    start: datetime | None = None
    end: datetime | None = None
    result: Breakdown | None = None
    complete: bool = False  # data pokrývají celé období
    error: str | None = None  # např. chyba v ceníku


class PndCoordinator(DataUpdateCoordinator[PndData]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry,
                 client: PndClient, store: IntervalStore) -> None:
        # update_interval=None: stahuje se jen v FETCH_TIME (+ opakování), ne periodicky
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN,
                         update_interval=None)
        self.client = client
        self.store = store
        self.elm: str = entry.data[CONF_ELM]
        self.history_from = date.fromisoformat(entry.data[CONF_HISTORY_FROM])
        self.statistic_id = f"{DOMAIN}:odber_{self.elm}"
        self.period = Period()
        self._retries = 0
        self._cancel_retry = None

    # ------------------------------------------------------------ plánování

    @callback
    def async_schedule_daily(self) -> None:
        """Denní stažení v FETCH_TIME; odhlášení při unloadu entry."""
        h, m = FETCH_TIME
        unsub = async_track_time_change(self.hass, self._daily, hour=h, minute=m, second=0)
        self.config_entry.async_on_unload(unsub)
        self.config_entry.async_on_unload(self._cancel_pending_retry)

    async def _daily(self, _now: datetime) -> None:
        self._retries = 0
        await self.async_refresh_with_retry()

    async def async_refresh_with_retry(self) -> None:
        await self.async_refresh()
        self.schedule_retry_if_incomplete()

    @callback
    def _cancel_pending_retry(self) -> None:
        if self._cancel_retry:
            self._cancel_retry()
            self._cancel_retry = None

    @callback
    def schedule_retry_if_incomplete(self) -> None:
        """Data za včerejšek ještě nejsou (nebo chyba) -> zkusit za hodinu."""
        self._cancel_pending_retry()
        today = datetime.now(TZ).date()
        done = (self.last_update_success and self.data and self.data.last_end
                and self.data.last_end >= local_midnight_utc(today))
        if done or self._retries >= RETRY_MAX:
            return
        self._retries += 1
        _LOGGER.debug("PND: data za včerejšek zatím nejsou, pokus %s za %s",
                      self._retries, RETRY_DELAY)

        async def _retry(_now: datetime) -> None:
            self._cancel_retry = None
            await self.async_refresh_with_retry()

        self._cancel_retry = async_call_later(self.hass, RETRY_DELAY, _retry)

    # ---------------------------------------------------------- aktualizace

    async def _async_update_data(self) -> PndData:
        try:
            await self._check_elm()
            changed_from = await self._sync()
        except PndAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (PndError, aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"PND: {err!r}") from err

        if changed_from is not None:
            await self._import_statistics(changed_from)
        await self._recompute_period()
        return await self.hass.async_add_executor_job(self._summary)

    async def _check_elm(self) -> None:
        """ČEZ může vyměnit elektroměr -> ELM zmizí z definice účtu."""
        try:
            definition = await self.client.definition()
        except PndError as err:
            # kontrola je jen pojistka – stahování dat kvůli ní nezastavovat
            _LOGGER.warning("PND: definici účtu nelze načíst, kontrola ELM přeskočena: %s", err)
            return
        issue_id = f"elm_missing_{self.elm}"
        if self.elm in str(definition):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False,
            severity=ir.IssueSeverity.ERROR, translation_key="elm_missing",
            translation_placeholders={"elm": self.elm},
        )
        raise PndError(f"Elektroměr {self.elm} už v PND není (výměna elektroměru?)")

    async def _sync(self) -> date | None:
        """Stáhne chybějící dny (+ REFETCH_DAYS zpět). Vrací první stažený den."""
        today = datetime.now(TZ).date()
        last_end = await self.hass.async_add_executor_job(self.store.last_end, self.elm)
        if last_end is None:
            start = self.history_from
        else:
            last_day = (last_end - timedelta(seconds=1)).astimezone(TZ).date()
            start = max(self.history_from, last_day - timedelta(days=REFETCH_DAYS))
        if start >= today:
            return None
        for day_from, day_to in month_chunks(start, today):
            intervals = await self.client.fetch(self.elm, day_from, day_to)
            n = await self.hass.async_add_executor_job(self.store.upsert, self.elm, intervals)
            _LOGGER.debug("PND %s: %s .. %s -> %s čtvrthodin", self.elm, day_from, day_to, n)
        return start

    async def _import_statistics(self, since: date) -> None:
        """Hodinové externí statistiky (Energy dashboard, grafy)."""
        start = local_midnight_utc(since)
        base, hours = await self.hass.async_add_executor_job(
            self.store.hourly_since, self.elm, start)
        if not hours:
            return
        total = base
        stats = []
        for hour, kwh in hours:
            total += kwh
            stats.append(StatisticData(start=hour, state=kwh, sum=total))
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"PND odběr {self.elm}",
            source=DOMAIN,
            statistic_id=self.statistic_id,
            unit_class=EnergyConverter.UNIT_CLASS,
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        )
        async_add_external_statistics(self.hass, metadata, stats)

    def _summary(self) -> PndData:
        last_end = self.store.last_end(self.elm)
        if last_end is None:
            return PndData()
        local_end = last_end.astimezone(TZ)
        # poslední celý den (data končí v půlnoci, případně den je rozpracovaný)
        last_day = local_end.date() - timedelta(days=1)
        day_kwh = self.store.sum_between(
            self.elm, local_midnight_utc(last_day), local_midnight_utc(last_day + timedelta(days=1)))
        month_start = local_midnight_utc((local_end - timedelta(seconds=1)).date().replace(day=1))
        return PndData(
            last_end=last_end,
            last_day=last_day,
            last_day_kwh=round(day_kwh, 3),
            month_kwh=round(self.store.sum_between(self.elm, month_start, last_end), 3),
        )

    # -------------------------------------------------------------- období

    async def async_set_period(self, start: datetime | None = None,
                               end: datetime | None = None) -> None:
        """Volá entita datetime 'Období od/do'."""
        if start is not None:
            self.period.start = start
        if end is not None:
            self.period.end = end
        await self._recompute_period()
        self.async_update_listeners()

    async def _recompute_period(self) -> None:
        p = self.period
        p.result, p.complete, p.error = None, False, None
        if p.start is None or p.end is None or p.end <= p.start:
            return
        try:
            p.result = await self.hass.async_add_executor_job(
                self._compute_period, p.start, p.end)
        except Exception as err:  # noqa: BLE001 – chybu ceníku ukázat v atributu
            _LOGGER.error("PND: výpočet za období selhal: %s", err)
            p.error = str(err)
            return
        last_end = await self.hass.async_add_executor_job(self.store.last_end, self.elm)
        p.complete = last_end is not None and last_end >= p.end.astimezone(UTC)

    def _compute_period(self, start: datetime, end: datetime) -> Breakdown:
        """V executoru: načte ceník (změny bez restartu) a spočítá období."""
        path = Path(self.hass.config.path(TARIFF_FILE))
        if not path.exists():
            shutil.copyfile(Path(__file__).with_name("cenik_default.yaml"), path)
        tariff = Tariff(yaml.safe_load(path.read_text("utf-8")) or {})
        rows = self.store.rows_between(self.elm, start, end)
        return tariff.compute(rows, start, end)
