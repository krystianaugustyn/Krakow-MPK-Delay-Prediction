#!/usr/bin/env python3
"""
Kolektor faktycznych przyjazdów komunikacji w Krakowie (ZTP, GTFS-RT TripUpdates), wersja 2.

Idea:
  * feed pokazuje tylko stan bieżący (przyszłe przystanki kursu + przewidywany czas),
  * co ~20 s pobieramy feed i trzymamy w pamięci stan każdego kursu,
  * gdy przystanek znika z początku listy kursu (pojazd go minął) zapisujemy JEDEN wiersz:
      - ostatnią predykcję sprzed przejechania,
      - moment zauważenia zniknięcia (gone_at wg feedu, gone_wall wg zegara komputera),
      - migawki predykcji ok. 15/10/5/3/1 min przed przyjazdem.
  * V2: feed ZTP często NIE podaje stop_sequence (większość autobusów i wszystkie tramwaje).
    Wtedy pozycję przystanku wyznaczamy z kolejności listy (patrz Tracker._positions).
  * gotowe wiersze trafiają do lokalnego pliku (spool), a do bazy lecą paczką co FLUSH_MINUTES.
"""
import json
import logging
import os
import signal
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import requests
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2
from psycopg.types.json import Jsonb


def _csv(name):
    return {x.strip() for x in os.getenv(name, "").split(",") if x.strip()}


DATABASE_URL = os.environ.get("DATABASE_URL", "")
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "20"))
FLUSH_MINUTES = float(os.getenv("FLUSH_MINUTES", "30"))
TRIP_GRACE_SECONDS = int(os.getenv("TRIP_GRACE_SECONDS", "120"))
SPOOL_PATH = Path(os.getenv("SPOOL_PATH", "spool.jsonl"))
TABLE = os.getenv("TABLE_NAME", "krakow_arrivals_v2")
ROUTES = _csv("ROUTES")
STOP_IDS = _csv("STOP_IDS")
VEHICLE_TYPES = _csv("VEHICLE_TYPES") or {"bus"}

ALL_FEEDS = {
    "bus": "https://gtfs.ztp.krakow.pl/TripUpdates_A.pb",
    "tram": "https://gtfs.ztp.krakow.pl/TripUpdates_T.pb",
}
FEEDS = {k: v for k, v in ALL_FEEDS.items() if k in VEHICLE_TYPES}
HORIZONS = (900, 600, 300, 180, 60)

POS_POLL_SECONDS = int(os.getenv("POS_POLL_SECONDS", "10"))
COLLECT_PREDICTIONS = os.getenv("COLLECT_PREDICTIONS", "1") == "1"
COLLECT_POSITIONS = os.getenv("COLLECT_POSITIONS", "1") == "1"
TABLE_ACTUAL = os.getenv("TABLE_ACTUAL", "krakow_actual_v3")
ALL_POS_FEEDS = {
    "bus": "https://gtfs.ztp.krakow.pl/VehiclePositions_A.pb",
    "tram": "https://gtfs.ztp.krakow.pl/VehiclePositions_T.pb",
}
POS_FEEDS = {k: v for k, v in ALL_POS_FEEDS.items() if k in VEHICLE_TYPES}

log = logging.getLogger("collector")


def local_date(ts):
    """
    Data (RRRRMMDD) w Polsce dla znacznika czasu. Feed nie podaje start_date, a ten sam numer kursu
    jeździ wielu dniach (np. pon-śr), więc bez daty kolejne dni byłyby odrzucane jako duplikaty.
    Czas letni liczony ręcznie wg reguły UE (od ostatniej niedzieli marca do ostatniej niedzieli
    października, godz. 01:00 UTC), żeby nie wymagać żadnych dodatkowych bibliotek.
    """
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)

    def last_sunday(month):
        d = datetime(dt.year, month, 31, 1, tzinfo=timezone.utc)
        return d - timedelta(days=(d.weekday() + 1) % 7)

    offset = 2 if last_sunday(3) <= dt < last_sunday(10) else 1
    return (dt + timedelta(hours=offset)).strftime("%Y%m%d")


def _pred_and_delay(stu):
    """Zwraca (przewidywany czas epoch | None, opóźnienie s | None)."""
    pred = delay = None
    for name in ("arrival", "departure"):
        if stu.HasField(name):
            ev = getattr(stu, name)
            if pred is None and ev.HasField("time") and ev.time:
                pred = ev.time
            if delay is None and ev.HasField("delay"):
                delay = ev.delay
    return pred, delay


class Tracker:
    def __init__(self, vehicle_type, url):
        self.vehicle_type = vehicle_type
        self.url = url
        self.interval = POLL_SECONDS
        self.trips = {}
        self.last_feed_ts = 0
        self.counts = Counter()

    def poll(self, session):
        last_err = None
        for _ in range(2):  # feed czasem przychodzi ucięty -> jedna powtórka
            try:
                resp = session.get(self.url, timeout=15)
                resp.raise_for_status()
                feed = gtfs_realtime_pb2.FeedMessage()
                feed.ParseFromString(resp.content)
                return self.process(feed)
            except (DecodeError, requests.RequestException) as e:
                last_err = e
                self.counts["fetch_retry"] += 1
                time.sleep(1.5)
        raise last_err

    # -- pozycje przystanków ---------------------------------------------------
    def _positions(self, trip, tu):
        """
        Zwraca listę (idx, stop_key, stop_id, pred, delay) w kolejności jazdy.
        idx rośnie wzdłuż trasy; przystanki z początku listy, które zniknęły, mają mniejszy idx.
          * z stop_sequence: idx = stop_sequence
          * bez: pierwszy widziany układ listy to "baza", a kolejne listy są jej końcówkami;
            idx = przesunięcie końcówki w bazie + pozycja. Dzięki temu działają też pętle
            (ten sam przystanek dwa razy).
        """
        stus = list(tu.stop_time_update)
        if not stus:
            return []
        has_seq = all(s.HasField("stop_sequence") for s in stus)
        mode = "seq" if has_seq else "pos"
        if trip.get("mode") != mode:
            if trip.get("stops"):
                self.counts["mode_switch_dropped"] += len(trip["stops"])
            trip["stops"] = {}
            trip["mode"] = mode
            trip["base"] = None
        out = []
        if mode == "seq":
            for s in stus:
                p, d = _pred_and_delay(s)
                out.append((s.stop_sequence, f"s{s.stop_sequence}", s.stop_id, p, d))
            return out

        ids = [s.stop_id for s in stus]
        base = trip["base"]
        k = None
        if base is not None:
            m = min(len(ids), 4)
            for cand in range(trip.get("k", 0), len(base) - m + 1):
                if base[cand:cand + m] == ids[:m]:
                    k = cand
                    break
        if k is None:  # pierwszy raz albo trasa się zmieniła (objazd) -> nowa baza
            if base is not None:
                self.counts["rebased_dropped"] += len(trip["stops"])
            trip["stops"] = {}
            trip["base"] = base = ids
            k = 0
        trip["k"] = k
        # lista dłuższa niż końcówka bazy (feed dołożył przystanki) -> przedłuż bazę
        if k + len(ids) > len(base):
            trip["base"] = base = base[:k] + ids
        for j, s in enumerate(stus):
            idx = k + j
            occ = base[:idx].count(s.stop_id)
            p, d = _pred_and_delay(s)
            out.append((idx, f"{s.stop_id}#{occ}", s.stop_id, p, d))
        return out

    # -- logika --------------------------------------------------------------
    def process(self, feed, wall=None):
        feed_ts = feed.header.timestamp or int(time.time())
        if feed_ts == self.last_feed_ts:
            self.counts["duplicate_feed"] += 1
            return []
        self.last_feed_ts = feed_ts
        wall = wall if wall is not None else time.time()
        self.counts["polls"] += 1
        finished = []

        for entity in feed.entity:
            if not entity.HasField("trip_update"):
                continue
            tu = entity.trip_update
            route_id = tu.trip.route_id
            if ROUTES and route_id not in ROUTES:
                continue

            trip_key = (tu.trip.trip_id, tu.trip.start_date)
            trip = self.trips.get(trip_key)
            if trip is None:
                trip = self.trips[trip_key] = {"stops": {}, "date": local_date(feed_ts)}
            entries = self._positions(trip, tu)
            if not entries:
                continue
            trip["route_id"] = route_id
            trip["vehicle_id"] = tu.vehicle.id if tu.HasField("vehicle") else None
            trip["last_seen"] = feed_ts
            trip["last_wall"] = wall

            min_idx = min(e[0] for e in entries)

            for idx, stop_key, stop_id, pred, delay in entries:
                if STOP_IDS and stop_id not in STOP_IDS:
                    continue
                rec = trip["stops"].get(idx)
                if rec is None:
                    rec = trip["stops"][idx] = {
                        "stop_key": stop_key,
                        "stop_sequence": idx if trip["mode"] == "seq" else None,
                        "stop_id": stop_id,
                        "first_seen": feed_ts,
                        "snap": {},
                    }
                rec["last_seen"] = feed_ts
                rec["pred"] = pred
                rec["delay"] = delay
                if pred is not None:
                    tta = pred - feed_ts
                    for h in HORIZONS:
                        if h not in rec["snap"] and h * 0.4 < tta <= h:
                            rec["snap"][h] = [feed_ts, pred]

            for idx in [i for i in trip["stops"] if i < min_idx]:
                finished.append(self._finish(trip, trip_key, idx, feed_ts, wall, "passed"))

        # Kursy, które zniknęły z feedu
        for trip_key in [
            k for k, t in self.trips.items() if feed_ts - t["last_seen"] > TRIP_GRACE_SECONDS
        ]:
            trip = self.trips.pop(trip_key)
            for idx in sorted(trip["stops"]):
                rec = trip["stops"][idx]
                # przystanki, których przyjazd był tuż-tuż przed zniknięciem kursu
                # (typowo koniec trasy) = niższa jakość, osobny status
                if rec["pred"] is not None and rec["pred"] - trip["last_seen"] <= 120:
                    finished.append(self._finish(trip, trip_key, idx, None, None, "trip_gone"))
                else:
                    self.counts["dropped_lost_trip"] += 1

        return finished

    def _finish(self, trip, trip_key, idx, gone_at, gone_wall, status):
        rec = trip["stops"].pop(idx)
        self.counts[status] += 1
        pred, delay = rec["pred"], rec["delay"]
        return {
            "vehicle_type": self.vehicle_type,
            "trip_id": trip_key[0],
            "service_date": trip_key[1] or trip["date"],
            "stop_key": rec["stop_key"],
            "stop_sequence": rec["stop_sequence"],
            "route_id": trip["route_id"],
            "vehicle_id": trip["vehicle_id"],
            "stop_id": rec["stop_id"],
            "status": status,
            "first_seen": rec["first_seen"],
            "last_seen": rec["last_seen"],
            "gone_at": gone_at,
            "gone_wall": gone_wall,
            "last_pred": pred,
            "last_delay_s": delay,
            "scheduled": (pred - delay) if pred is not None and delay is not None else None,
            "snapshots": {str(h): v for h, v in rec["snap"].items()},
        }

    def stats(self):
        tracked = sum(len(t["stops"]) for t in self.trips.values())
        return f"[{self.vehicle_type}] trips={len(self.trips)} tracked_stops={tracked} " + " ".join(
            f"{k}={v}" for k, v in sorted(self.counts.items())
        )


class PositionTracker:
    """
    Faktyczne przyjazdy z feedu VehiclePositions (GPS pojazdu).
    Pojazd podaje: kurs, current_stop_sequence (do którego przystanku jedzie) i current_status
    (IN_TRANSIT_TO / STOPPED_AT). Przyjazd na przystanek k to:
      * 'stopped'  - pierwszy raport STOPPED_AT dla k (arrival in (lo_ts, hi_ts])
      * 'interp'   - pojazd nie zgłosił postoju; przyjazd między ostatnim raportem w drodze do k
                     a pierwszym raportem z numerem > k (est_ts = środek przedziału)
      * 'skipped'  - przystanek pominięty między dwoma raportami (słabsza jakość)
      * 'stopped_first' - pierwszy raport po starcie skryptu już był STOPPED_AT (brak lo_ts)
    """

    def __init__(self, vehicle_type, url):
        self.vehicle_type = vehicle_type
        self.url = url
        self.interval = POS_POLL_SECONDS
        self.veh = {}
        self.last_feed_ts = 0
        self.counts = Counter()

    def poll(self, session):
        last_err = None
        for _ in range(2):
            try:
                resp = session.get(self.url, timeout=15)
                resp.raise_for_status()
                feed = gtfs_realtime_pb2.FeedMessage()
                feed.ParseFromString(resp.content)
                return self.process(feed)
            except (DecodeError, requests.RequestException) as e:
                last_err = e
                self.counts["fetch_retry"] += 1
                time.sleep(1.5)
        raise last_err

    def _row(self, st, seq, stop_id, method, lo, hi, left, stopped=None):
        if STOP_IDS and (stop_id is None or stop_id not in STOP_IDS):
            return None
        est = hi if method in ("stopped", "stopped_first") else (lo + hi) // 2
        self.counts[method] += 1
        return {
            "kind": "actual",
            "vehicle_type": self.vehicle_type,
            "trip_id": st["trip"][0],
            "service_date": st["trip"][1] or st["date"],
            "stop_sequence": seq,
            "route_id": st["route"],
            "vehicle_id": st["vid"],
            "stop_id": stop_id,
            "method": method,
            "lo_ts": lo,
            "hi_ts": hi,
            "est_ts": est,
            "left_ts": left,
            "stopped_lat": stopped["lat"] if stopped else None,
            "stopped_lon": stopped["lon"] if stopped else None,
            "speed": stopped["speed"] if stopped else None,
        }

    def _close_stop(self, st, new_ts):
        """Zamyka przystanek, do którego pojazd jechał, w chwili pierwszego raportu po nim."""
        cur = st["cur"]
        if cur["stopped"] is not None:
            method = "stopped" if cur["lo"] is not None else "stopped_first"
            return self._row(st, st["seq"], cur["stop_id"], method, cur["lo"],
                             cur["stopped"]["ts"], new_ts, cur["stopped"])
        if cur["lo"] is None:
            self.counts["dropped_unknown_start"] += 1
            return None
        return self._row(st, st["seq"], cur["stop_id"], "interp", cur["lo"], new_ts, new_ts)

    @staticmethod
    def _observe(cur, obs, stopped):
        cur["last_ts"] = obs["ts"]
        if cur["stopped"] is None:
            if stopped:
                cur["stopped"] = obs
            else:
                cur["lo"] = obs["ts"]  # jeszcze w drodze, więc przyjazd jest później
        if obs["stop_id"]:
            cur["stop_id"] = obs["stop_id"]

    def _new_state(self, vid, trip_key, route_id, seq, obs, stopped):
        st = {
            "trip": trip_key, "route": route_id, "vid": vid, "seq": seq, "ts": obs["ts"],
            "date": local_date(obs["ts"]),
            "cur": {"stop_id": None, "lo": None, "stopped": None, "last_ts": None},
        }
        self._observe(st["cur"], obs, stopped)
        return st

    def process(self, feed):
        feed_ts = feed.header.timestamp or int(time.time())
        if feed_ts == self.last_feed_ts:
            self.counts["duplicate_feed"] += 1
            return []
        self.last_feed_ts = feed_ts
        self.counts["polls"] += 1
        rows = []
        stopped_enum = gtfs_realtime_pb2.VehiclePosition.STOPPED_AT

        for e in feed.entity:
            if not e.HasField("vehicle"):
                continue
            v = e.vehicle
            if not v.trip.trip_id or not v.HasField("position") or not v.timestamp:
                continue
            route_id = v.trip.route_id  # tramwaje nie mają route_id, ROUTES ich nie filtruje
            if ROUTES and route_id and route_id not in ROUTES:
                continue
            vid = v.vehicle.id or v.vehicle.label or e.id
            ts = v.timestamp
            seq = v.current_stop_sequence
            stopped = v.current_status == stopped_enum
            obs = {
                "ts": ts, "lat": v.position.latitude, "lon": v.position.longitude,
                "speed": v.position.speed if v.position.HasField("speed") else None,
                "stop_id": v.stop_id or None,
            }
            trip_key = (v.trip.trip_id, v.trip.start_date)
            st = self.veh.get(vid)
            if st is not None and ts <= st["ts"]:
                continue  # ten sam raport co poprzednio

            if st is None or st["trip"] != trip_key:
                if st is not None:
                    if st["cur"]["stopped"] is not None:
                        rows.append(self._close_stop(st, ts))  # koniec trasy na ostatnim przystanku
                    else:
                        self.counts["trip_end_no_stop"] += 1
                self.veh[vid] = self._new_state(vid, trip_key, route_id, seq, obs, stopped)
                continue

            if seq == st["seq"]:
                self._observe(st["cur"], obs, stopped)
            elif seq > st["seq"]:
                rows.append(self._close_stop(st, ts))
                for k in range(st["seq"] + 1, seq):
                    rows.append(self._row(st, k, None, "skipped", st["ts"], ts, ts))
                st["cur"] = {"stop_id": None, "lo": st["ts"], "stopped": None, "last_ts": None}
                st["seq"] = seq
                self._observe(st["cur"], obs, stopped)
            else:
                self.counts["seq_backwards"] += 1
                self.veh[vid] = self._new_state(vid, trip_key, route_id, seq, obs, stopped)
                continue
            st["ts"] = ts

        for vid in [k for k, s in self.veh.items() if feed_ts - s["ts"] > 1800]:
            st = self.veh.pop(vid)
            if st["cur"]["stopped"] is not None:
                rows.append(self._close_stop(st, st["ts"]))
        return [r for r in rows if r]

    def stats(self):
        return f"[{self.vehicle_type}-gps] vehicles={len(self.veh)} " + " ".join(
            f"{k}={v}" for k, v in sorted(self.counts.items())
        )


DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    vehicle_type  TEXT        NOT NULL,
    trip_id       TEXT        NOT NULL,
    service_date  TEXT        NOT NULL DEFAULT '',
    stop_key      TEXT        NOT NULL,   -- s<stop_sequence> albo <stop_id>#<n-te wystąpienie na trasie>
    stop_sequence INT,                    -- tylko gdy feed go podaje
    route_id      TEXT,
    vehicle_id    TEXT,
    stop_id       TEXT,
    status        TEXT        NOT NULL,   -- passed (dobre) | trip_gone (słabsze: kurs zniknął z feedu)
    first_seen    TIMESTAMPTZ,
    last_seen     TIMESTAMPTZ,
    gone_at       TIMESTAMPTZ,            -- czas z nagłówka feedu, gdy przystanek zniknął
    gone_wall     TIMESTAMPTZ,            -- zegar komputera w tym samym momencie (kontrola strefy czasowej feedu)
    last_pred     TIMESTAMPTZ,            -- ostatnia predykcja przyjazdu
    last_delay_s  INT,                    -- ostatnie opóźnienie z feedu (bywa puste)
    scheduled     TIMESTAMPTZ,            -- last_pred - last_delay (puste gdy brak opóźnienia)
    snapshots     JSONB,
    PRIMARY KEY (vehicle_type, trip_id, service_date, stop_key)
)
"""

INSERT_SQL = f"""
INSERT INTO {TABLE}
 (vehicle_type, trip_id, service_date, stop_key, stop_sequence, route_id, vehicle_id, stop_id, status,
  first_seen, last_seen, gone_at, gone_wall, last_pred, last_delay_s, scheduled, snapshots)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT DO NOTHING
"""


DDL_ACTUAL = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ACTUAL} (
    vehicle_type  TEXT        NOT NULL,
    trip_id       TEXT        NOT NULL,
    service_date  TEXT        NOT NULL DEFAULT '',
    stop_sequence INT         NOT NULL,
    route_id      TEXT,
    vehicle_id    TEXT,
    stop_id       TEXT,                   -- puste dla method='skipped' (doliczysz z rozkładu GTFS)
    method        TEXT        NOT NULL,   -- stopped | interp | skipped | stopped_first
    lo_ts         TIMESTAMPTZ,            -- przyjazd był PO tym czasie (ostatni raport w drodze)
    hi_ts         TIMESTAMPTZ,            -- przyjazd był DO tego czasu
    est_ts        TIMESTAMPTZ,            -- najlepsze oszacowanie faktycznego przyjazdu
    left_ts       TIMESTAMPTZ,            -- pierwszy raport po tym przystanku
    stopped_lat   DOUBLE PRECISION,
    stopped_lon   DOUBLE PRECISION,
    speed         REAL,
    PRIMARY KEY (vehicle_type, trip_id, service_date, stop_sequence)
)
"""

INSERT_ACTUAL = f"""
INSERT INTO {TABLE_ACTUAL}
 (vehicle_type, trip_id, service_date, stop_sequence, route_id, vehicle_id, stop_id, method,
  lo_ts, hi_ts, est_ts, left_ts, stopped_lat, stopped_lon, speed)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT DO NOTHING
"""


def _ts(x):
    return datetime.fromtimestamp(x, tz=timezone.utc) if x is not None else None


def append_spool(rows):
    if not rows:
        return
    with SPOOL_PATH.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def flush_spool():
    if not SPOOL_PATH.exists():
        return 0
    pred, actual = [], []
    with SPOOL_PATH.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                if r.get("kind") == "actual":
                    actual.append(
                        (
                            r["vehicle_type"], r["trip_id"], r["service_date"], r["stop_sequence"],
                            r["route_id"], r["vehicle_id"], r["stop_id"], r["method"],
                            _ts(r["lo_ts"]), _ts(r["hi_ts"]), _ts(r["est_ts"]), _ts(r["left_ts"]),
                            r["stopped_lat"], r["stopped_lon"], r["speed"],
                        )
                    )
                else:
                    stop_key = r.get("stop_key") or f"s{r['stop_sequence']}"
                    pred.append(
                        (
                            r["vehicle_type"], r["trip_id"], r["service_date"], stop_key,
                            r.get("stop_sequence"), r["route_id"], r["vehicle_id"], r["stop_id"],
                            r["status"], _ts(r["first_seen"]), _ts(r["last_seen"]),
                            _ts(r["gone_at"]), _ts(r.get("gone_wall")), _ts(r["last_pred"]),
                            r["last_delay_s"], _ts(r["scheduled"]), Jsonb(r["snapshots"]),
                        )
                    )
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
    if not pred and not actual:
        SPOOL_PATH.unlink(missing_ok=True)
        return 0
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=30) as conn:
            with conn.cursor() as cur:
                if pred:
                    cur.execute(DDL)
                    cur.executemany(INSERT_SQL, pred)
                if actual:
                    cur.execute(DDL_ACTUAL)
                    cur.executemany(INSERT_ACTUAL, actual)
        SPOOL_PATH.unlink(missing_ok=True)
        return len(pred) + len(actual)
    except Exception as e:
        log.error("Błąd zapisu do bazy (%d+%d wierszy czeka w %s): %s", len(pred), len(actual), SPOOL_PATH, e)
        return -1


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not DATABASE_URL:
        raise SystemExit("Ustaw zmienną DATABASE_URL (connection string z Neona).")
    if not FEEDS:
        raise SystemExit("VEHICLE_TYPES musi zawierać 'bus' i/lub 'tram'.")

    trackers = []
    if COLLECT_POSITIONS:
        trackers += [PositionTracker(vt, url) for vt, url in POS_FEEDS.items()]
    if COLLECT_PREDICTIONS:
        trackers += [Tracker(vt, url) for vt, url in FEEDS.items()]
    if not trackers:
        raise SystemExit("Włącz COLLECT_POSITIONS=1 i/lub COLLECT_PREDICTIONS=1.")

    log.info(
        "Start v3: pozycje=%s predykcje=%s flush=%smin routes=%s stops=%s",
        COLLECT_POSITIONS, COLLECT_PREDICTIONS, FLUSH_MINUTES, sorted(ROUTES) or "ALL", sorted(STOP_IDS) or "ALL",
    )

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    n = flush_spool()
    if n:
        log.info("Dosłano ze spoola: %s", n)

    session = requests.Session()
    session.headers["User-Agent"] = "krakow-delay-collector/3.0 (hobby project)"

    due = {id(tr): 0.0 for tr in trackers}
    last_flush = last_stats = time.monotonic()

    while not stop.is_set():
        now = time.monotonic()
        for tr in trackers:
            if now >= due[id(tr)]:
                due[id(tr)] = now + tr.interval
                try:
                    append_spool(tr.poll(session))
                except Exception as e:
                    log.warning("Błąd pobierania %s (%s): %s", tr.vehicle_type, type(tr).__name__, e)

        now = time.monotonic()
        if now - last_stats >= 300:
            for tr in trackers:
                log.info(tr.stats())
            last_stats = now
        if now - last_flush >= FLUSH_MINUTES * 60:
            n = flush_spool()
            if n >= 0:
                log.info("Flush do bazy: %s wierszy", n)
            last_flush = now

        stop.wait(1.0)

    log.info("Zatrzymywanie, ostatni flush...")
    flush_spool()


if __name__ == "__main__":
    main()
