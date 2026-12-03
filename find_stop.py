"""
Szuka id przystanku po nazwie w rozkładzie GTFS ZTP.
Użycie:  python find_stop.py "rondo mogilskie"
Rozkład pobiera raz i zapisuje obok skryptu (gtfs_bus.zip, gtfs_tram.zip).
"""
import csv
import io
import sys
import zipfile
from pathlib import Path

import requests

SOURCES = {
    "bus": "https://gtfs.ztp.krakow.pl/GTFS_KRK_A.zip",
    "tram": "https://gtfs.ztp.krakow.pl/GTFS_KRK_T.zip",
}


def load_stops(zip_path):
    with zipfile.ZipFile(zip_path) as z:
        with z.open("stops.txt") as f:
            return list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")))


def main():
    if len(sys.argv) < 2:
        raise SystemExit('Podaj fragment nazwy, np.: python find_stop.py "mogilskie"')
    q = " ".join(sys.argv[1:]).lower()
    for kind, url in SOURCES.items():
        path = Path(f"gtfs_{kind}.zip")
        if not path.exists():
            print(f"Pobieram rozkład {kind}...")
            r = requests.get(url, timeout=120)
            if r.status_code != 200:
                print(f"  nie udało się ({r.status_code}), pomijam {kind}")
                continue
            path.write_bytes(r.content)
        for s in load_stops(path):
            if q in s.get("stop_name", "").lower():
                print(f"{kind:4}  stop_id={s['stop_id']:>16}  {s['stop_name']}  ({s.get('stop_lat')}, {s.get('stop_lon')})")


if __name__ == "__main__":
    main()
