"""Uruchom raz przed serwerem: python sprawdz_feed.py
Sprawdza, czy feed na żywo ma pola potrzebne trackerowi i pasuje do rozkładu i datasetu."""
from pathlib import Path

import pandas as pd

from gtfs_rozklad import PACZKI, Rozklad
from tracker import pobierz_feed

r = Rozklad()
for litera, typ in PACZKI.items():
    feed = pobierz_feed(litera)
    v = [e.vehicle for e in feed.entity if e.HasField("vehicle")]
    n = max(len(v), 1)
    print(f"\n--- {typ} ({litera}): {len(v)} pojazdów")
    for nazwa, warunek in [
        ("trip_id znany w rozkładzie", lambda p: p.trip.trip_id in r.kursy.index),
        ("current_stop_sequence", lambda p: p.HasField("current_stop_sequence")),
        ("current_status", lambda p: p.HasField("current_status")),
        ("timestamp", lambda p: p.HasField("timestamp")),
        ("vehicle.id", lambda p: bool(p.vehicle.id)),
        ("trip.start_date", lambda p: bool(p.trip.start_date)),
    ]:
        print(f"{nazwa:<30} {sum(map(warunek, v)) / n:6.1%}")
    st = r.postoje[r.postoje.index.isin([p.trip.trip_id for p in v])]
    wg_rozkladu = dict(zip(zip(st.index, st["stop_sequence"]), st["stop_id"]))
    z_id = [p for p in v if p.stop_id]
    if z_id:
        zgodne = sum(wg_rozkladu.get((p.trip.trip_id, p.current_stop_sequence)) == p.stop_id for p in z_id)
        print(f"{'stop_id zgodny z numerem':<30} {zgodne / len(z_id):6.1%}")
    if v:
        print("Przykład:\n", v[0])

if Path("dataset.parquet").exists():
    d = pd.read_parquet("dataset.parquet", columns=["stop_id", "linia", "kierunek", "vehicle_id"])
    print("\nstop_id z datasetu obecne w rozkładzie: "
          f"{pd.Series(d['stop_id'].astype(str).unique()).isin(r.nazwy.index).mean():.1%}")
    print("linie z datasetu obecne w rozkładzie:   "
          f"{pd.Series(d['linia'].astype(str).unique()).isin(r.kursy['linia']).mean():.1%}")
    print("kierunki z datasetu obecne w rozkładzie: "
          f"{pd.Series(d['kierunek'].astype(str).unique()).isin(r.kursy['kierunek']).mean():.1%}")
    print("przykładowe vehicle_id w datasecie:", list(d["vehicle_id"].astype(str).unique()[:5]))