"""
Archiwizacja deterministycznego ICON-EU (DWD) dla wybranych punktów (stacje IMGW + miasta).

Po co: DWD trzyma w otwartych danych tylko ~8 ostatnich przebiegów (ok. doby). Historia powstaje
tylko, jeśli ją zapisujemy na bieżąco. Skrypt co przebieg (00/06/12/18Z) zapisuje prognozę ICON-EU
dla naszych punktów do repo, żeby po sezonie porównać ICON-EU i GEFS z obserwacjami IMGW.

ZMIANA FEEDU (grudzień 2026): DWD wyłączył po 30.11.2026 stare ścieżki (weather/nwp/icon-eu/grib/…,
siatka regular-lat-lon, pliki .bz2). Teraz jest tylko:
    https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/<PARAM>/r/<RRRR-MM-DDTGG:00>/s/PT<HHH>H00M.grib2
— siatka NATYWNA (trójkątna, ikosaedryczna, 768 608 komórek), pliki GRIB2 bez bz2 (pakowanie CCSDS),
parametry wielkimi literami, jeden plik = jedna zmienna + jeden krok. Współrzędne komórek bierzemy
z pól CLAT/CLON (krok PT000H00M tego samego przebiegu), najbliższy węzeł liczymy sami (numpy).
Zmiennej VIS już nie ma (nie była u nas używana).

Użycie:
    python archive_icon_eu.py                  # przebieg wyliczony z aktualnego czasu
    python archive_icon_eu.py "2026-12-10 00"  # konkretny przebieg (UTC; tylko z ostatniej doby!)
    python archive_icon_eu.py --probe          # tylko diagnostyka feedu (listingi, nazwy), bez archiwizacji

Wynik: icon_archive/{RRRR-MM-DD}_{GG}z.json.gz — jedna paczka na przebieg. Struktura (jak dotąd):
    {"model", "run", "steps": [0,3,...,72], "units": {zmienna: jednostka},
     "points": [{id, name, lat, lon, grid_lat, grid_lon, dist_km}],
     "data": {zmienna: [[wartość dla kroku 0, 3, ...] dla punktu 0, ... punktu 1, ...]},
     "missing": ["zmienna@krok", ...], "feed": "v1-native"}
Wartości SUROWE (K, kg/m2 = mm, m, m/s). Pola opadowe (tot_prec, snow_gsp, snow_con) to SUMY OD
STARTU przebiegu — dobowy opad = różnica między krokami. null = brak pliku/wartości.
UWAGA: od 12.2026 węzły to komórki siatki natywnej (grid_lat/grid_lon inne niż w starych paczkach).

Zmienne: t_2m, tmin_2m, tmax_2m, tot_prec, snow_gsp + snow_con, h_snow, u_10m, v_10m, vmax_10m.
Nazwy w DWD v1 są wielkimi literami; jeśli któraś zmienna nie istnieje w nowym feedzie, trafia do
"missing" (paczka powstaje, jeśli są ESSENTIAL), a --probe / diagnoza w logu pokaże listę parametrów.

Wymaga: pip install eccodes numpy requests  (eccodes z obsługą CCSDS/AEC — 2.3x+)
"""
import gzip
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import numpy as np
import requests

BASE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu"
HEADERS = {"User-Agent": "SWWF-archive/2.0 (research; GitHub Actions)"}

VARS = {  # zmienna (małymi, jak w paczkach) -> jednostka surowych wartości; parametr DWD = .upper()
    "t_2m": "K",
    "tmin_2m": "K",
    "tmax_2m": "K",
    "tot_prec": "kg/m2 (suma od startu)",
    "snow_gsp": "kg/m2 (suma od startu)",
    "snow_con": "kg/m2 (suma od startu)",
    "h_snow": "m",
    "u_10m": "m/s",
    "v_10m": "m/s",
    "vmax_10m": "m/s",
}
ESSENTIAL = ("t_2m", "tot_prec")        # bez tych dwóch paczka jest bezwartościowa
STEPS = list(range(0, 73, 3))           # 0..72 h co 3 h (opady są sumami — wystarczy)
WORKERS = 8
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon_archive")
RUN_COLON = ["%3A", ":"]                # zapis dwukropka w ścieżce przebiegu; wybieramy działający

# (id, nazwa, szerokość, długość) — współrzędne przybliżone; siatka ICON-EU ma ~6 km, więc
# błąd rzędu kilku km nie ma znaczenia. Nazwy polskich stacji = nazwy z danych synop IMGW,
# żeby łatwo je było potem dopasować do obserwacji.
POINTS = [
    ("WARSZAWA", "Warszawa-Okęcie", 52.17, 20.97),
    ("KRAKOW", "Kraków-Balice", 50.08, 19.80),
    ("WROCLAW", "Wrocław-Strachowice", 51.10, 16.89),
    ("GDANSK", "Gdańsk-Rębiechowo", 54.38, 18.47),
    ("POZNAN", "Poznań-Ławica", 52.42, 16.83),
    ("KATOWICE", "Katowice-Muchowiec", 50.24, 19.03),
    ("LODZ", "Łódź-Lublinek", 51.72, 19.40),
    ("SZCZECIN", "Szczecin-Dąbie", 53.40, 14.62),
    ("LUBLIN", "Lublin-Radawiec", 51.22, 22.40),
    ("BIALYSTOK", "Białystok", 53.11, 23.16),
    ("SUWALKI", "Suwałki", 54.13, 22.95),
    ("RZESZOW", "Rzeszów-Jasionka", 50.11, 22.02),
    ("OLSZTYN", "Olsztyn", 53.77, 20.42),
    ("TORUN", "Toruń", 53.04, 18.60),
    ("KIELCE", "Kielce-Suków", 50.81, 20.69),
    ("OPOLE", "Opole", 50.63, 17.97),
    ("ZIELONA GORA", "Zielona Góra", 51.93, 15.53),
    ("KOLOBRZEG", "Kołobrzeg", 54.18, 15.58),
    ("KOSZALIN", "Koszalin", 54.20, 16.15),
    ("LEGNICA", "Legnica", 51.19, 16.20),
    ("BIELSKO-BIALA", "Bielsko-Biała", 49.81, 19.00),
    ("TERESPOL", "Terespol", 52.07, 23.62),
    ("SIEDLCE", "Siedlce", 52.18, 22.28),
    ("LESKO", "Lesko", 49.47, 22.34),
    ("JELENIA GORA", "Jelenia Góra", 50.90, 15.79),
    ("KLODZKO", "Kłodzko", 50.43, 16.65),
    ("USTKA", "Ustka", 54.58, 16.86),
    ("CHOJNICE", "Chojnice", 53.70, 17.53),
    ("GORZOW", "Gorzów Wielkopolski", 52.74, 15.28),
    ("LESZNO", "Leszno", 51.83, 16.53),
    ("SANDOMIERZ", "Sandomierz", 50.69, 21.72),
    ("ZAKOPANE", "Zakopane", 49.30, 19.96),
    ("KASPROWY WIERCH", "Kasprowy Wierch", 49.23, 19.98),
    ("SNIEZKA", "Śnieżka", 50.74, 15.74),
    ("BERLIN", "Berlin-Tegel", 52.56, 13.31),
    ("DRESDEN", "Drezno", 51.13, 13.77),
    ("MUENCHEN", "Monachium", 48.35, 11.81),
    ("HAMBURG", "Hamburg", 53.63, 10.00),
    ("FRANKFURT", "Frankfurt n. Menem", 50.03, 8.57),
    ("PRAHA", "Praga-Ruzyně", 50.10, 14.26),
    ("BRNO", "Brno-Tuřany", 49.15, 16.69),
    ("OSTRAVA", "Ostrawa-Mošnov", 49.69, 18.11),
    ("BRATISLAVA", "Bratysława", 48.17, 17.20),
    ("KOSICE", "Koszyce", 48.66, 21.22),
]


def parse_run(argv):
    """Przebieg z argumentu albo wyliczony: najnowszy 00/06/12/18Z, który już powinien być gotowy."""
    args = [a for a in argv[1:] if not a.startswith("--")]
    if args and args[0].strip():
        text = args[0].strip()
        run = None
        for fmt in ("%Y-%m-%d %H", "%Y-%m-%d %H:%M"):
            try:
                run = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                pass
        if run is None or run.hour not in (0, 6, 12, 18):
            sys.exit('Zły przebieg. Oczekiwany: "RRRR-MM-DD GG" (UTC), GG = 00, 06, 12 lub 18.')
        return run
    # pliki danego przebiegu pojawiają się na serwerze ~2,5-3,5 h po jego czasie nominalnym
    t = datetime.now(timezone.utc) - timedelta(hours=3, minutes=30)
    return t.replace(hour=t.hour // 6 * 6, minute=0, second=0, microsecond=0)


def run_dir(run, colon):
    return f"{BASE}/p/{{param}}/r/{run:%Y-%m-%dT%H}{colon}00"


def file_url(run, param, step, colon=None):
    colon = RUN_COLON[0] if colon is None else colon
    return f"{run_dir(run, colon).format(param=param.upper())}/s/PT{step:03d}H00M.grib2"


def fetch_raw(url, attempts=4):
    """Pobiera plik GRIB2. 404 -> None (pliku nie ma); inne błędy: ponawia."""
    import bz2
    last = None
    for i in range(attempts):
        try:
            r = requests.get(url, headers=HEADERS, timeout=120)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            data = r.content
            if data[:3] == b"BZh":          # gdyby DWD jednak spakował bz2
                data = bz2.decompress(data)
            elif data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            if data[:4] != b"GRIB":
                raise RuntimeError(f"to nie jest GRIB (początek: {data[:8]!r})")
            return data
        except Exception as e:  # sieć, zerwane połączenie, uszkodzony plik
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def decode_values(grib_bytes):
    """Cała tablica wartości pola (1-D, po komórkach siatki) jako float64 z NaN w miejscu braków."""
    import eccodes
    gid = eccodes.codes_new_from_message(grib_bytes)
    try:
        try:
            missing = float(eccodes.codes_get(gid, "missingValue"))
        except Exception:
            missing = 9999.0
        vals = np.asarray(eccodes.codes_get_values(gid), dtype="float64")
    finally:
        eccodes.codes_release(gid)
    bad = ~np.isfinite(vals) | (np.abs(vals - missing) < 1e-6) | (np.abs(vals) > 1e8)
    vals[bad] = np.nan
    return vals


def to_degrees(a):
    """CLAT/CLON w ICON bywają w radianach; domena EU ma szerokości 29-70°, więc |max|>6,3 = stopnie."""
    return np.degrees(a) if np.nanmax(np.abs(a)) <= 6.4 else a


def unit_vectors(lat, lon):
    la, lo = np.radians(lat), np.radians(lon)
    return np.stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)], axis=-1)


class Grid:
    """Węzły siatki natywnej ICON-EU i mapowanie naszych punktów na najbliższe komórki."""

    def __init__(self, clat, clon, points):
        self.lat, self.lon = to_degrees(clat), to_degrees(clon)
        if self.lat.shape != self.lon.shape:
            raise RuntimeError(f"CLAT/CLON mają różne rozmiary: {self.lat.shape} vs {self.lon.shape}")
        ok = np.isfinite(self.lat) & np.isfinite(self.lon)
        vec = unit_vectors(np.where(ok, self.lat, 0.0), np.where(ok, self.lon, 0.0))
        vec[~ok] = 1e9                       # komórki bez współrzędnych nigdy nie będą najbliższe
        self.n = self.lat.size
        self.idx, self.dist_km, self.node = [], [], []
        for p in points:
            d = vec @ unit_vectors(np.array(p[2]), np.array(p[3]))   # cos kąta; max = najbliższy
            i = int(np.argmax(d))
            ang = float(np.arccos(np.clip(d[i], -1.0, 1.0)))
            self.idx.append(i)
            self.dist_km.append(6371.0 * ang)
            self.node.append((float(self.lat[i]), float(self.lon[i])))
        self.idx = np.array(self.idx)

    def sample(self, values):
        """Wartości w naszych punktach (lista float|None); sprawdza zgodność rozmiaru siatki."""
        if values.size != self.n:
            raise RuntimeError(f"pole ma {values.size} komórek, siatka {self.n} — inna siatka?")
        out = values[self.idx]
        return [None if not np.isfinite(x) else float(x) for x in out]


def get_grid(run, colon):
    """Pobiera CLAT i CLON tego przebiegu (krok 0) i buduje siatkę."""
    arrs = {}
    for name in ("CLAT", "CLON"):
        raw = fetch_raw(file_url(run, name, 0, colon))
        if raw is None:
            raise RuntimeError(f"brak pola {name} (krok PT000H00M) w przebiegu {run:%Y-%m-%d %H}Z")
        arrs[name] = decode_values(raw)
    g = Grid(arrs["CLAT"], arrs["CLON"], POINTS)
    far = [(POINTS[i][0], round(d, 1)) for i, d in enumerate(g.dist_km) if d > 15]
    print(f"  siatka: {g.n} komórek, lat {np.nanmin(g.lat):.1f}..{np.nanmax(g.lat):.1f}, "
          f"lon {np.nanmin(g.lon):.1f}..{np.nanmax(g.lon):.1f}, "
          f"max odległość punkt-węzeł {max(g.dist_km):.1f} km", flush=True)
    if far:
        print(f"  UWAGA: punkty dalej niż 15 km od węzła (poza domeną?): {far}", flush=True)
    return g


def probe(url):
    """Czy plik istnieje? GET z Range 0-0 (206/200 = jest). Zwraca kod HTTP albo opis błędu."""
    try:
        with requests.get(url, headers={**HEADERS, "Range": "bytes=0-0"}, timeout=30,
                          stream=True, allow_redirects=True) as r:
            return r.status_code if r.status_code in (200, 206, 404) else r.status_code
    except Exception as e:
        return type(e).__name__


def listing(url):
    """Nazwy z listingu katalogu (href-y) albo (kod, None)."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=60, allow_redirects=True)
        if r.status_code != 200:
            return r.status_code, None
        return 200, [n for n in re.findall(r'href="([^"?]+)"', r.text) if not n.startswith(("/", ".."))]
    except Exception as e:
        return type(e).__name__, None


def diagnose_listing(run=None):
    """Diagnostyka feedu v1 (do logu — brak sekretów): parametry, przebiegi, kroki."""
    code, params = listing(f"{BASE}/p/")
    print(f"  [diagnoza] /weather/nwp/v1/m/icon-eu/p/: HTTP {code}, parametrów: "
          f"{len(params) if params else 0}", flush=True)
    if params:
        names = sorted(p.rstrip("/") for p in params)
        want = {v.upper() for v in VARS} | {"CLAT", "CLON"}
        print(f"  [diagnoza] mamy: {sorted(want & set(names))}", flush=True)
        print(f"  [diagnoza] BRAK w feedzie: {sorted(want - set(names))}", flush=True)
        similar = [n for n in names if any(k in n for k in ("SNOW", "PREC", "T_2M", "TMIN", "TMAX", "VMAX", "U_10", "V_10"))]
        print(f"  [diagnoza] podobne nazwy w feedzie: {similar}", flush=True)
    code, runs = listing(f"{BASE}/p/T_2M/r/")
    print(f"  [diagnoza] p/T_2M/r/: HTTP {code}, przebiegi: "
          f"{[r.rstrip('/') for r in runs][-10:] if runs else 'brak'}", flush=True)
    if runs:
        target = None
        if run is not None:
            want_stamp = f"{run:%Y-%m-%dT%H}"
            target = next((r for r in runs if want_stamp in r.replace("%3A", ":")), None)
        target = target or runs[-1]
        code, steps = listing(f"{BASE}/p/T_2M/r/{target}s/")
        print(f"  [diagnoza] przebieg {target.rstrip('/')}: kroki T_2M HTTP {code}, "
              f"{len(steps) if steps else 0} plików, ostatnie: {steps[-5:] if steps else 'brak'}", flush=True)


def wait_for_run(run, minutes):
    """Czeka aż pojawi się ostatni krok T_2M i TOT_PREC oraz CLAT/CLON. Zwraca zapis dwukropka albo None."""
    deadline = time.time() + minutes * 60
    last_report = None
    while True:
        for colon in RUN_COLON:
            checks = [(v, file_url(run, v, STEPS[-1], colon)) for v in ESSENTIAL]
            checks.append(("clat", file_url(run, "CLAT", 0, colon)))
            results = [(n, probe(u)) for n, u in checks]
            ok = all(code in (200, 206) for _, code in results)
            report = (colon, tuple(results))
            if report != last_report:           # w logu tylko zmiany
                print(f"  sondy (dwukropek jako '{colon}'): " +
                      ", ".join(f"{n}: {c}" for n, c in results), flush=True)
                last_report = report
            if ok:
                return colon
        if time.time() >= deadline:
            return None
        print("  przebieg jeszcze niekompletny na serwerze DWD — czekam 3 min...", flush=True)
        time.sleep(180)


def main():
    if "--probe" in sys.argv:
        diagnose_listing(None)
        return
    run = parse_run(sys.argv)
    wait_minutes = float(os.environ.get("ICON_WAIT_MINUTES", "60"))
    out_path = os.path.join(OUT_DIR, f"{run:%Y-%m-%d_%H}z.json.gz")
    print(f"ICON-EU (feed v1, siatka natywna) — przebieg {run:%Y-%m-%d %H}Z UTC, punktów: {len(POINTS)}, "
          f"kroków: {len(STEPS)}, zmiennych: {len(VARS)}")
    if os.path.exists(out_path):
        print(f"Już zarchiwizowane: {out_path} — pomijam.")
        return
    colon = wait_for_run(run, wait_minutes)
    if colon is None:
        diagnose_listing(run)
        sys.exit("Przebieg nie jest kompletny na serwerze DWD (albo już został nadpisany nowszym, "
                 "albo zmieniła się struktura feedu — patrz [diagnoza] wyżej). "
                 "Starszych niż ~1 doba przebiegów nie da się pobrać.")

    grid = get_grid(run, colon)
    jobs = [(v, s) for v in VARS for s in STEPS]
    results = {}      # (zmienna, krok) -> lista wartości po punktach
    missing = []

    def work(job):
        v, s = job
        raw = fetch_raw(file_url(run, v, s, colon))
        return job, (None if raw is None else grid.sample(decode_values(raw)))

    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futures = [ex.submit(work, j) for j in jobs]
        for fut in as_completed(futures):
            job, vals = fut.result()     # błąd po ponowieniach przerywa całość (nic nie zapisujemy)
            if vals is None:
                missing.append(f"{job[0]}@{job[1]}")
            else:
                results[job] = vals
            done += 1
            if done % 50 == 0:
                print(f"  pobrano {done}/{len(jobs)}", flush=True)

    # kontrola kompletności: kroki podstawowych zmiennych muszą być (krok 0 bywa pominięty dla pól sum)
    for v in ESSENTIAL:
        lacking = [s for s in STEPS if (v, s) not in results and s != 0]
        if lacking:
            diagnose_listing(run)
            sys.exit(f"Brakuje kroków {lacking} zmiennej {v} — nie zapisuję niekompletnej paczki.")

    data = {}
    for v in VARS:
        data[v] = []
        for p in range(len(POINTS)):
            row = []
            for s in STEPS:
                val = results.get((v, s))
                x = None if val is None else val[p]
                row.append(None if x is None else round(x, 4))
            data[v].append(row)

    no_var = sorted({m.split("@")[0] for m in missing if all(f"{m.split('@')[0]}@{s}" in missing for s in STEPS)})
    if no_var:
        print(f"UWAGA: zmienne całkowicie nieobecne w feedzie: {no_var}", flush=True)
        diagnose_listing(run)

    doc = {
        "model": "icon-eu",
        "feed": "v1-native",
        "run": run.strftime("%Y-%m-%dT%H:00Z"),
        "archived_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "steps": STEPS,
        "units": VARS,
        "points": [
            {"id": p[0], "name": p[1], "lat": p[2], "lon": p[3],
             "grid_lat": round(n[0], 4), "grid_lon": round(n[1], 4), "dist_km": round(d, 2)}
            for p, n, d in zip(POINTS, grid.node, grid.dist_km)
        ],
        "data": data,
        "missing": sorted(missing),
    }
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = out_path + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, out_path)
    print(f"Zapisano: {out_path} ({os.path.getsize(out_path) / 1024:.0f} KB), "
          f"brakujących plików: {len(missing)}" + (f" — {sorted(missing)[:10]}" if missing else ""))


if __name__ == "__main__":
    main()
