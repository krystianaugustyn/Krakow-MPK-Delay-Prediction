#!/usr/bin/env python3
"""
Zrzuca starsze przyjazdy z bazy do pliku na twoim komputerze i (opcjonalnie) kasuje je z bazy,
żeby darmowy Neon (1 GB) się nie zapełnił.

  python export_trim.py                  # tylko zrzut do folderu exports/, nic nie kasuje (bezpieczny test)
  python export_trim.py --delete        # zrzut + skasowanie z bazy (tylko jeśli plik się zgadza z bazą)
  python export_trim.py --keep-days 5   # ile ostatnich dni zostawić w bazie (domyślnie 3)

Plik: exports/krakow_actual_<od>_<do>.csv.gz (czasy w UTC, te same kolumny co w tabeli).
Skasowanie dzieje się dopiero po sprawdzeniu, że liczba wierszy w pliku = liczba wierszy do skasowania,
wszystko w jednej transakcji: przy jakimkolwiek błędzie baza zostaje nietknięta.
Uruchamiaj u siebie na laptopie raz na kilka dni. Wszystkie pliki z exports/ później łączysz do modelu.
"""
import argparse
import gzip
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg


def load_dotenv(path=".env"):
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()
TABLE = os.getenv("TABLE_ACTUAL", "krakow_actual_v3")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep-days", type=float, default=3, help="ile ostatnich dni zostawić w bazie")
    ap.add_argument("--delete", action="store_true", help="po udanym zrzucie skasuj te wiersze z bazy")
    ap.add_argument("--out", default="exports", help="folder na pliki")
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise SystemExit("Brak DATABASE_URL w .env w tym folderze.")
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.keep_days)

    with psycopg.connect(url, connect_timeout=30) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ  # jeden spójny obraz bazy
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*), min(est_ts), max(est_ts) FROM {TABLE} WHERE est_ts < %s", (cutoff,))
            n, t0, t1 = cur.fetchone()
            if not n:
                print(f"Nic do zrzucenia: w bazie nie ma wierszy starszych niż {args.keep_days} dni.")
                return
            out = Path(args.out)
            out.mkdir(exist_ok=True)
            path = out / f"krakow_actual_{t0:%Y%m%d_%H%M}_{t1:%Y%m%d_%H%M}.csv.gz"
            lines = 0
            with gzip.open(path, "wb") as f, cur.copy(
                f"COPY (SELECT * FROM {TABLE} WHERE est_ts < %s ORDER BY est_ts) TO STDOUT WITH (FORMAT csv, HEADER true)",
                (cutoff,),
            ) as copy:
                for chunk in copy:
                    f.write(bytes(chunk))
            with gzip.open(path, "rb") as f:
                lines = sum(1 for _ in f) - 1  # bez nagłówka
            # uwaga: pola CSV nie zawierają znaków nowej linii, więc linie = wiersze
            print(f"Zrzucono {lines} wierszy ({t0:%Y-%m-%d %H:%M} .. {t1:%Y-%m-%d %H:%M} UTC) do {path} "
                  f"({path.stat().st_size / 1024 / 1024:.1f} MB)")
            if lines != n:
                conn.rollback()
                raise SystemExit(f"STOP: w bazie {n} wierszy, w pliku {lines}. Niczego nie skasowałem.")
            if not args.delete:
                print("Bez --delete nic nie kasuję. Gdy plik wygląda dobrze, uruchom z --delete.")
                return
            cur.execute(f"DELETE FROM {TABLE} WHERE est_ts < %s", (cutoff,))
            if cur.rowcount != n:
                conn.rollback()
                raise SystemExit(f"STOP: do skasowania {cur.rowcount} wierszy zamiast {n}. Baza bez zmian.")
        conn.commit()
        print(f"Skasowano z bazy {n} wierszy. Miejsce zostanie ponownie użyte przez nowe dane.")


if __name__ == "__main__":
    main()
