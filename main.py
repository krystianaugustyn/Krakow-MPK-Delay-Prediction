import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import joblib
import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from cechy import dodaj_cechy_live, przewiduj, przygotuj_obserwacje
from gtfs_rozklad import STREFA, Rozklad
from tracker import Tracker

log = logging.getLogger("uvicorn.error")

# ---------- opcja B ----------
model = joblib.load("model.joblib")
lookup = joblib.load("lookup.joblib")
linia_typ = lookup["linia_typ"]
stop_seq = lookup["stop_seq"]
kategorie = lookup["kategorie"]
cechy = lookup["cechy"]

# ---------- opcja A ----------
live = {"model": None, "rozklad": None, "tracker": None}

@asynccontextmanager
async def lifespan(app):

    if Path("model_live.joblib").exists():
        try:
            live["model"] = joblib.load("model_live.joblib")
            live["rozklad"] = Rozklad()
            live["tracker"] = Tracker(live["rozklad"])
            live["tracker"].start()
        except Exception:
            log.exception("Nie udało się uruchomić trybu na żywo")
    else:
        log.warning("Brak model_live.joblib - działa tylko opcja B")
    yield
    if live["tracker"]:
        live["tracker"].stop()
app = FastAPI(title="Opóźnienia MPK Kraków", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")

class PredictInput(BaseModel):
    linia: str = "105"
    stop_id: str = "12575"
    planowany_czas: datetime = datetime(2026, 12, 28, 5, 12)

class LiveInput(BaseModel):
    linia: str
    kierunek: str
    stop_id: str
@app.get("/")
def home():
    return FileResponse("static/index.html")

@app.post("/predict")
def predict(dane: PredictInput):
    if dane.linia not in linia_typ:
        raise HTTPException(status_code=422, detail=f"Nieznana linia: {dane.linia}")

    klucz = (dane.linia, dane.stop_id)
    if klucz not in stop_seq:
        raise HTTPException(
            status_code=422,
            detail="Brak takiego przystanku na tej linii w danych treningowych",
        )

    t = pd.Timestamp(dane.planowany_czas)
    if t.tzinfo is not None:
        t = t.tz_convert("Europe/Warsaw")

    wiersz = {
        "vehicle_type": linia_typ[dane.linia],
        "linia": dane.linia,
        "stop_id": dane.stop_id,
        "stop_sequence": int(stop_seq[klucz]),
        "hour": t.hour,
        "dayofweek": t.dayofweek,
        "is_weekend": t.dayofweek >= 5,
    }

    X = pd.DataFrame([wiersz])
    for kolumna, lista in kategorie.items():
        X[kolumna] = pd.Categorical(X[kolumna], categories=lista)
    X = X[cechy]

    pred = float(model.predict(X)[0])

    return {
        "przewidywane_opoznienie_min": round(pred, 2),
        "typ_pojazdu": wiersz["vehicle_type"],
        "numer_przystanku_na_trasie": wiersz["stop_sequence"],
    }

def _wymagaj_live():
    if live["tracker"] is None:
        raise HTTPException(503, "Tryb na żywo jest niedostępny (sprawdź model_live.joblib i log serwera).")

@app.get("/live/linie")
def live_linie():
    _wymagaj_live()
    return live["rozklad"].linie()

@app.get("/live/przystanki")
def live_przystanki(linia: str):
    _wymagaj_live()
    wynik = live["rozklad"].przystanki_linii(linia)
    if not wynik:
        raise HTTPException(422, f"Nieznana linia: {linia}")
    return {k: [{"stop_id": s, "nazwa": n} for s, n in lista] for k, lista in wynik.items()}

@app.post("/live/predict")
def live_predict(dane: LiveInput):
    _wymagaj_live()
    tracker = live["tracker"]
    teraz = pd.Timestamp.now(tz="UTC")
    if tracker.ostatni_odczyt is None or (teraz - tracker.ostatni_odczyt).total_seconds() > 120:
        raise HTTPException(503, "Brak świeżych danych o pojazdach. Spróbuj za chwilę.")

    cele = live["rozklad"].odjazdy(dane.linia, dane.kierunek, dane.stop_id, teraz)
    if cele.empty:
        return {"kursy": []}

    obs, stan = tracker.migawka()
    pozycje = [stan.get((d, t)) for d, t in zip(cele["service_date"], cele["trip_id"])]
    cele["vehicle_id"] = [p["vehicle_id"] if p else "?" for p in pozycje]
    cele["teraz"] = teraz

    pozycje = [p if p and (teraz - p["ts"]).total_seconds() < 300 else None for p in pozycje]
    cele["widziany"] = [p is not None for p in pozycje]

    zostaje = []
    for p, seq, plan in zip(pozycje, cele["stop_sequence"], cele["planned_ts"]):
        if p is None:
            zostaje.append(plan >= teraz)
        else:
            zostaje.append(p["seq"] < seq or (p["seq"] == seq and not p["stoi"]))
    cele = cele[zostaje]
    if cele.empty:
        return {"kursy": []}

    x = dodaj_cechy_live(cele, przygotuj_obserwacje(obs))
    if x.empty:
        return {"kursy": []}
    x["pred"] = przewiduj(live["model"]["model"], x, live["model"]["kategorie"])
    x["przyjazd"] = x["planned_ts"] + pd.to_timedelta(x["pred"], unit="min")
    x = x[x["widziany"] | (x["przyjazd"] > teraz - pd.Timedelta(minutes=1))].copy()
    x["przyjazd"] = x["przyjazd"].clip(lower=teraz)
    x["pred"] = (x["przyjazd"] - x["planned_ts"]).dt.total_seconds() / 60
    x = x.sort_values("przyjazd").head(4)

    def godzina(t):
        return t.tz_convert(STREFA).strftime("%H:%M")

    return {"kursy": [{
        "plan": godzina(w.planned_ts),
        "przyjazd": godzina(w.przyjazd),
        "opoznienie_min": round(float(w.pred), 1),
        "obecne_opoznienie_min": None if pd.isna(w.opozn_kursu) else round(float(w.opozn_kursu), 1),
        "ile_przystankow": None if pd.isna(w.ile_przystankow) else int(w.ile_przystankow),
        "za_min": max(0, round((w.przyjazd - teraz).total_seconds() / 60)),
    } for w in x.itertuples()]}