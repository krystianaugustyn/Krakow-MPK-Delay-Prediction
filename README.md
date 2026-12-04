# Krakow MPK Delay Prediction

Zbieranie **faktycznych** godzin przyjazdu autobusów i tramwajów w Krakowie (dane ZTP, GTFS-Realtime) do bazy PostgreSQL (Neon). Dane posłużą do modelu przewidującego opóźnienia.

Wszystkie czasy w bazie są w **UTC** (w zapytaniach: `AT TIME ZONE 'Europe/Warsaw'`).

## Tabela `krakow_actual_v3`: faktyczne przyjazdy (z pozycji GPS)

Jeden wiersz = jeden pojazd na jednym przystanku w jednym dniu.

| Kolumna | Opis |
|---|---|
| `vehicle_type` | `bus` albo `tram` |
| `trip_id` | numer kursu (taki sam jak w rozkładzie GTFS) |
| `service_date` | dzień jazdy, `RRRRMMDD` |
| `stop_sequence` | numer kolejny przystanku na trasie kursu |
| `route_id` | numer linii (u tramwajów puste) |
| `vehicle_id` | numer taborowy pojazdu |
| `stop_id` | numer przystanku (osobny dla każdego kierunku) |
| `method` | jak ustalono przyjazd: `stopped`, `interp`, `skipped`, `stopped_first` (niżej) |
| `lo_ts` | ostatni raport „jedzie do przystanku": przyjazd był **po** tym czasie |
| `hi_ts` | pierwszy raport „stoi na przystanku": przyjazd był **do** tego czasu |
| `est_ts` | oszacowanie przyjazdu (`stopped` = `hi_ts`, pozostałe = środek przedziału) |
| `left_ts` | pierwszy raport po odjeździe z przystanku |
| `stopped_lat`, `stopped_lon`, `speed` | pozycja i prędkość w chwili postoju (tylko `stopped`) |

Klucz główny: `vehicle_type` + `trip_id` + `service_date` + `stop_sequence`.

| `method` | Znaczenie | Jakość |
|---|---|---|
| `stopped` | pojazd zgłosił postój na przystanku | najlepsza |
| `interp` | brak raportu postoju, czas to środek między raportami | dobra |
| `skipped` | między dwoma raportami minięto kilka przystanków, `stop_id` puste | słaba |
| `stopped_first` | pierwszy raport pojazdu już „stoi", `lo_ts` puste | słaba |

## Tabela `krakow_arrivals_v2`: predykcje (co pokazywała aplikacja)

Jeden wiersz = jeden przystanek kursu, który zniknął z listy przewidywanych przyjazdów.

| Kolumna | Opis |
|---|---|
| `vehicle_type`, `trip_id`, `service_date`, `route_id`, `vehicle_id`, `stop_id` | jak wyżej |
| `stop_key`, `stop_sequence` | który to przystanek kursu (`stop_sequence` bywa puste) |
| `status` | `passed` albo `trip_gone` (kurs zniknął z feedu) |
| `first_seen`, `last_seen` | kiedy przystanek pierwszy i ostatni raz był w feedzie |
| `gone_at`, `gone_wall` | kiedy zniknął z feedu (czas feedu i zegar komputera); **to nie jest faktyczny przyjazd** |
| `last_pred` | ostatnia przewidywana godzina przyjazdu |
| `last_delay_s`, `scheduled` | opóźnienie i godzina rozkładowa z feedu (często puste) |
| `snapshots` | JSON: predykcje ok. 15/10/5/3/1 min przed przyjazdem, `{"300": [kiedy_zapytano, na_kiedy_przewidywano]}` (sekundy unixowe) |

## Rozkład i widok

| Obiekt | Opis |
|---|---|
| `gtfs_schedule` | rozkład jazdy wybranych linii: kurs, nr przystanku, kierunek, godzina planowa (`arrival_sec` = sekundy od północy) |
| `v_przyjazdy` | widok łączący faktyczne przyjazdy z rozkładem: `linia`, `kierunek`, `planowo`, `faktycznie`, `opoznienie_s`, `najwczesniej`, `najpozniej`, `przedzial_s` |

`planowo` i `opoznienie_s` nie są zapisane w tabelach, liczy je widok.

## Uruchomienie

```bash
pip install -r requirements.txt
# .env: DATABASE_URL="postgresql://..."  VEHICLE_TYPES=bus,tram  ROUTES=194,144,494
python collector.py        # zbieranie (pętla, Ctrl+C kończy i zapisuje resztę do bazy)
python load_schedule.py    # raz: rozkład + widok (po pierwszym zapisie do bazy)
```

`.env` zawiera hasło do bazy i **nie może** trafić na GitHuba (jest w `.gitignore`).
