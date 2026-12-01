#!/bin/bash
set -euo pipefail

readonly INSTALL_DIR="/opt/serial2modbustcp"
readonly CONFIG_DIR="/etc/serial2modbustcp"
readonly SERVICE_USER="modbus"
readonly SERVICE_GROUP="dialout"
readonly SERVICE_NAME="serial2modbustcp.service"
readonly SERVICE_FILE="/etc/systemd/system/$SERVICE_NAME"
readonly NEON_SERVICE_NAME="modbus2neon.service"
readonly NEON_SERVICE_FILE="/etc/systemd/system/$NEON_SERVICE_NAME"
readonly SPOOL_DIR="/var/lib/serial2modbustcp"
readonly USER_MARKER="$INSTALL_DIR/.service-user-created"
readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
    cat <<EOF
Verwendung: $(basename "$0") [OPTION]

Ohne Option werden serial2modbustcp und modbus2neon installiert oder aktualisiert.

Optionen:
  -u  Deinstalliert Anwendung und systemd-Dienst
  -h  Zeigt diese Hilfe

Bei der Deinstallation bleiben $CONFIG_DIR und $SPOOL_DIR erhalten.
Der Service-Benutzer wird nur entfernt, wenn dieses Skript ihn angelegt hat.
EOF
}

run_as_root() {
    if (( EUID == 0 )); then
        "$@"
    else
        sudo "$@"
    fi
}

require_command() {
    if ! command -v "$1" >/dev/null 2>&1; then
        echo "Fehler: Benoetigtes Kommando nicht gefunden: $1" >&2
        exit 1
    fi
}

check_privilege_tool() {
    if (( EUID != 0 )); then
        require_command sudo
    fi
}

install_gateway() {
    local required_file
    local user_created=false

    echo "=== serial2modbustcp Installation ==="

    require_command python3
    require_command systemctl
    check_privilege_tool

    for required_file in \
        serial2modbustcp.py \
        modbus2neon.py \
        schema.sql \
        requirements.txt \
        config.json.example \
        modbus2neon.json.example \
        neon.env.example \
        "$SERVICE_NAME" \
        "$NEON_SERVICE_NAME"; do
        if [[ ! -f "$SCRIPT_DIR/$required_file" ]]; then
            echo "Fehler: Installationsdatei fehlt: $SCRIPT_DIR/$required_file" >&2
            exit 1
        fi
    done

    echo "Bereite Installationsverzeichnis vor: $INSTALL_DIR"
    run_as_root install -d -m 0755 "$INSTALL_DIR"

    if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
        echo "Erstelle Benutzer: $SERVICE_USER"
        run_as_root useradd -r -s /usr/sbin/nologin -d "$INSTALL_DIR" "$SERVICE_USER"
        user_created=true
    fi

    # Auch bei einem bereits vorhandenen Benutzer die benoetigte Gruppe setzen.
    run_as_root usermod -aG "$SERVICE_GROUP" "$SERVICE_USER"
    if [[ "$user_created" == true ]]; then
        run_as_root touch "$USER_MARKER"
    fi

    echo "Installiere Anwendungsdateien"
    run_as_root install -m 0644 "$SCRIPT_DIR/serial2modbustcp.py" "$INSTALL_DIR/"
    run_as_root install -m 0644 "$SCRIPT_DIR/modbus2neon.py" "$INSTALL_DIR/"
    run_as_root install -m 0644 "$SCRIPT_DIR/schema.sql" "$INSTALL_DIR/"
    run_as_root install -m 0644 "$SCRIPT_DIR/requirements.txt" "$INSTALL_DIR/"

    if [[ ! -x "$INSTALL_DIR/venv/bin/python" ]]; then
        echo "Erstelle Python Virtual Environment"
        run_as_root python3 -m venv "$INSTALL_DIR/venv"
    else
        echo "Python Virtual Environment ist bereits vorhanden"
    fi
    run_as_root "$INSTALL_DIR/venv/bin/python" -m pip install --upgrade pip
    run_as_root "$INSTALL_DIR/venv/bin/python" -m pip install \
        -r "$INSTALL_DIR/requirements.txt"

    echo "Bereite Konfiguration vor"
    run_as_root install -d -m 0755 "$CONFIG_DIR"
    if [[ ! -f "$CONFIG_DIR/config.json" ]]; then
        run_as_root install -m 0644 \
            "$SCRIPT_DIR/config.json.example" "$CONFIG_DIR/config.json"
        echo "Konfiguration unter $CONFIG_DIR/config.json erstellt"
        echo "Bitte anpassen!"
    else
        echo "Konfiguration existiert bereits und bleibt unveraendert"
        run_as_root chmod 0644 "$CONFIG_DIR/config.json"
    fi

    if [[ ! -f "$CONFIG_DIR/modbus2neon.json" ]]; then
        run_as_root install -m 0644 \
            "$SCRIPT_DIR/modbus2neon.json.example" "$CONFIG_DIR/modbus2neon.json"
        echo "Neon-Konfiguration unter $CONFIG_DIR/modbus2neon.json erstellt"
        echo "Bitte instanz anpassen!"
    else
        echo "modbus2neon.json existiert bereits und bleibt unveraendert"
    fi

    if [[ ! -f "$CONFIG_DIR/neon.env" ]]; then
        run_as_root install -m 0600 \
            "$SCRIPT_DIR/neon.env.example" "$CONFIG_DIR/neon.env"
        echo "Bitte DATABASE_URL in $CONFIG_DIR/neon.env setzen"
    else
        echo "neon.env existiert bereits und bleibt unveraendert"
    fi

    echo "Bereite Spool-Verzeichnis vor: $SPOOL_DIR"
    run_as_root install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$SPOOL_DIR"

    # Der Dienst muss seine Programmdateien nur lesen und ausfuehren. Root als
    # Besitzer verhindert, dass ein kompromittierter Dienst sie veraendern kann.
    run_as_root chown -R root:root "$INSTALL_DIR"

    echo "Installiere systemd-Dienste"
    run_as_root install -m 0644 "$SCRIPT_DIR/$SERVICE_NAME" "$SERVICE_FILE"
    run_as_root install -m 0644 "$SCRIPT_DIR/$NEON_SERVICE_NAME" "$NEON_SERVICE_FILE"
    run_as_root systemctl daemon-reload
    run_as_root systemctl enable "$SERVICE_NAME" "$NEON_SERVICE_NAME"

    # Eine laufende Installation wird aktualisiert, aber ein gestoppter Dienst
    # wird nicht unerwartet gestartet.
    for service_name in "$SERVICE_NAME" "$NEON_SERVICE_NAME"; do
        if run_as_root systemctl is-active --quiet "$service_name"; then
            echo "Starte laufenden Dienst mit der neuen Version neu: $service_name"
            run_as_root systemctl restart "$service_name"
        fi
    done

    echo
    echo "=== Installation abgeschlossen ==="
    echo
    echo "Naechste Schritte:"
    echo "  1. Zaehler anpassen:        sudo nano $CONFIG_DIR/config.json"
    echo "  2. Instanz setzen:          sudo nano $CONFIG_DIR/modbus2neon.json"
    echo "  3. Neon-Verbindung setzen:  sudo nano $CONFIG_DIR/neon.env"
    echo "  4. Dienste starten:         sudo systemctl start $SERVICE_NAME $NEON_SERVICE_NAME"
    echo "  5. Status pruefen:          sudo systemctl status $SERVICE_NAME $NEON_SERVICE_NAME"
    echo "  6. Logs anzeigen:           sudo journalctl -u $NEON_SERVICE_NAME -f"
    echo "  7. Deinstallieren:          $0 -u"
}

uninstall_gateway() {
    local remove_service_user=false

    echo "=== serial2modbustcp Deinstallation ==="

    require_command systemctl
    check_privilege_tool

    if [[ -f "$USER_MARKER" ]]; then
        remove_service_user=true
    fi

    local removed_service=false
    local service_name
    local service_file
    for service_name in "$SERVICE_NAME" "$NEON_SERVICE_NAME"; do
        service_file="/etc/systemd/system/$service_name"
        if [[ -f "$service_file" ]]; then
            echo "Stoppe und entferne systemd-Dienst: $service_name"
            run_as_root systemctl disable --now "$service_name" || true
            run_as_root rm -f "$service_file"
            removed_service=true
        fi
    done
    if [[ "$removed_service" == true ]]; then
        run_as_root systemctl daemon-reload
        run_as_root systemctl reset-failed "$SERVICE_NAME" "$NEON_SERVICE_NAME" 2>/dev/null || true
    else
        echo "systemd-Dienste sind bereits entfernt"
    fi

    if [[ -d "$INSTALL_DIR" ]]; then
        echo "Entferne $INSTALL_DIR"
        run_as_root rm -rf "$INSTALL_DIR"
    else
        echo "Installationsverzeichnis ist bereits entfernt"
    fi

    if [[ "$remove_service_user" == true ]] \
        && id -u "$SERVICE_USER" >/dev/null 2>&1; then
        echo "Entferne vom Skript angelegten Benutzer: $SERVICE_USER"
        run_as_root userdel "$SERVICE_USER"
    fi

    echo
    echo "=== Deinstallation abgeschlossen ==="
    echo "Beibehalten: $CONFIG_DIR und $SPOOL_DIR"
}

mode="install"
while getopts ":uh" option; do
    case "$option" in
        u)
            mode="uninstall"
            ;;
        h)
            usage
            exit 0
            ;;
        :)
            echo "Fehler: Option -$OPTARG benoetigt ein Argument." >&2
            usage >&2
            exit 2
            ;;
        \?)
            echo "Fehler: Unbekannte Option -$OPTARG" >&2
            usage >&2
            exit 2
            ;;
    esac
done
shift $((OPTIND - 1))

if (( $# > 0 )); then
    echo "Fehler: Unerwartete Argumente: $*" >&2
    usage >&2
    exit 2
fi

if [[ "$mode" == "uninstall" ]]; then
    uninstall_gateway
else
    install_gateway
fi
