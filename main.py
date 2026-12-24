import joblib
import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from datetime import datetime
from pydantic import BaseModel

app = FastAPI(title="Opóźnienia MPK Kraków")
app.mount("/static", StaticFiles(directory="static"), name="static")

model = joblib.load("model.joblib")
lookup = joblib.load("lookup.joblib")
linia_typ = lookup["linia_typ"]
stop_seq = lookup["stop_seq"]
kategorie = lookup["kategorie"]
cechy = lookup["cechy"]


class PredictInput(BaseModel):
    linia: str = "105"
    stop_id: str = "12575"
    planowany_czas: datetime = datetime(2026, 12, 28, 5, 12)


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