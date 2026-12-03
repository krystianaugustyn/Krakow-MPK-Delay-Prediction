"""Jednorazowy podgląd feedów ZTP. Uruchom: python inspect_feed.py  i wklej mi wynik."""
import time
import requests
from google.transit import gtfs_realtime_pb2

FEEDS = {"bus": "https://gtfs.ztp.krakow.pl/TripUpdates_A.pb",
         "tram": "https://gtfs.ztp.krakow.pl/TripUpdates_T.pb"}

for name, url in FEEDS.items():
    print("=" * 60, name)
    try:
        r = requests.get(url, timeout=15)
        f = gtfs_realtime_pb2.FeedMessage()
        f.ParseFromString(r.content)
    except Exception as e:
        print("BLAD:", e, "| status:", getattr(r, "status_code", "?"), "| bytes:", len(getattr(r, "content", b"")))
        continue
    now = int(time.time())
    n_stu = n_seq = n_delay = n_time = 0
    for e in f.entity:
        for s in e.trip_update.stop_time_update:
            n_stu += 1
            n_seq += s.HasField("stop_sequence")
            ev = s.arrival if s.HasField("arrival") else s.departure
            n_delay += ev.HasField("delay")
            n_time += ev.HasField("time")
    print(f"kursow: {len(f.entity)}  przystankow: {n_stu}  z stop_sequence: {n_seq}  z delay: {n_delay}  z time: {n_time}")
    print(f"header.timestamp - teraz (s): {f.header.timestamp - now}   (powinno byc ~0 do -60)")
    shown = 0
    for e in f.entity:
        tu = e.trip_update
        if len(tu.stop_time_update) >= 3 and shown < 2:
            shown += 1
            print("--- przykladowy kurs (pierwsze 3 przystanki) ---")
            print("trip:", tu.trip.trip_id, "route:", tu.trip.route_id, "start_date:", tu.trip.start_date,
                  "| przystankow na liscie:", len(tu.stop_time_update))
            for s in tu.stop_time_update[:3]:
                print(s)
                if s.HasField("arrival") and s.arrival.time:
                    print("   arrival.time - teraz (s):", s.arrival.time - now)
