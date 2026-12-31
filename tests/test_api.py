import importlib
import sys
from pathlib import Path

import joblib
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent


class FakeModel:
    def predict(self, X):
        return [1.234] * len(X)


@pytest.fixture
def client(tmp_path, monkeypatch):
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "index.html").write_text("<html></html>")
    joblib.dump(FakeModel(), tmp_path / "model.joblib")
    joblib.dump({
        "linia_typ": {"105": "bus"},
        "stop_seq": {("105", "12575"): 4},
        "kategorie": {"vehicle_type": ["bus"], "linia": ["105"], "stop_id": ["12575"]},
        "cechy": ["vehicle_type", "linia", "stop_id", "stop_sequence",
                  "hour", "dayofweek", "is_weekend"],
    }, tmp_path / "lookup.joblib")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(ROOT))
    sys.modules.pop("main", None)
    main = importlib.import_module("main")
    return TestClient(main.app)


def test_predict_returns_prediction(client):
    r = client.post("/predict", json={
        "linia": "105", "stop_id": "12575", "planowany_czas": "2026-12-28T05:12:00"})
    assert r.status_code == 200
    body = r.json()
    assert body["przewidywane_opoznienie_min"] == 1.23
    assert body["typ_pojazdu"] == "bus"
    assert body["numer_przystanku_na_trasie"] == 4


def test_predict_unknown_line_or_stop_is_422(client):
    r = client.post("/predict", json={
        "linia": "999", "stop_id": "12575", "planowany_czas": "2026-12-28T05:12:00"})
    assert r.status_code == 422
    r = client.post("/predict", json={
        "linia": "105", "stop_id": "nope", "planowany_czas": "2026-12-28T05:12:00"})
    assert r.status_code == 422


def test_live_endpoints_return_503_without_live_model(client):
    assert client.get("/live/linie").status_code == 503