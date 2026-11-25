import os
from datetime import datetime, timezone
import requests
import psycopg
from google.transit import gtfs_realtime_pb2

FEEDS = {
    "tram": "https://gtfs.ztp.krakow.pl/TripUpdates_T.pb",
    "bus": "https://gtfs.ztp.krakow.pl/TripUpdates_A.pb",
}

DATABASE_URL = os.environ["DATABASE_URL"]


def init_db(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS krakow_delays (
                id SERIAL PRIMARY KEY,
                collected_at TIMESTAMPTZ NOT NULL,
                vehicle_type TEXT NOT NULL,
                trip_id TEXT,
                route_id TEXT,
                stop_id TEXT,
                stop_sequence INT,
                delay_seconds INT,
                predicted_time TIMESTAMPTZ
            )
        """)
        cur.execute("ALTER TABLE krakow_delays ADD COLUMN IF NOT EXISTS stop_sequence INT")
        cur.execute("ALTER TABLE krakow_delays ADD COLUMN IF NOT EXISTS predicted_time TIMESTAMPTZ")
    conn.commit()


def fetch_delays(vehicle_type, url):
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(resp.content)

    now = datetime.now(timezone.utc)
    rows = []

    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue

        tu = entity.trip_update
        if not tu.stop_time_update:
            continue

        stu = tu.stop_time_update[0]
        delay = None
        pred_ts = None

        if stu.HasField("arrival"):
            if stu.arrival.HasField("delay"):
                delay = stu.arrival.delay
            if stu.arrival.HasField("time"):
                pred_ts = stu.arrival.time

        if stu.HasField("departure"):
            if delay is None and stu.departure.HasField("delay"):
                delay = stu.departure.delay
            if pred_ts is None and stu.departure.HasField("time"):
                pred_ts = stu.departure.time

        predicted_time = (
            datetime.fromtimestamp(pred_ts, tz=timezone.utc)
            if pred_ts is not None
            else None
        )
        stop_seq = stu.stop_sequence if stu.HasField("stop_sequence") else None

        if delay is not None or predicted_time is not None:
            rows.append((
                now,
                vehicle_type,
                tu.trip.trip_id,
                tu.trip.route_id,
                stu.stop_id,
                stop_seq,
                delay,
                predicted_time,
            ))

    print(f"[{vehicle_type}] Zapisano wierszy: {len(rows)}")
    return rows


def main():
    all_rows = []
    for v_type, url in FEEDS.items():
        try:
            all_rows.extend(fetch_delays(v_type, url))
        except Exception as e:
            print(f"Błąd pobierania {v_type}: {e}")

    if not all_rows:
        print("Brak danych.")
        return

    with psycopg.connect(DATABASE_URL) as conn:
        init_db(conn)
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO krakow_delays
                (collected_at, vehicle_type, trip_id, route_id, stop_id, stop_sequence, delay_seconds, predicted_time)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                all_rows,
            )
        conn.commit()

    print(f"Sukces! Łącznie zapisano {len(all_rows)} rekordów.")


if __name__ == "__main__":
    main()