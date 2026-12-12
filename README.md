# PND ČEZ Distribuce – chalupa (Home Assistant)

Vlastní integrace pro Home Assistant, která stahuje čtvrthodinová data odběru elektřiny
z [Portálu naměřených dat ČEZ Distribuce](https://pnd.cezdistribuce.cz/) a počítá
spotřebu (VT/NT podle HDO) a cenu za libovolné období – např. za pobyt hostů.

## Co umí
- přihlášení do PND e-mailem a heslem (Apereo CAS, bez prohlížeče)
- denní stažení dat ve 4:36 (při chybějících datech opakuje po hodině), historie volitelně zpět
- data v `/config/pnd_chalupa.sqlite3` (mimo databázi recorderu)
- externí hodinová statistika `pnd_chalupa:odber_<ELM>` pro Energy dashboard
- entity **Období 1 – od / Období 2 – do** → senzory **Spotřeba za období** (celkem, VT, NT) a **Cena za období** (s DPH, rozpis v atributech)
- hlášení v Opravách, když elektroměr zmizí z účtu PND (výměna elektroměru)

## Instalace
1. Marketplace (HACS) → ⋮ → *Vlastní repozitáře* → `https://github.com/Peta01/ha-pnd-chalupa`, typ *Integrace*.
2. Nainstalovat **PND ČEZ Distribuce – chalupa**, restartovat HA.
3. *Nastavení → Zařízení a služby → Přidat integraci → PND ČEZ Distribuce – chalupa*:
   e-mail a heslo do PND (ne Google/Apple), číslo elektroměru (ELM) a od kdy stáhnout historii.

## Ceník a HDO
Při prvním výpočtu vznikne `/config/pnd_chalupa_cenik.yaml` (z
[cenik_default.yaml](custom_components/pnd_chalupa/cenik_default.yaml)). Obsahuje:
- `hdo` – okna VT (blokace) pro pracovní den a víkend, s `platnost_od`; zbytek dne je NT,
- `ceny` – ceníky s platností od–do: složky v Kč/MWh (VT/NT) a stálé měsíční platby, vše bez DPH,
- `dph` – sazba DPH přičtená k ceně.

Změny se projeví při dalším výpočtu bez restartu. Hraniční čtvrthodiny se dělí poměrně po
minutách, stálé měsíční platby poměrně podle času (dny v měsíci). Den bez ceníku je
uvedený v atributu `chybi_cenik` a cena se pak nezobrazí.

## Vývoj
```powershell
py -m pytest tests                      # testy parsování, úložiště a ceny (bez HA)
$env:PND_USER="…"; $env:PND_PASS="…"; $env:PND_ELM="…"
py tools\pnd_dev.py 2026-12-10          # test klienta proti PND mimo HA
```

Neoficiální projekt, nijak nesouvisí se společností ČEZ.
