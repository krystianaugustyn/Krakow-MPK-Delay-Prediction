import pandas as pd

from cechy import dodaj_cechy_live, przewiduj, przygotuj_obserwacje


def t(s):
    return pd.Timestamp(s, tz="UTC")


def obs_df(rows):
    return pd.DataFrame(rows, columns=[
        "service_date", "trip_id", "stop_sequence", "stop_id",
        "vehicle_type", "vehicle_id", "delay_min", "window_s", "est_ts",
    ])


def cele_df(rows):
    return pd.DataFrame(rows, columns=[
        "service_date", "trip_id", "stop_sequence", "stop_id",
        "vehicle_type", "vehicle_id", "planned_ts", "teraz",
    ])


def test_przygotuj_obserwacje_filters_bad_rows():
    d = t("2026-12-16 10:00")
    obs = obs_df([
        ["2026-12-16", "a", 5, "s1", "bus", "v1", 2.0, 10, d],     # ok
        ["2026-12-16", "a", 6, "s2", "bus", "v1", 99.0, 10, d],    # delay too big
        ["2026-12-16", "a", 7, "s3", "bus", "v1", 1.0, 500, d],    # window too long
        ["2026-12-16", "a", 1, "s4", "bus", "v1", 1.0, 10, d],     # first stop
    ])
    out = przygotuj_obserwacje(obs)
    assert list(out["stop_id"]) == ["s1"]


def test_przygotuj_obserwacje_known_from_is_after_arrival():
    d = t("2026-12-16 10:00")
    obs = obs_df([["2026-12-16", "a", 5, "s1", "bus", "v1", 2.0, 30, d]])
    out = przygotuj_obserwacje(obs)
    assert out["znane_od"].iloc[0] == d + pd.Timedelta(seconds=30)


def test_live_features_do_not_use_the_future():
    obs = przygotuj_obserwacje(obs_df([
        ["2026-12-16", "a", 3, "s3", "bus", "v1", 4.0, 10, t("2026-12-16 10:00")],
    ]))
    cele = cele_df([
        ["2026-12-16", "a", 6, "s6", "bus", "v1", t("2026-12-16 10:20"), t("2026-12-16 09:55")],
        ["2026-12-16", "a", 6, "s6", "bus", "v1", t("2026-12-16 10:20"), t("2026-12-16 10:05")],
    ])
    x = dodaj_cechy_live(cele, obs)
    assert pd.isna(x["opozn_kursu"].iloc[0])
    assert x["opozn_kursu"].iloc[1] == 4.0


def test_live_features_drop_stops_already_passed():
    obs = przygotuj_obserwacje(obs_df([
        ["2026-12-16", "a", 5, "s5", "bus", "v1", 1.0, 10, t("2026-12-16 10:00")],
    ]))
    cele = cele_df([
        ["2026-12-16", "a", 4, "s4", "bus", "v1", t("2026-12-16 09:58"), t("2026-12-16 10:05")],
        ["2026-12-16", "a", 8, "s8", "bus", "v1", t("2026-12-16 10:15"), t("2026-12-16 10:05")],
    ])
    x = dodaj_cechy_live(cele, obs)
    assert list(x["stop_id"]) == ["s8"]
    assert x["ile_przystankow"].iloc[0] == 3


def test_live_time_features_use_warsaw_time():
    obs = przygotuj_obserwacje(obs_df([
        ["2026-12-19", "a", 2, "s2", "bus", "v1", 1.0, 10, t("2026-12-19 08:00")],
    ]))
    cele = cele_df([
        ["2026-12-19", "a", 5, "s5", "bus", "v1", t("2026-12-19 09:30"), t("2026-12-19 09:00")],
    ])
    x = dodaj_cechy_live(cele, obs)
    assert x["hour"].iloc[0] == 10
    assert bool(x["is_weekend"].iloc[0])
    assert x["minut_do_planu"].iloc[0] == 30


def test_przewiduj_adds_model_change_to_current_delay():
    class FakeModel:
        def predict(self, X):
            return [0.5] * len(X)

    x = pd.DataFrame({
        "vehicle_type": ["bus"], "linia": ["105"], "kierunek": ["0"], "stop_id": ["s1"],
        "stop_sequence": [5], "hour": [10], "minuta_doby": [600], "dayofweek": [2],
        "is_weekend": [False], "minut_do_planu": [10.0], "opozn_kursu": [3.0],
        "wiek_kursu": [1.0], "ile_przystankow": [2], "opozn_na_przystanku": [None],
        "wiek_przystanku": [None], "opozn_pojazdu": [3.0], "wiek_pojazdu": [1.0],
    })
    kategorie = {"vehicle_type": ["bus"], "linia": ["105"], "kierunek": ["0"], "stop_id": ["s1"]}
    assert przewiduj(FakeModel(), x, kategorie)[0] == 3.5
