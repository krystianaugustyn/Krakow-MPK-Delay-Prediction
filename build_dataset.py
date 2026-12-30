#!/usr/bin/env python3
"""
Buduje zbiór do modelu: faktyczne przyjazdy (exports/*.csv.gz) + czas planowy z rozkładu GTFS => opóźnienie.

  python build_dataset.py exports/*.csv.gz
  python build_dataset.py exports/*.csv.gz --out dataset.parquet
  python build_dataset.py exports/*.csv.gz --nrows 300000     # szybki test na pierwszych 300 tys. wierszy

Rozkłady GTFS: pliki gtfs_bus*.zip i gtfs_tram*.zip w folderze projektu (inne ścieżki: --bus-zip, --tram-zip).
ZTP wydaje nowe wersje rozkładu co kilka dni, więc trzeba mieć kilka zipów i w NAZWIE każdego musi być data
RRRRMMDD, od której obowiązuje, np. gtfs_tram_20261205.zip. Dla każdego wiersza skrypt wybiera rozkład
"jak w danym dniu": najnowszy zip z datą nie późniejszą niż dzień jazdy.
Wynik (domyślnie dataset.parquet, wymaga:  pip install pyarrow ; bez pyarrow zapisze dataset.csv.gz):

  vehicle_type, linia, kierunek, trip_id, service_date, stop_sequence, stop_id, vehicle_id, method,
  est_ts (faktycznie, UTC), planned_ts (planowo, UTC), delay_s (est - planowo, sekundy; ujemne = przed czasem),
  window_s (długość przedziału niepewności hi_ts - lo_ts; puste, gdy brak)

Domyślnie zostają tylko wiersze method 'stopped' i 'interp' oraz stop_sequence > 1 (pierwszy przystanek
kursu to start, nie ma sensu go oceniać). Wiersze bez dopasowania do rozkładu są usuwane, ale policzone w raporcie.
"""
import argparse
import glob
import re
import sys
import zipfile
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

WARSAW = "Europe/Warsaw"
EPOCH = pd.Timestamp("1970-01-01", tz="UTC")
COLS = ["vehicle_type", "trip_id", "service_date", "stop_sequence", "route_id", "vehicle_id",
        "stop_id", "method", "lo_ts", "hi_ts", "est_ts"]
CHUNK = 400_000


# ---------------------------------------------------------------- pomocnicze
def to_epoch(series):
    """Kolumna tekstowa z czasem (z dowolną strefą) -> sekundy od 1970 (float, NaN gdy puste)."""
    t = pd.to_datetime(series, utc=True, format="ISO8601")
    return (t - EPOCH).dt.total_seconds()


def local_midnight_epoch(yyyymmdd, days_back=0):
    d = pd.Timestamp(f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}") - pd.Timedelta(days=days_back)
    return d.tz_localize(WARSAW).timestamp()


def hms_to_sec(s):
    """'06:07:00' / '25:10:00' -> sekundy od północy (godziny mogą przekraczać 24)."""
    p = s.str.strip().str.split(":", expand=True).astype(float)
    return p[0] * 3600 + p[1] * 60 + p[2]


def read_actual_chunks(files, usecols, nrows):
    left = nrows
    for f in files:
        reader = pd.read_csv(f, usecols=usecols, dtype=str, chunksize=CHUNK)
        for ch in reader:
            if left is not None:
                if left <= 0:
                    return
                ch = ch.iloc[:left]
                left -= len(ch)
            yield ch


# ---------------------------------------------------------------- rozkład
def zip_date_from_name(path):
    m = re.search(r"(20\d{6})", Path(path).name)
    if m:
        return int(m.group(1))
    print(f"UWAGA: w nazwie {Path(path).name} nie ma daty RRRRMMDD: traktuję ten rozkład jako najstarszy.")
    return 20000101


def load_one_zip(zip_path, trip_ids):
    """Rozkład z jednego zipa tylko dla kursów, które wystąpiły w danych."""
    z = zipfile.ZipFile(zip_path)
    routes = pd.read_csv(z.open("routes.txt"), dtype=str, encoding="utf-8-sig",
                         usecols=["route_id", "route_short_name"])
    trips = pd.read_csv(z.open("trips.txt"), dtype=str, encoding="utf-8-sig",
                        usecols=["route_id", "trip_id", "trip_headsign"])
    trips = trips[trips["trip_id"].isin(trip_ids)].merge(routes, on="route_id", how="left")
    trips = trips.rename(columns={"route_short_name": "linia", "trip_headsign": "kierunek"})
    trips = trips[["trip_id", "linia", "kierunek"]].drop_duplicates("trip_id")

    parts = []
    with z.open("stop_times.txt") as f:
        for ch in pd.read_csv(f, dtype=str, encoding="utf-8-sig", chunksize=500_000,
                              usecols=["trip_id", "stop_sequence", "arrival_time", "departure_time"]):
            ch = ch[ch["trip_id"].isin(trip_ids)]
            if ch.empty:
                continue
            t = ch["arrival_time"].where(ch["arrival_time"].fillna("").str.strip() != "", ch["departure_time"])
            parts.append(pd.DataFrame({
                "trip_id": ch["trip_id"].values,
                "stop_sequence": ch["stop_sequence"].astype(int).values,
                "plan_sec": hms_to_sec(t).values,
            }))
    if not parts:
        return None
    st = pd.concat(parts, ignore_index=True).drop_duplicates(["trip_id", "stop_sequence"])
    return st.merge(trips, on="trip_id", how="left")


def load_schedule(zip_paths, trip_ids):
    """Wszystkie zipy jednego typu pojazdu: (trip_id, stop_sequence) -> plan_sec + z którego zipa (zip_date)."""
    out = []
    for zp in zip_paths:
        d = zip_date_from_name(zp)
        sc = load_one_zip(zp, trip_ids)
        n = 0 if sc is None else len(sc)
        print(f"   {Path(zp).name}: data {d}, wierszy rozkładu dla kursów z danych: {n:,}")
        if sc is not None:
            sc["zip_date"] = d
            sc["zip_name"] = Path(zp).name
            out.append(sc)
    if not out:
        return pd.DataFrame(columns=["trip_id", "stop_sequence", "plan_sec", "linia", "kierunek",
                                     "zip_date", "zip_name"])
    return pd.concat(out, ignore_index=True)


# ---------------------------------------------------------------- przetwarzanie
def process_chunk(ch, sched, args, stats):
    ch = ch.copy()
    stats["wczytane"] += len(ch)
    ch["stop_sequence"] = ch["stop_sequence"].astype(int)
    ch["_rid"] = np.arange(len(ch))
    if not args.all_methods:
        ch = ch[ch["method"].isin(["stopped", "interp"]) & (ch["stop_sequence"] > 1)]
    stats["po_filtrze_metody"] += len(ch)
    if ch.empty:
        return None

    ch["est_s"] = to_epoch(ch["est_ts"])
    ch["lo_s"] = to_epoch(ch["lo_ts"])
    ch["hi_s"] = to_epoch(ch["hi_ts"])

    # dzień jazdy: gdy pusty (bardzo stare dane), liczymy z czasu faktycznego
    sd = ch["service_date"].fillna("").str.strip()
    blank = sd == ""
    if blank.any():
        sd = sd.where(~blank, pd.to_datetime(ch["est_s"], unit="s", utc=True)
                      .dt.tz_convert(WARSAW).dt.strftime("%Y%m%d"))
    ch["service_date"] = sd

    out = []
    for vt, g in ch.groupby("vehicle_type", sort=False):
        s = sched.get(vt)
        if s is None:
            m = g.assign(plan_sec=np.nan, linia=None, kierunek=None)
        else:
            m = g.merge(s, on=["trip_id", "stop_sequence"], how="left")
        out.append(m)
    m = pd.concat(out, ignore_index=True)

    # ten sam kurs może być w kilku zipach: bierzemy najnowszy z datą <= dzień jazdy
    # (gdy takiego nie ma: najwcześniejszy z datą późniejszą)
    if "zip_date" in m.columns and m["_rid"].duplicated().any():
        zd = m["zip_date"].astype(float)
        sd_int = m["service_date"].astype(int)
        score = np.where(zd.isna(), -np.inf, np.where(zd <= sd_int, zd, -zd - 1e9))
        m = (m.assign(_score=score).sort_values(["_rid", "_score"])
             .drop_duplicates("_rid", keep="last").drop(columns="_score"))

    ok = m["plan_sec"].notna()
    for key, n in m.groupby(["service_date", "vehicle_type"]).size().items():
        stats["dzien_razem"][key] += n
    for key, n in m[ok].groupby(["service_date", "vehicle_type"]).size().items():
        stats["dzien_dopasowane"][key] += n
    for vt, n in m.groupby("vehicle_type").size().items():
        stats["typ_razem"][vt] += n
    for vt, n in m[ok].groupby("vehicle_type").size().items():
        stats["typ_dopasowane"][vt] += n
    if "zip_name" in m.columns:
        for key, n in m[ok].groupby(["vehicle_type", "zip_name"]).size().items():
            stats["zip_uzyty"][key] += n
    bad = m[~ok]
    stats["niedopasowane"] += len(bad)
    stats["prefiksy_niedop"].update(bad["trip_id"].str[:8])
    m = m[ok].copy()
    if m.empty:
        return None

    # czas planowy = północ dnia jazdy + sekundy z rozkładu; dla kursów po północy sprawdzamy też dzień wcześniej
    dates = m["service_date"].unique()
    b0 = {d: local_midnight_epoch(d, 0) for d in dates}
    b1 = {d: local_midnight_epoch(d, 1) for d in dates}
    c0 = m["service_date"].map(b0) + m["plan_sec"]
    c1 = m["service_date"].map(b1) + m["plan_sec"]
    use_prev = (m["est_s"] - c1).abs() < (m["est_s"] - c0).abs()
    plan = c0.where(~use_prev, c1)
    stats["dzien_wczesniej"] += int(use_prev.sum())

    res = pd.DataFrame({
        "vehicle_type": m["vehicle_type"].values,
        "linia": m["linia"].fillna(m["route_id"]).values,
        "kierunek": m["kierunek"].values,
        "trip_id": m["trip_id"].values,
        "service_date": m["service_date"].values,
        "stop_sequence": m["stop_sequence"].values,
        "stop_id": m["stop_id"].values,
        "vehicle_id": m["vehicle_id"].values,
        "method": m["method"].values,
        "est_ts": pd.to_datetime(m["est_s"].values, unit="s", utc=True),
        "planned_ts": pd.to_datetime(plan.values, unit="s", utc=True),
        "delay_s": (m["est_s"] - plan).round().astype("int32").values,
        "window_s": (m["hi_s"] - m["lo_s"]).astype("float32").values,
    })
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", help="pliki exports/*.csv.gz")
    ap.add_argument("--bus-zip", nargs="+", default=["gtfs_bus*.zip"], help="zipy z rozkładem autobusów (z datą w nazwie)")
    ap.add_argument("--tram-zip", nargs="+", default=["gtfs_tram*.zip"], help="zipy z rozkładem tramwajów (z datą w nazwie)")
    ap.add_argument("--out", default="dataset.parquet")
    ap.add_argument("--nrows", type=int, default=None, help="tylko pierwsze N wierszy (szybki test)")
    ap.add_argument("--all-methods", action="store_true", help="nie filtruj method / stop_sequence")
    args = ap.parse_args()

    files = sorted({p for pat in args.files for p in (glob.glob(pat) or [pat])})
    missing = [f for f in files if not Path(f).exists()]
    if missing:
        sys.exit(f"Nie znajduję plików: {missing}")
    zips = {"bus": sorted({p for pat in args.bus_zip for p in glob.glob(pat)}),
            "tram": sorted({p for pat in args.tram_zip for p in glob.glob(pat)})}
    for vt, zl in zips.items():
        if not zl:
            sys.exit(f"Brak plików z rozkładem {vt} (szukałem: {args.bus_zip if vt == 'bus' else args.tram_zip}).")

    print(f"Pliki: {len(files)}")
    # przebieg 1: jakie kursy wystąpiły (żeby z rozkładu wczytać tylko je)
    trips = {"bus": set(), "tram": set()}
    for ch in read_actual_chunks(files, ["vehicle_type", "trip_id"], args.nrows):
        for vt, g in ch.groupby("vehicle_type"):
            trips.setdefault(vt, set()).update(g["trip_id"].unique())
    print("Kursy w danych:", {k: len(v) for k, v in trips.items()})

    sched = {}
    for vt, zl in zips.items():
        print(f"Wczytuję rozkłady {vt} ({len(zl)} plików) ...")
        sched[vt] = load_schedule(zl, trips.get(vt, set()))

    # przebieg 2: liczenie
    stats = {"wczytane": 0, "po_filtrze_metody": 0, "niedopasowane": 0, "dzien_wczesniej": 0,
             "typ_razem": Counter(), "typ_dopasowane": Counter(), "prefiksy_niedop": Counter(),
             "dzien_razem": Counter(), "dzien_dopasowane": Counter(), "zip_uzyty": Counter()}
    parts = []
    for ch in read_actual_chunks(files, COLS, args.nrows):
        r = process_chunk(ch, sched, args, stats)
        if r is not None:
            parts.append(r)
        print(f"\r   przetworzono {stats['wczytane']:,} wierszy", end="", flush=True)
    print()
    if not parts:
        sys.exit("Nic nie zostało po filtrach: sprawdź pliki i rozkład.")
    df = pd.concat(parts, ignore_index=True)
    n0 = len(df)
    df = df.drop_duplicates(["vehicle_type", "trip_id", "service_date", "stop_sequence"])
    dup = n0 - len(df)
    for c in ["vehicle_type", "linia", "kierunek", "stop_id", "vehicle_id", "method", "service_date"]:
        df[c] = df[c].astype("category")
    df = df.sort_values("est_ts").reset_index(drop=True)

    # ---- raport
    print("\n===== RAPORT =====")
    print(f"wczytane wiersze:                {stats['wczytane']:>10,}")
    print(f"po filtrze (stopped/interp, >1): {stats['po_filtrze_metody']:>10,}")
    for vt in sorted(stats["typ_razem"]):
        a, b = stats["typ_dopasowane"][vt], stats["typ_razem"][vt]
        print(f"  dopasowane do rozkładu {vt:5}: {a:>10,} z {b:,} ({100 * a / max(b, 1):.1f}%)")
    for (vt, zn), n in sorted(stats["zip_uzyty"].items()):
        print(f"    użyty rozkład {vt:5} {zn}: {n:,} wierszy")
    if stats["niedopasowane"]:
        top = ", ".join(f"{p} ({n:,})" for p, n in stats["prefiksy_niedop"].most_common(5))
        print(f"  NIEDOPASOWANE: {stats['niedopasowane']:,}. Najczęstsze początki trip_id: {top}")
        print("    (jeśli to duży odsetek, rozkład w zipie jest z innej wersji niż w danych: pobierz nowszy)")
    if dup:
        print(f"usunięte duplikaty (nakładające się eksporty): {dup:,}")
    print(f"wiersze po złączeniu:            {len(df):>10,}")
    print(f"kursy po północy (dzień wcześniej): {stats['dzien_wczesniej']:,}")
    loc = df["est_ts"].dt.tz_convert(WARSAW)
    print(f"zakres czasu: {loc.min():%Y-%m-%d %H:%M} .. {loc.max():%Y-%m-%d %H:%M} (czas polski), "
          f"dni: {loc.dt.date.nunique()}")
    d = df["delay_s"]
    q = d.quantile([0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99])
    print("opóźnienie (s), percentyle 1/5/25/50/75/95/99: " + " / ".join(f"{int(v)}" for v in q))
    print(f"  < -10 min: {(d < -600).sum():,}   > +30 min: {(d > 1800).sum():,}   > +60 min: {(d > 3600).sum():,}")
    print("mediana opóźnienia wg typu:", df.groupby("vehicle_type", observed=True)["delay_s"].median().to_dict())

    print("\n--- dzień po dniu: ile wierszy dopasowano do rozkładu i jaka mediana opóźnienia ---")
    med = df.groupby(["service_date", "vehicle_type"], observed=True)["delay_s"].median()
    iqr = df.groupby(["service_date", "vehicle_type"], observed=True)["delay_s"].agg(lambda x: x.quantile(.75) - x.quantile(.25))
    print(f"{'dzień':10} {'typ':5} {'wierszy':>9} {'dopasow.':>9} {'mediana s':>10} {'rozstęp IQR s':>14}")
    for (d, vt), tot in sorted(stats["dzien_razem"].items()):
        ok_n = stats["dzien_dopasowane"][(d, vt)]
        md = med.get((d, vt), float("nan"))
        iq = iqr.get((d, vt), float("nan"))
        print(f"{d:10} {vt:5} {tot:>9,} {100 * ok_n / max(tot, 1):>8.0f}% {md:>10.0f} {iq:>14.0f}")
    print("(dobre dopasowanie: mediana kilkadziesiąt s, rozstęp IQR poniżej ok. 400 s)")

    print("\n--- przykłady wierszy z |opóźnieniem| > 1 h (czas polski) ---")
    big = df[df["delay_s"].abs() > 3600]
    for vt in ["bus", "tram"]:
        b = big[big["vehicle_type"] == vt]
        if b.empty:
            continue
        for r in b.sample(min(5, len(b)), random_state=1).itertuples():
            e = r.est_ts.tz_convert(WARSAW)
            pl = r.planned_ts.tz_convert(WARSAW)
            print(f"{vt:4} linia {r.linia:>4} {r.trip_id[:28]:28} przyst.{r.stop_sequence:>3} "
                  f"faktycznie {e:%m-%d %H:%M}  planowo {pl:%m-%d %H:%M}  ({r.delay_s / 60:+.0f} min)")

    out = Path(args.out)
    try:
        import pyarrow
        df.to_parquet(out, index=False)
    except ImportError:
        out = out.with_suffix(".csv.gz")
        print("(brak pyarrow: zapisuję CSV. Szybszy parquet: pip install pyarrow)")
        df.to_csv(out, index=False)
    print(f"\nZapisano {len(df):,} wierszy do {out} ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
