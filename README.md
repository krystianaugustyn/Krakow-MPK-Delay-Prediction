# Predicting bus and tram delays in Kraków

I built a model that predicts **how many minutes late a bus or tram of a given line will be at a given stop at a given time**. There is no public dataset with the real arrival times of Kraków buses and trams, so I collected the data myself and then trained the model on it.

**Result on the test set (16–18 December 2026): mean error of 1.77 min, which is 18% better than the best simple baseline (2.17 min).**

## How it works

```
ZTP Kraków GTFS-Realtime -> collector on a VPS -> Postgres -> build_dataset.py -> model.ipynb + model_live.ipynb -> FastAPI + form
(vehicle GPS every 10 s)    (detects arrivals)    (export)    (match to schedule)  (LightGBM)
```

There are two models:

- **Typical delay (model B):** given a line, a stop and the planned time, how late is it usually?
- **Live delay (model A):** given the current vehicle positions, how late will this particular trip be?

## Data

| | |
|---|---|
| Vehicle positions | GTFS-Realtime `VehiclePositions` from ZTP Kraków, polled every 10 s, 24/7 on a VPS |
| Schedule | static GTFS from ZTP Kraków |
| Period | 4–18 December 2026 (15 days, all bus and tram lines) |
| Recorded arrivals | about 3.80 million |
| After matching to the schedule | 3.44 million rows (189 lines: 2.29 M bus, 1.15 M tram) |

**How I detect an arrival.** The collector saves the first moment a vehicle reports that it is stopped at a stop (`stopped`). If it never reports a stop, I estimate the time as the midpoint between the last position before the stop and the first one after it (`interp`). Only these two methods are used for training.

**Delay** = actual arrival time minus planned arrival time from the schedule.

### Problem: the schedule changed during collection

ZTP only publishes the current schedule, and it changed several times while I was collecting (4 versions for buses, 3 for trams). When I matched everything to one schedule, the delays were absurd. To fix it I downloaded the archived schedule versions from the Mobility Database, and `build_dataset.py` now picks, for every row, the newest schedule that was valid on that day. After that, 100% of bus rows and 99.8% of tram rows matched, and the median delay was 1–2 min on every day.

For next time: save the schedule file every day while collecting.

## What I found in the data (EDA)

- The median delay is 1.7 min, the mean is 3.0 min, and 75% of arrivals are less than 3.5 min late.
- Buses have two rush-hour peaks: in the morning (6–8) and in the afternoon (14–16, the biggest around 16:00). My guess is commuting and school runs. Trams react much less to rush hour.
- On weekends the median delay is clearly lower (fewer trips, less traffic).
- The delay grows along the route.
- The biggest delays are on suburban 3xx bus lines, which have many stops and often go through the city centre. This is only my guess.
- I started and stopped collecting on a Friday around 14:00 (rush hour), so 4 and 18 December are partial days and their values can be a bit off.
- Extreme delays (from about −710 to +1092 min) are only 0.19% of rows. They are probably measurement or schedule-matching errors, so I removed them (see below).

## Cleaning

| Step | Rows |
|---|---|
| After matching to the schedule | 3,440,956 |
| Removed delays below −10 min or above +60 min (0.19%) | 3,434,377 |
| Removed the last stop of every trip | **3,266,594** |

I removed the last stop of each trip because the measurement there is distorted. Between normal stops the delay grows by about 0.1–0.2 min, but on the last segment of trams the median jump is +1.9 min. For example, tram line 74 had an artificial jump of about 14 min at its terminal stop.

## Train / validation / test split

I split by **date**, not randomly. With a random split, rows from the same trip would land in both train and test and the score would look better than it really is.

| Set | Days | Share |
|---|---|---|
| Train | 4–13 Dec | 64% |
| Validation | 14–15 Dec | 16% |
| Test | 16–18 Dec | 20% |

I used the test set once, at the very end.

## Features

`vehicle_type`, `linia` (line), `stop_id`, `stop_sequence`, `hour`, `dayofweek`, `is_weekend`.

Hour and day of week are taken from the **planned** time (converted to Europe/Warsaw), so they are known in advance and there is no data leakage. Target: `delay_min`.

## Models

I compared simple baselines with a few models, always on the same validation data:

- baselines: always predict 0, a constant median, and the median delay for each (line, hour) pair
- Ridge regression
- decision tree
- Random Forest
- **LightGBM** (final model)

For LightGBM I used the `l1` loss, which targets the median and matches the MAE metric. I chose the number of trees (638) with early stopping on the validation set, and then trained the final model on train + validation.

## Results

MAE is the mean absolute error in minutes. RMSE punishes big errors more.

### Validation (14–15 Dec)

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

### Test (16–18 Dec)

| Model | MAE [min] | RMSE [min] |
|---|---|---|
| Always 0 | 3.304 | 5.818 |
| Constant median | 2.540 | 5.107 |
| Median by line + hour | 2.169 | 4.068 |
| **LightGBM (`l1`)** | **1.768** | **3.543** |

The test period was harder than validation (every baseline got worse), but the model kept its advantage: **18.5% lower MAE and 13% lower RMSE** than the best baseline.

**How often the prediction is close:** the error is under 2 min in 77% of cases (baseline: 71%) and under 5 min in 93% (baseline: 90%).

Some things I noticed:
- Ridge has a decent RMSE but a weak MAE. It learns the mean, and the delay distribution has a long tail of rare big delays.
- `l1` beat `l2` on both MAE and RMSE. I expected `l2` to win on RMSE, so that was a surprise.
- `stop_id` and `linia` are the most important features, then `hour` and `dayofweek`. `vehicle_type` and `is_weekend` barely matter.

## Live model

The live model predicts how the delay will change compared with the current delay of the trip.
It uses the latest delay of the trip, of the stop and of the vehicle. The same code (`cechy.py`)
builds the features in training and in the API.

Test set (16–18 December), question asked from 30 minutes before to 10 minutes after the planned time:

| Model | MAE [min] | RMSE [min] |
|---|-----------|------------|
| Current delay stays the same | 2.038     | 3.924      |
| Typical delay (model B) | 1.932     | 3.845      |
| **Live model (A)** | **1.420** | **2.966**  |

## Where model B is wrong

- **Rare big delays.** When the real delay is over 10 min (about 6% of arrivals), the model is off by about 10 min on average. These cases make up roughly a third of the total error. The model does not know about current disruptions.
- **Vehicle type.** Trams: MAE 0.98 min, buses: 2.10 min. My guess is that trams have their own tracks, but I did not test that.
- **Time of day.** The error is about 0.8 min at night and grows to 4.2 min at 16:00 (afternoon rush hour).
- **Lines.** The worst ones are buses: 204 (5.1 min), 301 (4.7), 310 (3.7).

## Limitations

- Only 15 days from one period (just before Christmas). No seasons, holidays or real winter.
- The test set is three weekdays. Weekends are only in the training data.
- The schedule changed in the middle of the collection, and the first and last day are partial.
- No weather, accidents, roadworks or events in the data.
- The arrival time comes from GPS, so it has an error of roughly 10–15 seconds.
- Model B predicts the typical delay, not one specific trip. The live model needs fresh vehicle positions.

## Running it

You need Python 3.12+. The collected data and the trained models are not in the repository.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 1. build the dataset (needs exports/*.csv.gz and dated schedules:
#    gtfs_bus_YYYYMMDD.zip, gtfs_tram_YYYYMMDD.zip)
python build_dataset.py exports/*.csv.gz --out dataset.parquet

# 2. run all cells in model.ipynb, then in model_live.ipynb

# 3. start the API and the form
uvicorn main:app --reload
# form: http://127.0.0.1:8000/    API docs: http://127.0.0.1:8000/docs
```

```json
POST /predict
{ "linia": "105", "stop_id": "12575", "planowany_czas": "2026-12-28T05:12:00" }
```

```json
{ "przewidywane_opoznienie_min": 1.4, "typ_pojazdu": "bus", "numer_przystanku_na_trasie": 4 }
```

The API takes only the line, the stop and the planned time. The server finds the vehicle type and the stop number on the route from lookup tables and builds the remaining features itself.

## Data collection

The scripts in `collecting_data/` ran on a VPS from 4 to 18 December 2026. The server is now shut down;
the code stays here to show how the data was collected.

## Project structure

```
.
├── collecting_data/     data collector scripts and export
├── build_dataset.py     matches arrivals to the GTFS schedule (many schedule versions)
├── model.ipynb          cleaning, EDA, models, results, error analysis (model B)
├── model_live.ipynb     live model (model A)
├── cechy.py             features of the live model (shared by training and API)
├── gtfs_rozklad.py      downloads and searches the current schedule
├── tracker.py           follows vehicles live
├── sprawdz_feed.py      checks the live feed
├── main.py              API (FastAPI)
├── static/index.html    the form
└── requirements.txt
```

Data (`exports/`, `*.parquet`, `gtfs_*.zip`), model files (`*.joblib`) and `.env` are not in the repository.

