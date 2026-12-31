<div align="center">

# 🚌 Kraków Delay Prediction

**How late will your bus or tram be? From self-collected GPS data to a live forecast in the browser.**

![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![pandas](https://img.shields.io/badge/pandas-150458?logo=pandas&logoColor=white)
![NumPy](https://img.shields.io/badge/NumPy-013243?logo=numpy&logoColor=white)
![scikit-learn](https://img.shields.io/badge/scikit--learn-F7931E?logo=scikitlearn&logoColor=white)
![LightGBM](https://img.shields.io/badge/LightGBM-02A678)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Jupyter](https://img.shields.io/badge/Jupyter-F37626?logo=jupyter&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![JavaScript](https://img.shields.io/badge/JavaScript-F7DF1E?logo=javascript&logoColor=black)

</div>

---

There is no public dataset with the real arrival times of Kraków buses and trams, so I **collected the data myself**, matched it with the timetables and trained **LightGBM** models that predict the delay of a given line at a given stop. A **FastAPI** backend serves them to a small web form.

## 📸 Screenshots

<table>
  <tr>
    <td align="center" valign="top" width="50%">
      <img src="docs/A_live.png" alt="Live forecast with the next departures from a stop" />
      <br /><sub><b>Live</b>: next departures with the predicted arrival time</sub>
    </td>
    <td align="center" valign="top" width="50%">
      <img src="docs/B_typical.png" alt="Typical delay for a line, stop and scheduled time" />
      <br /><sub><b>Typical delay</b>: how late this line usually is at a given time</sub>
    </td>
  </tr>
</table>

## ✨ Highlights

| | |
|---|---|
| 📡 **Own data** | A collector on a VPS polled vehicle positions every 10 s for 15 days: about 3.8 million recorded arrivals. |
| 🧩 **Changing timetables** | The schedule changed several times during collection, so every row is matched with the version valid on that day. |
| ⚡ **Live forecast** | Uses what is happening right now: **MAE 1.42 min**, 26% better than the typical-delay model on the same rows. |
| 📊 **Typical delay** | For any planned time: **MAE 1.77 min**, 18% better than the best simple baseline. |
| ⏱️ **Honest evaluation** | Split by date, not randomly, and compared with simple baselines. |
| 🔗 **No train/serve copy-paste** | The notebook and the API build live features with the same code (`cechy.py`). |

## 🧱 Architecture

```mermaid
flowchart LR
    ZTP[ZTP Kraków<br/>GTFS-Realtime] -->|GPS every 10 s| COL[Collector on a VPS]
    COL --> PG[(PostgreSQL)]
    PG -->|export| DS[build_dataset.py]
    SCH[GTFS timetables] --> DS
    DS --> NB[Notebooks<br/>LightGBM]
    NB -->|models| API[FastAPI]
    ZTP -->|live positions| API
    API <--> UI[Web form]
```

### Two models

| Model | Question it answers |
|---|---|
| **A: live** | Given the current vehicle positions, how late will *this* trip be? |
| **B: typical delay** | Given a line, a stop and a planned time, how late is it *usually*? |

### How a live forecast is made

```mermaid
sequenceDiagram
    participant Z as ZTP feed
    participant T as Tracker
    participant A as API
    participant U as Browser

    loop every 10 s
        T->>Z: get vehicle positions
        Z-->>T: positions
    end
    U->>A: POST /live/predict (line, direction, stop)
    A->>T: latest observed delays
    A->>A: build features and run LightGBM
    A-->>U: next departures with predicted arrival
```

## 📈 Results

Test set: **16–18 December 2026**. MAE is the mean absolute error in minutes; RMSE punishes big errors more.

### Live model (A)

The question is asked from 30 minutes before to 10 minutes after the planned time. The model predicts how the current delay of the trip will change.

| Model | MAE [min] | RMSE [min] |
|---|---|---|
| Current delay stays the same | 2.038 | 3.924 |
| Typical delay (model B) | 1.932 | 3.845 |
| **Live model (A)** | **1.420** | **2.966** |

The error is under 2 min in **83%** of cases (model B: 75%). The closer to the arrival, the bigger the advantage:

| Time of the question | A: MAE | B: MAE |
|---|---|---|
| 20–30 min before the planned time | 1.67 | 1.78 |
| 10–20 min before | 1.49 | 1.77 |
| 5–10 min before | 1.29 | 1.78 |
| 0–5 min before | 1.01 | 1.74 |
| Up to 10 min after (vehicle is late) | 1.24 | 3.53 |

### Typical delay model (B)

| Model | MAE [min] | RMSE [min] |
|---|---|---|
| Always 0 | 3.304 | 5.818 |
| Constant median | 2.540 | 5.107 |
| Median by line + hour | 2.169 | 4.068 |
| **LightGBM** | **1.768** | **3.543** |

The error is under 2 min in **77%** of cases (baseline: 71%) and under 5 min in **93%** (baseline: 90%).

<details>
<summary><b>All models compared on the validation set (14–15 December)</b></summary>

| Model | MAE [min] | RMSE [min] |
|---|---|---|
| Always 0 | 2.822 | 4.733 |
| Constant median | 2.129 | 4.027 |
| Median by line + hour | 1.847 | 3.200 |
| Ridge | 1.962 | 3.181 |
| Decision tree (depth 8) | 1.953 | 3.254 |
| Random Forest | 1.723 | 2.974 |
| LightGBM (`l2`) | 1.713 | 2.837 |
| **LightGBM (`l1`)** | **1.530** | **2.729** |

- I chose `l1` loss because it targets the median and matches the MAE metric. It also beat `l2` on RMSE, which surprised me.
- The number of trees (638) comes from early stopping. The final model B was trained on train + validation.
- Ridge has a decent RMSE but a weak MAE: it learns the mean, and the delays have a long tail.

</details>

### Where model B is wrong

- **Rare big delays.** Over 10 min (about 6% of arrivals) the model is off by about 10 min, roughly a third of the total error. It does not know about current disruptions.
- **Buses vs trams.** MAE 2.10 min for buses, 0.98 min for trams. My guess is that separate tracks help, but I did not test it.
- **Rush hour.** The error grows from about 0.8 min at night to 4.2 min at 16:00.
- **Worst lines.** Buses 204 (5.1 min), 301 (4.7) and 310 (3.7).

## 🗂️ Data

| | |
|---|---|
| **Vehicle positions** | GTFS-Realtime `VehiclePositions`, polled every 10 s, 24/7 |
| **Timetables** | Static GTFS, older versions from the Mobility Database |
| **Period** | 4–18 December 2026 (15 days, all bus and tram lines) |
| **After matching** | 3.44 million rows, 189 lines (2.29 M bus, 1.15 M tram) |
| **Source** | ZTP Kraków (CC BY 4.0) |

**Detecting an arrival.** The collector saves the first moment a vehicle reports that it is stopped at a stop. If it never does, the time is the midpoint between the last position before the stop and the first one after it.

**The timetable problem.** ZTP only publishes the current schedule, and it changed several times while I was collecting. Matching everything with one version gave absurd delays. `build_dataset.py` now picks, for every row, the newest version valid on that day: 100% of bus rows and 99.8% of tram rows match.

**What the data shows**

- The median delay is 1.7 min, the mean 3.0 min, and 75% of arrivals are less than 3.5 min late.
- Buses have two rush-hour peaks (6–8 and 14–16). Trams react much less.
- Delays are clearly lower on weekends and grow along the route.
- The biggest delays are on suburban 3xx bus lines.

<details>
<summary><b>Cleaning, split and features</b></summary>

| Step | Rows |
|---|---|
| After matching with the timetable | 3,440,956 |
| Removed delays below −10 min or above +60 min (0.19%) | 3,434,377 |
| Removed the last stop of every trip | **3,266,594** |

The measurement at the last stop is distorted: between normal stops the delay grows by about 0.1–0.2 min, but on the last tram segment the median jump is +1.9 min.

| Set | Days | Share |
|---|---|---|
| Train | 4–13 Dec | 64% |
| Validation | 14–15 Dec | 16% |
| Test | 16–18 Dec | 20% |

The split is **by date**: with a random split, rows from one trip would land in both train and test. For model B, I used the test set once, at the very end.

**Features of model B:** vehicle type, line, stop, stop number on the route, hour, day of week, weekend flag. Time features come from the *planned* time, so nothing leaks from the future.

**Model A adds:** direction, minutes to the planned time, and the latest known delay of the trip, the stop and the vehicle (with the age of each), plus the number of stops left.

</details>

## 🛠️ Tech stack

| Layer | Technologies |
|---|---|
| **Data collection** | Python, GTFS-Realtime (protobuf), PostgreSQL, systemd on a VPS |
| **Analysis & ML** | pandas, NumPy, Matplotlib, scikit-learn, LightGBM, Jupyter |
| **Backend** | FastAPI, Uvicorn, joblib |
| **Frontend** | HTML, CSS and JavaScript, no framework |

## 🚀 Getting started

**Prerequisites:** Python 3.12+

The repository contains the dataset (`dataset.parquet`, 50 MB) and the trained models, so everything runs right after cloning. The raw data from the collector is not included.

**1. Install**

```bash
git clone https://github.com/krystianaugustyn/Krakow-MPK-Delay-Prediction.git
cd Krakow-MPK-Delay-Prediction
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**2. Start the app** and open http://127.0.0.1:8000 (API docs at `/docs`).

```bash
uvicorn main:app --reload
```

The live mode downloads the current timetable and vehicle positions from ZTP, so it needs an internet connection.

**3. Re-run the notebooks.** The results are already saved in them. Running all cells in `model.ipynb` and `model_live.ipynb` retrains the models and overwrites the `.joblib` files.

**4. Tests**

```bash
pip install pytest httpx
pytest
```

**Rebuilding the dataset.** This needs the raw export from the collector (`exports/*.csv.gz`, not included) and dated timetables (`gtfs_bus_YYYYMMDD.zip`, `gtfs_tram_YYYYMMDD.zip`).

```bash
python build_dataset.py exports/*.csv.gz --out dataset.parquet
```

## 📡 API overview

| Method | Path | Description |
|---|---|---|
| `GET` | `/` | Web form |
| `POST` | `/predict` | Typical delay (model B) |
| `GET` | `/live/linie` | List of lines |
| `GET` | `/live/przystanki?linia=` | Directions and stops of a line |
| `POST` | `/live/predict` | Next departures with predicted arrival (model A) |

```json
POST /predict
{ "linia": "105", "stop_id": "12575", "planowany_czas": "2026-12-28T05:12:00" }
```

```json
{ "przewidywane_opoznienie_min": 1.4, "typ_pojazdu": "bus", "numer_przystanku_na_trasie": 4 }
```

## 📁 Project structure

```
.
├── collecting_data/     # collector that ran on the VPS, and data export
├── build_dataset.py     # matches arrivals with the right timetable version
├── model.ipynb          # cleaning, EDA, model B, error analysis
├── model_live.ipynb     # model A (live)
├── cechy.py             # live features, shared by training and API
├── gtfs_rozklad.py      # downloads and searches the current timetable
├── tracker.py           # follows vehicles live
├── sprawdz_feed.py      # checks the live feed
├── main.py              # FastAPI app
└── static/index.html    # web form
├── dataset.parquet      # matched dataset (3.4 M rows)
├── model.joblib, lookup.joblib, model_live.joblib   # trained models
├── tests/               # a few pytest tests
└── LICENSE              # MIT
```

The collector ran from 4 to 18 December 2026. The server is now shut down; the code stays to show how the data was collected.

## 🔭 Known limitations and ideas

- Only 15 days, just before Christmas: no seasons, holidays or real winter.
- The test set is three weekdays; weekends are only in the training data.
- No weather, accidents, roadworks or events in the data.
- Arrival times come from GPS, with an error of roughly 10–15 seconds.
- Next steps: collect for longer, save the timetable every day, add weather and tune hyperparameters with time-based validation.
