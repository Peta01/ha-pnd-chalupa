"""Konstanty integrace PND chalupa."""
from datetime import timedelta

DOMAIN = "pnd_chalupa"
CONF_ELM = "elm"
CONF_HISTORY_FROM = "history_from"

DB_FILE = "pnd_chalupa.sqlite3"  # v /config, zálohuje se s HA
TARIFF_FILE = "pnd_chalupa_cenik.yaml"  # v /config, výchozí z cenik_default.yaml
REFETCH_DAYS = 3  # pokaždé znovu stáhnout poslední dny (opravy, odhady -> měření)
DEFAULT_HISTORY_DAYS = 365
FETCH_TIME = (4, 36)  # denní stažení (hodina, minuta), data za včerejšek
RETRY_DELAY = timedelta(hours=1)  # když data za včerejšek ještě nejsou
RETRY_MAX = 6
