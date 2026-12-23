#!/usr/bin/env python3
"""
Wgrywa rozkład jazdy (GTFS ZTP) do bazy, żeby dało się zobaczyć czas PLANOWY obok faktycznego.

  python load_schedule.py             # użyje gtfs_bus.zip / gtfs_tram.zip z folderu (pobierze, jeśli ich brak)
  python load_schedule.py --refresh   # pobierze rozkład od nowa (zrób tak, gdy ZTP wyda nowy rozkład)

Co robi:
  * z rozkładu bierze tylko twoje linie (ROUTES dla autobusów, TRAM_LINES dla tramwajów),
  * zapisuje je do tabeli gtfs_schedule (kurs, nr przystanku, godzina planowa, kierunek),
  * tworzy widok v_przyjazdy: faktyczny przyjazd z krakow_actual_v3 + czas planowy + opóźnienie.
Można uruchamiać wielokrotnie, nic się nie dubluje.
"""
import csv
import io
import os
import sys
import zipfile
from pathlib import Path

import psycopg
import requests


def load_dotenv(path=".env"):
    """Wczytuje .env, jeśli zmienne nie są jeszcze ustawione (działa też w Windows)."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()


def _csv(name, default=""):
    return {x.strip() for x in os.getenv(name, default).split(",") if x.strip()}


DATABASE_URL = os.environ.get("DATABASE_URL", "")
BUS_ROUTES = _csv("ROUTES")  # puste = wszystkie linie autobusowe (UWAGA: to ok. 1,5 mln wierszy)
TRAM_LINES = _csv("TRAM_LINES", "5,7,18")
SOURCES = {
    "bus": ("gtfs_bus.zip", "https://gtfs.ztp.krakow.pl/GTFS_KRK_A.zip"),
    "tram": ("gtfs_tram.zip", "https://gtfs.ztp.krakow.pl/GTFS_KRK_T.zip"),
}

DDL = """
CREATE TABLE IF NOT EXISTS gtfs_schedule (
    trip_id       TEXT NOT NULL,
    stop_sequence INT  NOT NULL,
    stop_id       TEXT NOT NULL,
    vehicle_type  TEXT NOT NULL,
    line          TEXT,            -- numer linii (dla tramwajów też, choć feed GPS go nie podaje)
    headsign      TEXT,            -- kierunek, np. "Rżąka"
    arrival_sec   INT  NOT NULL,   -- godzina planowa w sekundach od północy (może być > 86400 po północy)
    PRIMARY KEY (trip_id, stop_sequence)
)
"""

# widok: faktyczny przyjazd + planowy + opóźnienie
VIEW = """
CREATE OR REPLACE VIEW v_przyjazdy AS
SELECT a.vehicle_type,
       COALESCE(NULLIF(a.route_id, ''), s.line)                    AS linia,
       s.headsign                                                   AS kierunek,
       COALESCE(a.stop_id, s.stop_id)                               AS stop_id,  -- dla 'skipped' z rozkładu
       a.stop_sequence,
       a.method,
       p.planowo                                                    AS planowo,
       a.est_ts                                                     AS faktycznie,
       round(extract(epoch FROM a.est_ts - p.planowo))::int         AS opoznienie_s,
       a.lo_ts                                                      AS najwczesniej,
       a.hi_ts                                                      AS najpozniej,
       round(extract(epoch FROM a.hi_ts - a.lo_ts))::int            AS przedzial_s,
       a.trip_id
FROM krakow_actual_v3 a
LEFT JOIN gtfs_schedule s
       ON s.trip_id = a.trip_id AND s.stop_sequence = a.stop_sequence
LEFT JOIN LATERAL (
    -- kurs jedzie danego dnia; bierzemy dzień (dziś albo wczoraj, dla kursów po północy),
    -- przy którym czas planowy wypada najbliżej faktycznego
    SELECT (d + make_interval(secs => s.arrival_sec)) AT TIME ZONE 'Europe/Warsaw' AS planowo
    FROM generate_series(
             ((a.est_ts AT TIME ZONE 'Europe/Warsaw')::date - 1)::timestamp,
             ((a.est_ts AT TIME ZONE 'Europe/Warsaw')::date)::timestamp,
             interval '1 day') AS d
    WHERE s.arrival_sec IS NOT NULL
    ORDER BY abs(extract(epoch FROM ((d + make_interval(secs => s.arrival_sec))
                                     AT TIME ZONE 'Europe/Warsaw') - a.est_ts))
    LIMIT 1
) p ON true
"""

INSERT = """
INSERT INTO gtfs_schedule (trip_id, stop_sequence, stop_id, vehicle_type, line, headsign, arrival_sec)
VALUES (%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (trip_id, stop_sequence) DO UPDATE SET
  stop_id = EXCLUDED.stop_id, line = EXCLUDED.line,
  headsign = EXCLUDED.headsign, arrival_sec = EXCLUDED.arrival_sec
"""


def hms_to_sec(t):
    h, m, s = (int(x) for x in t.strip().split(":"))
    return h * 3600 + m * 60 + s


def read_csv(z, name):
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def get_zip(kind, refresh):
    fname, url = SOURCES[kind]
    path = Path(fname)
    if refresh or not path.exists():
        print(f"Pobieram rozkład {kind} ({url})...")
        r = requests.get(url, timeout=300)
        r.raise_for_status()
        path.write_bytes(r.content)
    return zipfile.ZipFile(path)


def collect_rows(kind, refresh):
    z = get_zip(kind, refresh)
    routes = {r["route_id"]: r["route_short_name"] for r in read_csv(z, "routes.txt")}
    if kind == "bus":
        wanted_lines = BUS_ROUTES
    else:
        wanted_lines = TRAM_LINES
    trips = {}
    for r in read_csv(z, "trips.txt"):
        line = routes.get(r["route_id"], r["route_id"])
        if not wanted_lines or line in wanted_lines or r["route_id"] in wanted_lines:
            trips[r["trip_id"]] = (line, r.get("trip_headsign", ""))
    out = []
    for r in read_csv(z, "stop_times.txt"):
        t = trips.get(r["trip_id"])
        if t is None:
            continue
        out.append((r["trip_id"], int(r["stop_sequence"]), r["stop_id"], kind, t[0], t[1],
                    hms_to_sec(r["arrival_time"] or r["departure_time"])))
    print(f"  {kind}: kursów {len(trips)}, wierszy rozkładu {len(out)}")
    return out


def main():
    refresh = "--refresh" in sys.argv
    if not DATABASE_URL:
        raise SystemExit("Brak DATABASE_URL (ustaw w .env w tym folderze).")
    rows = []
    for kind in ("bus", "tram"):
        rows += collect_rows(kind, refresh)
    if not rows:
        raise SystemExit("Nic nie znaleziono: sprawdź ROUTES i TRAM_LINES w .env.")
    with psycopg.connect(DATABASE_URL, connect_timeout=30) as conn:
        with conn.cursor() as cur:
            cur.execute(DDL)
            cur.executemany(INSERT, rows)
        conn.commit()
        with conn.cursor() as cur:
            try:
                # widok to tylko zapytanie (żadne dane nie giną), więc zawsze tworzymy go od nowa;
                # CREATE OR REPLACE nie pozwala zmieniać kolejności kolumn
                cur.execute("DROP VIEW IF EXISTS v_przyjazdy")
                cur.execute(VIEW)
                conn.commit()
            except psycopg.errors.UndefinedTable:
                conn.rollback()
                print("Uwaga: brak tabeli krakow_actual_v3 (uruchom najpierw collector.py), widok nie powstał.")
    print(f"Gotowe: {len(rows)} wierszy w gtfs_schedule. Widok v_przyjazdy utworzony.")


if __name__ == "__main__":
    main()
