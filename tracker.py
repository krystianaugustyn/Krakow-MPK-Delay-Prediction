"""Śledzenie pojazdów na żywo z GTFS-Realtime (VehiclePositions).

Co kilka sekund pobiera pozycje i zapisuje, kiedy pojazd był na kolejnych przystankach
(te same kolumny co w dataset.parquet).
"""
import logging
import os
import threading
from datetime import timedelta

import pandas as pd
import requests
from google.transit import gtfs_realtime_pb2

from gtfs_rozklad import PACZKI, STREFA, URL

STOPPED_AT = gtfs_realtime_pb2.VehiclePosition.STOPPED_AT
CO_ILE_S = float(os.environ.get("CO_ILE_S", "10"))
MAX_LUKA_S = 600
PAMIEC_H = 3

log = logging.getLogger("tracker")


def pobierz_feed(litera):
    r = requests.get(f"{URL}/VehiclePositions_{litera}.pb", timeout=15)
    r.raise_for_status()
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(r.content)
    return feed


class Tracker:
    def __init__(self, rozklad):
        self.rozklad = rozklad
        self.stan = {}           # (service_date, trip_id) -> ostatnia pozycja
        self.obserwacje = {}     # (service_date, trip_id, stop_sequence) -> wiersz
        self.ostatni_odczyt = None
        self._blokada = threading.Lock()
        self._stop = threading.Event()
        self._cache_kursow = {}

    # --- rozkład ---------------------------------------------------------
    def _postoje_kursu(self, trip_id):
        if trip_id not in self._cache_kursow:
            if trip_id not in self.rozklad.postoje.index:
                return None
            st = self.rozklad.postoje.loc[[trip_id]]
            self._cache_kursow[trip_id] = {
                int(s): (str(p), int(t))
                for s, p, t in zip(st["stop_sequence"], st["stop_id"], st["sek"])
            }
        return self._cache_kursow[trip_id]

    def _doba(self, v, ts, sek):
        """service_date: z feedu, a jak brak - ta doba, w której plan jest najbliżej 'teraz'."""
        if v.trip.start_date:
            return v.trip.start_date
        dzis = ts.tz_convert(STREFA).date()
        kandydaci = [(dzis - timedelta(days=i)).strftime("%Y%m%d") for i in (0, 1, -1)]
        return min(kandydaci, key=lambda d: abs(ts - self.rozklad.planowany(d, sek)))

    # --- przetwarzanie ----------------------------------------------------
    def przetworz(self, feed, typ):
        for e in feed.entity:
            if not e.HasField("vehicle"):
                continue
            v = e.vehicle
            trip_id = v.trip.trip_id
            postoje = self._postoje_kursu(trip_id)
            if not postoje:
                continue
            if v.HasField("current_stop_sequence"):
                seq = int(v.current_stop_sequence)
            else:
                pasujace = [s for s, (p, _) in postoje.items() if p == v.stop_id]
                if not pasujace:
                    continue
                seq = pasujace[0]
            if seq not in postoje:
                continue
            ts = pd.Timestamp(v.timestamp or feed.header.timestamp, unit="s", tz="UTC")
            doba = self._doba(v, ts, postoje[seq][1])
            stoi = v.HasField("current_status") and v.current_status == STOPPED_AT
            pojazd = v.vehicle.id or v.vehicle.label or "?"
            self._aktualizuj(doba, trip_id, pojazd, typ, seq, stoi, ts, postoje)

    def _zapisz(self, doba, trip_id, pojazd, typ, seq, est_ts, znane_od, window_s, metoda, postoje):
        klucz = (doba, trip_id, seq)
        if klucz in self.obserwacje or seq not in postoje:
            return
        stop_id, sek = postoje[seq]
        opoznienie = (est_ts - self.rozklad.planowany(doba, sek)).total_seconds() / 60
        self.obserwacje[klucz] = {
            "service_date": doba, "trip_id": trip_id, "stop_sequence": seq,
            "stop_id": stop_id, "vehicle_type": typ, "vehicle_id": pojazd,
            "method": metoda, "est_ts": est_ts, "znane_od": znane_od, "window_s": float(window_s),
            "delay_min": opoznienie,
        }

    def _aktualizuj(self, doba, trip_id, pojazd, typ, seq, stoi, ts, postoje):
        klucz = (doba, trip_id)
        poprz = self.stan.get(klucz)
        if poprz and ts <= poprz["ts"]:
            return
        if poprz and seq >= poprz["seq"]:
            luka = (ts - poprz["ts"]).total_seconds()
            if luka <= MAX_LUKA_S:
                # przystanki, które pojazd minął między dwoma odczytami
                pierwszy = poprz["seq"] + 1 if poprz["stoi"] else poprz["seq"]
                miniete = [s for s in sorted(postoje) if pierwszy <= s < seq]
                for i, s in enumerate(miniete, start=1):
                    est = poprz["ts"] + (ts - poprz["ts"]) * (i / (len(miniete) + 1))
                    self._zapisz(doba, trip_id, pojazd, typ, s, est, ts, luka, "interp", postoje)
                if stoi:
                    self._zapisz(doba, trip_id, pojazd, typ, seq, ts, ts, luka, "stopped", postoje)
        self.stan[klucz] = {"seq": seq, "stoi": stoi, "ts": ts, "vehicle_id": pojazd}

    def _sprzataj(self, teraz):
        granica = teraz - pd.Timedelta(hours=PAMIEC_H)
        self.obserwacje = {k: o for k, o in self.obserwacje.items() if o["est_ts"] > granica}
        self.stan = {k: s for k, s in self.stan.items() if s["ts"] > granica}

    def odswiez(self):
        for litera, typ in PACZKI.items():
            try:
                feed = pobierz_feed(litera)
                with self._blokada:
                    self.przetworz(feed, typ)
                    self.ostatni_odczyt = pd.Timestamp.now(tz="UTC")
            except Exception:
                log.exception("Nie udało się odczytać feedu %s", litera)
        with self._blokada:
            self._sprzataj(pd.Timestamp.now(tz="UTC"))

    # --- dostęp dla API ---------------------------------------------------
    def migawka(self):
        """Kopia danych: (tabela obserwacji, stan pojazdów)."""
        with self._blokada:
            wiersze = list(self.obserwacje.values())
            stan = dict(self.stan)
        kolumny = ["service_date", "trip_id", "stop_sequence", "stop_id", "vehicle_type",
                   "vehicle_id", "method", "est_ts", "znane_od", "window_s", "delay_min"]
        obs = pd.DataFrame(wiersze, columns=kolumny)
        for k in ["est_ts", "znane_od"]:
            obs[k] = pd.to_datetime(obs[k], utc=True).astype("datetime64[us, UTC]")
        obs = obs.astype({"stop_sequence": "int64", "window_s": "float64", "delay_min": "float64"})
        return obs, stan

    def _petla(self):
        while not self._stop.is_set():
            self.odswiez()
            self._stop.wait(CO_ILE_S)

    def start(self):
        threading.Thread(target=self._petla, daemon=True).start()

    def stop(self):
        self._stop.set()