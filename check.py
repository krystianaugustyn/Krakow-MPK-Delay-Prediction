#!/usr/bin/env python3
"""
Szybka kontrola przed startem kolektora (na serwerze albo u siebie):

  python check.py

Sprawdza po kolei:
  1. czy da się zapisać plik spool.jsonl w tym folderze,
  2. czy działa połączenie z bazą (DATABASE_URL z pliku .env) i ile baza już waży,
  3. czy serwer ZTP odpowiada z tego komputera (feedy pozycji pojazdów, czyli to, z czego liczymy przyjazdy).
Kończy się komunikatem OK albo opisem, co jest nie tak. Nic nie zapisuje do bazy.
"""
import os
import sys
import time
from pathlib import Path

import requests


def load_dotenv(path=".env"):
    p = Path(path)
    if not p.exists():
        return False
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return True


has_env = load_dotenv()

BASE = os.getenv("FEED_BASE", "https://gtfs.ztp.krakow.pl/")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
USE_PRED = os.getenv("COLLECT_PREDICTIONS", "1") == "1"

problems = []


def ok(msg):
    print(f"  OK     {msg}")


def bad(msg, fatal=True):
    print(f"  BŁĄD   {msg}" if fatal else f"  uwaga  {msg}")
    if fatal:
        problems.append(msg)


# 1. dysk
print("1. Zapis plików w folderze")
try:
    t = Path(".check_write_test")
    t.write_text("x")
    t.unlink()
    ok(f"folder {Path.cwd()} jest zapisywalny")
except OSError as e:
    bad(f"nie mogę zapisać pliku w {Path.cwd()}: {e}")

# 2. baza
print("2. Baza danych")
if not has_env:
    bad("brak pliku .env w tym folderze")
if not DATABASE_URL:
    bad("brak DATABASE_URL (w .env musi być linia DATABASE_URL=\"postgresql://...\")")
else:
    try:
        import psycopg

        with psycopg.connect(DATABASE_URL, connect_timeout=30) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database(), pg_database_size(current_database())")
                name, size = cur.fetchone()
        ok(f"połączono z bazą '{name}', rozmiar teraz: {size / 1024 / 1024:.1f} MB")
    except Exception as e:
        msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        bad(f"nie mogę połączyć się z bazą: {msg}")
        if "password" in msg.lower() or "authentication" in msg.lower():
            print("         (wygląda na złe hasło: wklej świeży connection string z Neona)")

# 3. feedy
print("3. Feedy ZTP z tego komputera")
try:
    from google.transit import gtfs_realtime_pb2
except Exception as e:  # pragma: no cover
    gtfs_realtime_pb2 = None
    bad(f"brak biblioteki gtfs-realtime-bindings: {e}")

feeds = [("VehiclePositions_A.pb", True), ("VehiclePositions_T.pb", True)]
feeds += [("TripUpdates_A.pb", False), ("TripUpdates_T.pb", False)] if USE_PRED else []
if gtfs_realtime_pb2 is not None:
    for name, must in feeds:
        try:
            r = requests.get(BASE + name, timeout=20, headers={"User-Agent": "krakow-delay-collector/check"})
        except Exception as e:
            bad(f"{name}: brak połączenia ({type(e).__name__})", fatal=must)
            continue
        if r.status_code != 200:
            bad(f"{name}: serwer odpowiedział kodem {r.status_code}"
                + (" (ZTP może blokować ten adres IP)" if r.status_code in (403, 429) else ""), fatal=must)
            continue
        try:
            f = gtfs_realtime_pb2.FeedMessage()
            f.ParseFromString(r.content)
        except Exception as e:
            bad(f"{name}: nie da się odczytać pliku ({type(e).__name__})", fatal=must)
            continue
        age = int(time.time()) - f.header.timestamp if f.header.timestamp else None
        n = len(f.entity)
        if n == 0:
            bad(f"{name}: plik jest pusty (może być noc, spróbuj za chwilę)", fatal=False)
        else:
            ok(f"{name}: {n} pojazdów/kursów, {len(r.content) // 1024} kB"
               + (f", dane sprzed {age} s" if age is not None else ""))

print()
if problems:
    print(f"WYNIK: {len(problems)} problem(ów), kolektor lepiej jeszcze nie uruchamiać.")
    sys.exit(1)
print("WYNIK: wszystko OK.")
