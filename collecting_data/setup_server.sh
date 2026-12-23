#!/usr/bin/env bash
# Instalacja kolektora na serwerze (Ubuntu / Debian).
# Uruchom na serwerze jako root, w folderze, do którego skopiowałeś pliki:
#
#     bash setup_server.sh
#
# Skrypt można uruchomić ponownie w dowolnej chwili (np. po wgraniu nowego collector.py):
# nic nie zepsuje, tylko podmieni pliki i zrestartuje kolektor. Dane i .env zostają.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/krakow-collector}"
APP_USER="${APP_USER:-collector}"
SERVICE_DIR="${SERVICE_DIR:-/etc/systemd/system}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "Uruchom jako root (po zalogowaniu przez ssh jako root)."
  exit 1
fi

for f in collector.py check.py requirements.txt; do
  if [ ! -f "$SRC_DIR/$f" ]; then
    echo "Brak pliku $f obok setup_server.sh (w $SRC_DIR). Skopiuj wszystkie pliki z komputera i spróbuj jeszcze raz."
    exit 1
  fi
done

echo "[1/6] Pakiety systemowe (chwilę potrwa)..."
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip fail2ban

echo "[2/6] Użytkownik '$APP_USER' (kolektor nie działa na koncie root)..."
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "$APP_USER"
fi

echo "[3/6] Pliki programu i środowisko Pythona w $APP_DIR ..."
mkdir -p "$APP_DIR"
install -m 644 "$SRC_DIR/collector.py" "$SRC_DIR/check.py" "$SRC_DIR/requirements.txt" "$APP_DIR/"
if [ ! -x "$APP_DIR/venv/bin/python" ]; then
  python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "[4/6] Ustawienia (.env)..."
ENV_FILE="$APP_DIR/.env"
if [ ! -s "$ENV_FILE" ] || ! grep -q '^DATABASE_URL=' "$ENV_FILE"; then
  url="${DATABASE_URL:-}"
  if [ -z "$url" ]; then
    echo "Wklej connection string z Neona i wciśnij Enter."
    echo "(podczas wklejania nic nie będzie widać, tak ma być)"
    read -r -s url
    echo
  fi
  case "$url" in
    postgres://*|postgresql://*) ;;
    *) echo "To nie wygląda jak adres bazy (powinien zaczynać się od postgresql://). Uruchom skrypt jeszcze raz."; exit 1 ;;
  esac
  bad_chars='[[:space:]"$`]'
  if [[ "$url" =~ $bad_chars ]]; then
    echo "W adresie są spacje albo znaki \" \$ \`: skopiuj go jeszcze raz, dokładnie tak jak pokazuje Neon."
    exit 1
  fi
  echo "Zapisuję adres bazy, host: $(printf '%s' "${url#*@}" | cut -d/ -f1)"
  (
    umask 077
    {
      printf 'DATABASE_URL="%s"\n' "$url"
      cat <<'EOF'
VEHICLE_TYPES=bus,tram
# puste ROUTES = wszystkie linie autobusowe (tramwaje i tak nie mają numeru linii w feedzie)
ROUTES=
# 0 = nie zbieraj predykcji ZTP (potrzebne tylko faktyczne przyjazdy; 3x mniej danych)
COLLECT_PREDICTIONS=0
# co ile minut paczka leci do bazy. 2 = na pierwszy test; potem ustaw 30
FLUSH_MINUTES=2
EOF
    } > "$ENV_FILE"
  )
else
  echo "Plik .env już istnieje, zostawiam go bez zmian."
fi

chown -R "$APP_USER":"$APP_USER" "$APP_DIR"
chmod 600 "$ENV_FILE"

echo "[5/6] Usługa systemd (start razem z serwerem, restart po awarii)..."
cat > "$SERVICE_DIR/krakow-collector.service" <<EOF
[Unit]
Description=Krakow GTFS-RT collector
After=network-online.target
Wants=network-online.target
# nigdy nie rezygnuj z restartowania, nawet po serii awarii
StartLimitIntervalSec=0

[Service]
Type=simple
User=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/venv/bin/python collector.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable krakow-collector >/dev/null 2>&1
systemctl enable --now fail2ban >/dev/null 2>&1 || true   # blokuje zgadywanie hasła do ssh

echo "[6/6] Kontrola przed startem..."
echo
if (cd "$APP_DIR" && runuser -u "$APP_USER" -- "$APP_DIR/venv/bin/python" check.py); then
  systemctl restart krakow-collector
  sleep 3
  systemctl --no-pager --full status krakow-collector 2>&1 | head -n 12 || true
  echo
  echo "GOTOWE. Kolektor działa i wystartuje sam po każdym restarcie serwera."
  echo "  logi na żywo (Ctrl+C wychodzi, kolektor działa dalej):  journalctl -u krakow-collector -f"
  echo "  zmiana zapisu do bazy na co 30 min (po udanym teście):"
  echo "     sed -i 's/^FLUSH_MINUTES=.*/FLUSH_MINUTES=30/' $ENV_FILE && systemctl restart krakow-collector"
else
  echo
  echo "Kontrola NIE przeszła, więc kolektora nie uruchomiłem. Przeczytaj powyżej, co jest nie tak."
  echo "Jeśli problemem jest adres bazy: usuń plik z ustawieniami i uruchom skrypt jeszcze raz, zapyta o adres od nowa:"
  echo "     rm $ENV_FILE && bash setup_server.sh"
  echo "Jeśli innym problemem są feedy ZTP, napisz mi dokładnie, co wypisała kontrola."
  exit 1
fi
