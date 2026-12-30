"""Cechy modelu "na żywo" (opcja A).

Ten sam kod liczy cechy w notebooku (trening) i w serwerze (predykcja),
więc model dostaje w obu miejscach dane policzone identycznie.
"""
import pandas as pd

OPOZNIENIE_MIN, OPOZNIENIE_MAX = -10, 60
MAX_OKNO_S = 120

KATEGORIE = ["vehicle_type", "linia", "kierunek", "stop_id"]

CECHY_A = [
    "vehicle_type", "linia", "kierunek", "stop_id", "stop_sequence",
    "hour", "minuta_doby", "dayofweek", "is_weekend",
    "minut_do_planu",
    "opozn_kursu", "wiek_kursu", "ile_przystankow",
    "opozn_na_przystanku", "wiek_przystanku",
    "opozn_pojazdu", "wiek_pojazdu",
]


def przygotuj_obserwacje(obs):
    """Obserwacja = pojazd był na przystanku i wiemy, z jakim opóźnieniem."""

    obs = obs[
        obs["delay_min"].between(OPOZNIENIE_MIN, OPOZNIENIE_MAX)
        & (obs["window_s"] <= MAX_OKNO_S)
        & (obs["stop_sequence"] > 1)  # pierwszy przystanek to postój przed startem
    ]

    o = obs[["service_date", "trip_id", "stop_sequence", "stop_id",
             "vehicle_type", "vehicle_id", "delay_min"]].copy()
    for k in ["service_date", "trip_id", "stop_id", "vehicle_type", "vehicle_id"]:
        o[k] = o[k].astype(str).fillna("?")
    # Pomiar znamy dopiero po zamknięciu okna GPS, nie w chwili przyjazdu.
    # Tracker na żywo zapisuje ten moment sam; dla datasetu go odtwarzamy.
    znane_od = (obs["znane_od"] if "znane_od" in obs else
                obs["est_ts"] + pd.to_timedelta(obs["window_s"].astype("float64"), unit="s"))
    o["znane_od"] = znane_od.astype("datetime64[us, UTC]")
    return o.sort_values(["znane_od", "stop_sequence"], kind="stable")


def _ostatni(x, obs, klucze, nazwy, wiek):
    """Dla każdego wiersza x: ostatnia obserwacja znana w chwili x['teraz']."""
    prawa = obs[klucze + ["znane_od"] + list(nazwy)].rename(columns=nazwy)
    wynik = pd.merge_asof(x, prawa, left_on="teraz", right_on="znane_od", by=klucze)
    wynik[wiek] = (wynik["teraz"] - wynik["znane_od"]).dt.total_seconds() / 60
    return wynik.drop(columns="znane_od")


def dodaj_cechy_live(cele, obs):
    """cele: przystanki, o które pytamy (z kolumną 'teraz' = moment pytania).
    obs: wynik przygotuj_obserwacje().
    Zwraca tylko te wiersze, na które pojazd jeszcze nie dojechał."""
    x = cele.copy()
    for k in ["service_date", "trip_id", "stop_id", "vehicle_type", "vehicle_id"]:
        x[k] = x[k].astype(str).fillna("?")
    x["teraz"] = x["teraz"].astype("datetime64[us, UTC]")
    x["_idx"] = x.index
    x = x.sort_values("teraz", kind="stable")

    x = _ostatni(x, obs, ["service_date", "trip_id"],
                 {"delay_min": "opozn_kursu", "stop_sequence": "seq_kursu"}, "wiek_kursu")
    x = _ostatni(x, obs, ["service_date", "stop_id"],
                 {"delay_min": "opozn_na_przystanku"}, "wiek_przystanku")
    x = _ostatni(x, obs, ["service_date", "vehicle_type", "vehicle_id"],
                 {"delay_min": "opozn_pojazdu"}, "wiek_pojazdu")

    # Przed startem kursu serwer zwykle nie wie, który pojazd go obsłuży
    x.loc[x["seq_kursu"].isna(), ["opozn_pojazdu", "wiek_pojazdu"]] = float("nan")

    x = x.set_index("_idx")
    x.index.name = None
    # Pojazd już minął ten przystanek -> nie ma czego przewidywać
    x = x[~(x["seq_kursu"] >= x["stop_sequence"])].copy()
    x["ile_przystankow"] = x["stop_sequence"] - x["seq_kursu"]

    czas = x["planned_ts"].dt.tz_convert("Europe/Warsaw")
    x["hour"] = czas.dt.hour
    x["minuta_doby"] = czas.dt.hour * 60 + czas.dt.minute
    x["dayofweek"] = czas.dt.dayofweek
    x["is_weekend"] = x["dayofweek"] >= 5
    x["minut_do_planu"] = (x["planned_ts"] - x["teraz"]).dt.total_seconds() / 60
    return x


def przygotuj_X(x, kategorie):
    X = x[CECHY_A].copy()
    for k in KATEGORIE:
        X[k] = pd.Categorical(X[k].astype(str), categories=kategorie[k])
    return X


def przewiduj(model, x, kategorie):
    """Model przewiduje ZMIANĘ względem obecnego opóźnienia kursu."""
    return x["opozn_kursu"].fillna(0).to_numpy() + model.predict(przygotuj_X(x, kategorie))