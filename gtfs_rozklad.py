"""Rozkład jazdy (GTFS static) z ZTP Kraków: pobieranie i wyszukiwanie."""
import io
import os
import time
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

URL = os.environ.get("GTFS_URL", "https://gtfs.ztp.krakow.pl")
KATALOG = Path(os.environ.get("GTFS_DIR", "data_gtfs"))
PACZKI = {"A": "bus", "T": "tram"}
STREFA = ZoneInfo("Europe/Warsaw")


def _pobierz(litera):
    KATALOG.mkdir(exist_ok=True)
    plik = KATALOG / f"GTFS_KRK_{litera}.zip"
    if not plik.exists() or time.time() - plik.stat().st_mtime > 12 * 3600:
        try:
            r = requests.get(f"{URL}/{plik.name}", timeout=60)
            r.raise_for_status()
            plik.write_bytes(r.content)
        except requests.RequestException:
            if not plik.exists():
                raise
    return zipfile.ZipFile(io.BytesIO(plik.read_bytes()))


def _czytaj(z, nazwa, kolumny=None):
    if nazwa not in z.namelist():
        return pd.DataFrame(columns=kolumny)
    with z.open(nazwa) as f:
        return pd.read_csv(f, dtype=str, encoding="utf-8-sig",
                           usecols=(lambda k: k in kolumny) if kolumny else None)


def _sekundy(t):
    # GTFS dopuszcza godziny typu 25:10:00 (po północy, ta sama doba rozkładowa)
    g = t.str.split(":", expand=True).astype(int)
    return g[0] * 3600 + g[1] * 60 + g[2]


class Rozklad:
    def __init__(self):
        kursy, postoje, przystanki, kalendarz, wyjatki = [], [], [], [], []
        for litera, typ in PACZKI.items():
            z = _pobierz(litera)
            routes = _czytaj(z, "routes.txt", ["route_id", "route_short_name"])
            trips = _czytaj(z, "trips.txt", ["route_id", "service_id", "trip_id", "trip_headsign"])
            t = trips.merge(routes, on="route_id")
            t["vehicle_type"] = typ
            t["service_id"] = litera + ":" + t["service_id"]
            kursy.append(t)
            st = _czytaj(z, "stop_times.txt",
                         ["trip_id", "arrival_time", "stop_id", "stop_sequence"])
            postoje.append(st.dropna(subset=["arrival_time"]))
            przystanki.append(_czytaj(z, "stops.txt", ["stop_id", "stop_name"]))
            for lista, nazwa in [(kalendarz, "calendar.txt"), (wyjatki, "calendar_dates.txt")]:
                k = _czytaj(z, nazwa)
                if len(k):
                    k["service_id"] = litera + ":" + k["service_id"]
                    lista.append(k)

        self.kursy = (pd.concat(kursy)
                      .rename(columns={"route_short_name": "linia", "trip_headsign": "kierunek"})
                      .set_index("trip_id"))
        st = pd.concat(postoje, ignore_index=True)
        st["stop_sequence"] = st["stop_sequence"].astype(int)
        st["sek"] = _sekundy(st.pop("arrival_time"))
        self.postoje = st.set_index("trip_id").sort_index()
        self.nazwy = pd.concat(przystanki).drop_duplicates("stop_id").set_index("stop_id")["stop_name"]
        self.kalendarz = pd.concat(kalendarz) if kalendarz else None
        self.wyjatki = pd.concat(wyjatki) if wyjatki else None
        self._aktywne = {}

    def aktywne_uslugi(self, dzien: date):
        if dzien not in self._aktywne:
            d = dzien.strftime("%Y%m%d")
            uslugi = set()
            if self.kalendarz is not None:
                k = self.kalendarz
                kol = ["monday", "tuesday", "wednesday", "thursday", "friday",
                       "saturday", "sunday"][dzien.weekday()]
                uslugi = set(k[(k["start_date"] <= d) & (k["end_date"] >= d) & (k[kol] == "1")]["service_id"])
            if self.wyjatki is not None:
                w = self.wyjatki[self.wyjatki["date"] == d]
                uslugi |= set(w[w["exception_type"] == "1"]["service_id"])
                uslugi -= set(w[w["exception_type"] == "2"]["service_id"])
            self._aktywne[dzien] = uslugi
        return self._aktywne[dzien]

    @staticmethod
    def planowany(service_date: str, sekundy):
        """Godzina GTFS liczona jest od 'południe minus 12 h' danej doby (ważne przy zmianie czasu)."""
        d = datetime.strptime(service_date, "%Y%m%d")
        poludnie = pd.Timestamp(d.replace(hour=12), tz=STREFA)
        return (poludnie - timedelta(hours=12) + timedelta(seconds=int(sekundy))).tz_convert("UTC")

    def linie(self):
        return sorted(self.kursy["linia"].unique(), key=lambda s: (len(s), s))

    def przystanki_linii(self, linia):
        """{kierunek: [(stop_id, nazwa), ...]} w kolejności trasy."""
        k = self.kursy[self.kursy["linia"] == linia]
        wynik = {}
        for kierunek, grupa in k.groupby("kierunek"):
            st = self.postoje.loc[self.postoje.index.isin(grupa.index)]
            kolejnosc = st.groupby("stop_id")["stop_sequence"].median().sort_values()
            wynik[kierunek] = [(s, self.nazwy.get(s, s)) for s in kolejnosc.index]
        return wynik

    def odjazdy(self, linia, kierunek, stop_id, teraz, wstecz_min=40, naprzod_min=60):
        """Kursy, które wg rozkładu są na przystanku w okolicy chwili 'teraz' (UTC)."""
        k = self.kursy[(self.kursy["linia"] == linia) & (self.kursy["kierunek"] == kierunek)]
        st = self.postoje[(self.postoje["stop_id"] == stop_id) & self.postoje.index.isin(k.index)]
        st = st.join(k[["service_id", "vehicle_type", "linia", "kierunek"]])
        dzis = teraz.tz_convert(STREFA).date()
        czesci = []
        for dzien in (dzis - timedelta(days=1), dzis, dzis + timedelta(days=1)):
            s = st[st["service_id"].isin(self.aktywne_uslugi(dzien))].copy()
            if s.empty:
                continue
            sd = dzien.strftime("%Y%m%d")
            s["service_date"] = sd
            s["planned_ts"] = self.planowany(sd, 0) + pd.to_timedelta(s["sek"], unit="s")
            czesci.append(s)
        if not czesci:
            return pd.DataFrame()
        s = pd.concat(czesci).reset_index()
        minuty = (s["planned_ts"] - teraz).dt.total_seconds() / 60
        return s[minuty.between(-wstecz_min, naprzod_min)].sort_values("planned_ts").reset_index(drop=True)