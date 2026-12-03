"""Sprawdza, czy ZTP wystawia feedy z pozycjami pojazdów (GPS). Uruchom: python inspect_positions.py i wklej wynik."""
import time

import requests
from google.transit import gtfs_realtime_pb2

BASE = "https://gtfs.ztp.krakow.pl/"
NAMES = ["VehiclePositions_A.pb", "VehiclePositions_T.pb"]

for name in NAMES:
    print("=" * 60, name)
    try:
        r = requests.get(BASE + name, timeout=15)
    except Exception as e:
        print("BLAD polaczenia:", e)
        continue
    print("status:", r.status_code, "| bajtow:", len(r.content))
    if r.status_code != 200:
        continue
    f = gtfs_realtime_pb2.FeedMessage()
    try:
        f.ParseFromString(r.content)
    except Exception as e:
        print("BLAD parsowania:", e)
        continue
    now = int(time.time())
    n = len(f.entity)
    with_pos = sum(1 for e in f.entity if e.HasField("vehicle") and e.vehicle.HasField("position"))
    with_trip = sum(1 for e in f.entity if e.HasField("vehicle") and e.vehicle.trip.trip_id)
    ages = sorted(now - e.vehicle.timestamp for e in f.entity if e.HasField("vehicle") and e.vehicle.timestamp)
    print(f"pojazdow: {n}  z pozycja: {with_pos}  z trip_id: {with_trip}")
    print(f"header.timestamp - teraz (s): {f.header.timestamp - now}")
    if ages:
        print(f"wiek pozycji (s): min={ages[0]} mediana={ages[len(ages)//2]} max={ages[-1]}")
    shown = 0
    for e in f.entity:
        if e.HasField("vehicle") and shown < 2:
            shown += 1
            print("--- przykladowy pojazd ---")
            print(e.vehicle)
