#!/bin/bash

# OWL Central Controller Setup Script
# This script sets up a Raspberry Pi as the central controller for multiple OWLs
# It configures network, MQTT broker, dashboard, and kiosk mode

# Define colors for status messages
RED='\033[0;31m'    # Red for ERROR messages
ORANGE='\033[0;33m' # Orange for warnings
GREEN='\033[0;32m'  # Green for INFO and success messages
NC='\033[0m'        # No color (reset)
TICK="${GREEN}[OK]${NC}"
CROSS="${RED}[FAIL]${NC}"
SCRIPT_DIR=$(dirname "$(realpath "$0")")
CURRENT_USER=${SUDO_USER:-$(whoami)}

# Check if run with sudo (required for this setup)
if [ "$EUID" -ne 0 ]; then
   echo -e "${RED}[ERROR] This script must be run with sudo privileges.${NC}"
   echo -e "${RED}[ERROR] Please run: sudo ./controller_setup.sh${NC}"
   exit 1
fi

echo -e "${GREEN}============================================${NC}"
echo -e "${GREEN}    OWL In-Cab Controller Setup${NC}"
echo -e "${GREEN}============================================${NC}"
echo -e ""
echo -e "This script will configure this Raspberry Pi as the"
echo -e "in-cab controller for multiple OWL units."
echo -e ""
echo -e "The controller will:"
echo -e "  • Install all required system packages"
echo -e "  • Create a Python virtual environment"
echo -e "  • Configure MQTT broker for OWL communication"
echo -e "  • Set up Nginx web server with SSL"
echo -e "  • Configure WiFi or Ethernet with static IP"
echo -e "  • Optional: Enable kiosk mode for display"
echo -e ""

# Initialize status tracking variables
STATUS_PACKAGES=""
STATUS_WIFI_CONNECT=""
STATUS_STATIC_IP=""
STATUS_MQTT_BROKER=""
STATUS_PYTHON_VENV=""
STATUS_NGINX_CONFIG=""
STATUS_SSL_CERT=""
STATUS_AVAHI_CONFIG=""
STATUS_DASHBOARD_SERVICE=""
STATUS_KIOSK_MODE=""
STATUS_DISPLAY_ROTATION=""
STATUS_UFW_CONFIG=""
STATUS_CE_HARDENING=""
STATUS_SERVICES=""
STATUS_CONTROLLER_INI=""
STATUS_AGENT_DEPS=""
STATUS_CLOUD_HELPER=""

ERROR_PACKAGES=""
ERROR_WIFI_CONNECT=""
ERROR_STATIC_IP=""
ERROR_MQTT_BROKER=""
ERROR_PYTHON_VENV=""
ERROR_NGINX_CONFIG=""
ERROR_SSL_CERT=""
ERROR_AVAHI_CONFIG=""
ERROR_DASHBOARD_SERVICE=""
ERROR_KIOSK_MODE=""
ERROR_DISPLAY_ROTATION=""
ERROR_UFW_CONFIG=""
ERROR_CE_HARDENING=""
ERROR_SERVICES=""
ERROR_CONTROLLER_INI=""
ERROR_AGENT_DEPS=""

# Function to check the exit status of the last executed command
check_status() {
  if [ $? -ne 0 ]; then
    echo -e "${CROSS} $1 failed."
    eval "STATUS_$2='${CROSS}'"
    eval "ERROR_$2='$1 failed'"
    return 1
  else
    echo -e "${TICK} $1 completed successfully."
    eval "STATUS_$2='${TICK}'"
  fi
}

# Test MQTT broker function
test_mqtt_broker() {
    echo -e "${GREEN}[INFO] Testing MQTT broker...${NC}"
    local mqtt_test_passed=false
    local warnings=()

    # Test 1: Check if mosquitto service is running
    if systemctl is-active --quiet mosquitto; then
        echo -e "${TICK} Mosquitto service is running"
    else
        echo -e "${CROSS} Mosquitto service is not running"
        return 1
    fi

    # Test 2: Check if mosquitto is listening on port 1883
    if netstat -tln 2>/dev/null | grep -q ":1883 "; then
        echo -e "${TICK} Mosquitto is listening on port 1883"
    elif ss -tln 2>/dev/null | grep -q ":1883 "; then
        echo -e "${TICK} Mosquitto is listening on port 1883"
    else
        echo -e "${CROSS} Mosquitto is not listening on port 1883"
        return 1
    fi

    # Test 3: Test local connection (localhost)
    echo -e "${GREEN}[INFO] Testing local MQTT connection...${NC}"
    broker_login_args
    for attempt in 1 2 3; do
        if timeout 5 mosquitto_pub -h localhost "${MQTT_LOGIN[@]}" -t "test/controller/setup" -m "test_local_$attempt" 2>/dev/null; then
            echo -e "${TICK} Local MQTT connection successful (attempt $attempt)"
            mqtt_test_passed=true
            break
        else
            if [ $attempt -eq 3 ]; then
                echo -e "${CROSS} Local MQTT connection failed after 3 attempts"
                return 1
            else
                echo -e "${ORANGE}[INFO] Local connection attempt $attempt failed, retrying...${NC}"
                sleep 2
            fi
        fi
    done

    # Test 4: Check configuration file
    if [ -f "/etc/mosquitto/conf.d/owl_controller.conf" ]; then
        if grep -qE "^allow_anonymous (true|false)" /etc/mosquitto/conf.d/owl_controller.conf &&
           grep -q "listener 1883 0.0.0.0" /etc/mosquitto/conf.d/owl_controller.conf; then
            echo -e "${TICK} MQTT configuration file is correct"
        else
            echo -e "${CROSS} MQTT configuration file has issues"
            return 1
        fi
    else
        echo -e "${CROSS} MQTT configuration file missing"
        return 1
    fi

    # Summary
    if [ "$mqtt_test_passed" = true ]; then
        echo -e "${TICK} MQTT broker core functionality verified"
        return 0
    else
        echo -e "${CROSS} MQTT broker failed core functionality tests"
        return 1
    fi
}

# On a rig that asks OWLs for a login ([MQTT] require_login = True) the
# broker tests below must log in too, as the controller: its password is in
# CONTROLLER.ini (tools/ce_hardening_setup.sh puts it there). An open broker
# ignores a login, so they pass it whenever there is one.
MQTT_LOGIN=()
broker_login_args() {
    local password
    password="$(awk '/^\[/ { in_mqtt = ($0 == "[MQTT]") }
                     in_mqtt && /^broker_password[ \t]*=/ { sub(/^[^=]*=[ \t]*/, ""); print; exit }' \
                "${SCRIPT_DIR}/../../config/CONTROLLER.ini" 2>/dev/null)"
    MQTT_LOGIN=()
    [[ -n "$password" ]] && MQTT_LOGIN=(-u controller -P "$password")
    return 0
}

final_mqtt_validation() {
    echo -e "${GREEN}[INFO] Final MQTT connectivity validation...${NC}"
    broker_login_args
    if timeout 3 mosquitto_pub -h localhost "${MQTT_LOGIN[@]}" -t "owl/test/controller" -m "controller_ready" 2>/dev/null; then
        echo -e "${TICK} MQTT broker ready for OWL communication"
    else
        echo -e "${ORANGE}[WARNING] Final MQTT test failed - check logs after reboot: journalctl -u mosquitto${NC}"
    fi
}

# Masked password input function
read_password_masked() {
    local prompt="$1"
    local password=""
    local char

    printf "%s" "$prompt"

    while IFS= read -r -s -n1 char; do
        if [ -z "$char" ]; then
            break
        fi

        case "$char" in
            $'\n'|$'\r'|$'\x0a'|$'\x0d')
                break
                ;;
            $'\177'|$'\b')
                if [ -n "$password" ]; then
                    password=${password%?}
                    printf '\b \b'
                fi
                ;;
            *)
                password+="$char"
                printf '*'
                ;;
        esac
    done

    printf '\n'
    REPLY="$password"
}

_validate_ip() {
  local ip="$1"
  # Basic format check
  if ! [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
    return 1
  fi
  # Octet range check 0..255
  IFS='.' read -r a b c d <<<"$ip"
  for o in "$a" "$b" "$c" "$d"; do
    # 10#: a leading zero (192.168.008.1) would be read as octal and fail
    if (( 10#$o < 0 || 10#$o > 255 )); then
      return 1
    fi
  done
  return 0
}

_ip_base() {  # first three octets
  IFS='.' read -r a b c _ <<<"$1"
  echo "${a}.${b}.${c}"
}

_last_octet() {
  IFS='.' read -r _ _ _ d <<<"$1"
  echo "$d"
}

# Collect user input
collect_user_input() {
    echo -e "${GREEN}[INFO] Controller Configuration${NC}"
    echo -e "${GREEN}=======================================${NC}"

    # Connection type — ask BEFORE any WiFi-specific questions so we can skip
    # SSID/password entirely on wired installs.
    echo -e "${GREEN}[INFO] Select network connection type:${NC}"
    echo "  1) WiFi     - Connect to an existing WiFi network"
    echo "  2) Ethernet - Use a wired LAN connection (eth0)"
    echo ""

    NET_INTERFACE=""
    WIFI_SSID=""
    WIFI_PASSWORD=""

    while true; do
        read -p "Select connection type (1 or 2, default: 1): " conn_choice
        conn_choice=${conn_choice:-1}
        if [[ "$conn_choice" == "1" ]]; then
            NET_INTERFACE="wifi"
            echo -e "${GREEN}[INFO] WiFi connection selected${NC}"
            break
        elif [[ "$conn_choice" == "2" ]]; then
            NET_INTERFACE="ethernet"
            echo -e "${GREEN}[INFO] Ethernet connection selected${NC}"
            break
        else
            echo -e "${RED}[ERROR] Invalid selection. Please enter 1 or 2.${NC}"
        fi
    done
    echo ""

    if [[ "$NET_INTERFACE" == "wifi" ]]; then
        # WiFi Settings
        read -p "Enter your WiFi network name (SSID): " WIFI_SSID
        while [ -z "$WIFI_SSID" ]; do
            echo -e "${RED}[ERROR] SSID cannot be empty.${NC}"
            read -p "Enter your WiFi network name (SSID): " WIFI_SSID
        done

        # WiFi Password with confirmation
        while true; do
            read_password_masked "Enter WiFi password: "
            WIFI_PASSWORD="$REPLY"
            if [ -z "$WIFI_PASSWORD" ]; then
                echo -e "${RED}[ERROR] Password cannot be empty.${NC}"
                continue
            fi
            read_password_masked "Re-enter WiFi password to confirm: "
            WIFI_PASSWORD_CONFIRM="$REPLY"
            if [ "$WIFI_PASSWORD" != "$WIFI_PASSWORD_CONFIRM" ]; then
                echo -e "${RED}[ERROR] Passwords do not match. Please try again.${NC}"
                continue
            fi
            break
        done
    else
        echo -e "${GREEN}[INFO] Ethernet selected — skipping WiFi credentials.${NC}"
        echo -e "${GREEN}[INFO] Make sure the Ethernet cable is connected to eth0 before rebooting.${NC}"
    fi

    # Network Configuration (with validation)
    while :; do
        # Static IP
        read -r -p "Enter controller static IP (default: 192.168.1.2): " STATIC_IP
        STATIC_IP=${STATIC_IP:-192.168.1.2}
        while ! _validate_ip "$STATIC_IP"; do
          echo -e "${RED}[ERROR] Invalid IP format. Please enter a valid IPv4 address.${NC}"
          read -r -p "Enter controller static IP (default: 192.168.1.2): " STATIC_IP
          STATIC_IP=${STATIC_IP:-192.168.1.2}
        done
        # Avoid .0/.255 for the host
        lo="$(_last_octet "$STATIC_IP")"
        if [[ "$lo" == "0" || "$lo" == "255" ]]; then
          echo -e "${ORANGE}[WARN] Host octet .0 or .255 is usually reserved. Choose another IP.${NC}"
          continue
        fi

        # Gateway
        read -r -p "Enter router/gateway IP (default: 192.168.1.1): " GATEWAY_IP
        GATEWAY_IP=${GATEWAY_IP:-192.168.1.1}
        while ! _validate_ip "$GATEWAY_IP"; do
          echo -e "${RED}[ERROR] Invalid gateway IP.${NC}"
          read -r -p "Enter router/gateway IP (default: 192.168.1.1): " GATEWAY_IP
          GATEWAY_IP=${GATEWAY_IP:-192.168.1.1}
        done

        # Subnet consistency check
        STATIC_BASE="$(_ip_base "$STATIC_IP")"
        GATE_BASE="$(_ip_base "$GATEWAY_IP")"

        if [[ "$STATIC_BASE" != "$GATE_BASE" ]]; then
          echo -e "${ORANGE}[WARN] Controller IP base (${STATIC_BASE}.x) differs from Gateway base (${GATE_BASE}.x).${NC}"
          echo -e "${ORANGE}[WARN] Please re-enter so they share the same subnet.${NC}"
          continue
        fi

        echo -e "${GREEN}[OK] Network OK: Controller ${STATIC_IP}, Gateway ${GATEWAY_IP} (base ${STATIC_BASE}.x).${NC}"
        break
    done

    read -p "Enter hostname (default: owl-controller): " HOSTNAME
    HOSTNAME=${HOSTNAME:-owl-controller}

    # Kiosk Mode
    read -p "Enable kiosk mode on boot? (y/n, default: y): " KIOSK_MODE
    KIOSK_MODE=${KIOSK_MODE:-y}

    # Which screen opens on the controller ([WebDashboard] ui). Data
    # collection is a simple record screen: detection stays off on every OWL.
    echo ""
    echo -e "${GREEN}[INFO] Select the dashboard this controller opens:${NC}"
    echo "  1) Full control     (detection, spraying, config, AI — OWL default)"
    echo "  2) Data collection  (one record button, images, map, upload; no spraying)"
    echo ""
    # A re-run keeps the current screen as the default, so pressing Enter
    # never silently turns a collect rig back into a spraying dashboard.
    local ui_default=1
    if grep -qE '^ui[[:space:]]*=[[:space:]]*collect' "${SCRIPT_DIR}/../../config/CONTROLLER.ini" 2>/dev/null; then
        ui_default=2
    fi
    DASHBOARD_UI="full"
    while true; do
        read -p "Select dashboard (1-2, default ${ui_default}): " ui_choice
        ui_choice=${ui_choice:-$ui_default}
        case "$ui_choice" in
            1) DASHBOARD_UI="full"; break ;;
            2) DASHBOARD_UI="collect"; break ;;
            *) echo -e "${RED}[ERROR] Invalid selection.${NC}" ;;
        esac
    done

    # Display type, resolution and orientation (for kiosk display)
    SCREEN_WIDTH=1280
    SCREEN_HEIGHT=800
    DISPLAY_TYPE="edatec"          # edatec / rpi_touch2 / generic
    DISPLAY_ORIENTATION="landscape"
    DISPLAY_ROTATION=0             # DSI panel rotation 0/90/180/270 (Touch Display 2 only)
    DSI_TOUCH2="no"                # yes = Raspberry Pi Touch Display 2 (needs panel rotation)

    if [[ "$KIOSK_MODE" =~ ^[Yy]$ ]]; then
        echo ""
        echo -e "${GREEN}[INFO] Select your display:${NC}"
        echo "  1) EDATEC HMI3010 10.1\"         (1280x800, landscape — OWL default)"
        echo "  2) Raspberry Pi Touch Display 2  (720x1280 panel — rotates to 1280x720 landscape)"
        echo "  3) Generic HDMI / other          (pick a resolution)"
        echo "  4) EDATEC 7\"                    (1024x600, landscape)"
        echo ""

        while true; do
            read -p "Select display (1-4, default 1): " display_choice
            display_choice=${display_choice:-1}
            case "$display_choice" in
                1) DISPLAY_TYPE="edatec"; DSI_TOUCH2="no"; SCREEN_WIDTH=1280; SCREEN_HEIGHT=800
                   DISPLAY_ROTATION=0; DISPLAY_ORIENTATION="landscape"; break ;;
                4) DISPLAY_TYPE="edatec7"; DSI_TOUCH2="no"; SCREEN_WIDTH=1024; SCREEN_HEIGHT=600
                   DISPLAY_ROTATION=0; DISPLAY_ORIENTATION="landscape"; break ;;
                2) DISPLAY_TYPE="rpi_touch2"; DSI_TOUCH2="yes"; break ;;
                3) DISPLAY_TYPE="generic"; DSI_TOUCH2="no"; DISPLAY_ROTATION=0; DISPLAY_ORIENTATION="landscape"
                   echo ""
                   echo -e "${GREEN}[INFO] Select display resolution:${NC}"
                   echo "  1) 1024x600  (7\" alternative)"
                   echo "  2) 1920x1080 (Full HD)"
                   echo "  3) 1280x800"
                   echo "  4) Custom"
                   echo ""
                   while true; do
                       read -p "Select resolution (1-4, default 2): " res_choice
                       res_choice=${res_choice:-2}
                       case "$res_choice" in
                           1) SCREEN_WIDTH=1024; SCREEN_HEIGHT=600; break ;;
                           2) SCREEN_WIDTH=1920; SCREEN_HEIGHT=1080; break ;;
                           3) SCREEN_WIDTH=1280; SCREEN_HEIGHT=800; break ;;
                           4)
                               read -p "Enter width (e.g. 1280): " SCREEN_WIDTH
                               read -p "Enter height (e.g. 720): " SCREEN_HEIGHT
                               if [[ "$SCREEN_WIDTH" =~ ^[0-9]+$ ]] && [[ "$SCREEN_HEIGHT" =~ ^[0-9]+$ ]]; then
                                   break
                               else
                                   echo -e "${RED}[ERROR] Invalid dimensions. Enter numbers only.${NC}"
                               fi
                               ;;
                           *) echo -e "${RED}[ERROR] Invalid selection.${NC}" ;;
                       esac
                   done
                   break ;;
                *) echo -e "${RED}[ERROR] Invalid selection.${NC}" ;;
            esac
        done

        # Orientation — only the Touch Display 2 is portrait-native and needs
        # rotating. The panel overlay's rotation= parameter carries the touch
        # digitizer WITH the display; a compositor-only rotation (Screen
        # Configuration / wlr-randr) rotates pixels but leaves touch in portrait,
        # which is the classic "landscape screen, vertical touch" symptom.
        if [[ "$DSI_TOUCH2" == "yes" ]]; then
            echo ""
            echo -e "${GREEN}[INFO] Select display orientation (landscape strongly recommended):${NC}"
            echo "  1) Landscape             (recommended)"
            echo "  2) Landscape (inverted)  (use if it comes up upside down)"
            echo "  3) Portrait              (native, tall)"
            echo "  4) Portrait (inverted)"
            echo ""
            while true; do
                read -p "Select orientation (1-4, default 1): " orient_choice
                orient_choice=${orient_choice:-1}
                case "$orient_choice" in
                    1) DISPLAY_ORIENTATION="landscape";          DISPLAY_ROTATION=90;  SCREEN_WIDTH=1280; SCREEN_HEIGHT=720; break ;;
                    2) DISPLAY_ORIENTATION="landscape-inverted"; DISPLAY_ROTATION=270; SCREEN_WIDTH=1280; SCREEN_HEIGHT=720; break ;;
                    3) DISPLAY_ORIENTATION="portrait";           DISPLAY_ROTATION=0;   SCREEN_WIDTH=720;  SCREEN_HEIGHT=1280; break ;;
                    4) DISPLAY_ORIENTATION="portrait-inverted";  DISPLAY_ROTATION=180; SCREEN_WIDTH=720;  SCREEN_HEIGHT=1280; break ;;
                    *) echo -e "${RED}[ERROR] Invalid selection.${NC}" ;;
                esac
            done
            if [[ "$DISPLAY_ORIENTATION" != "landscape" && "$DISPLAY_ORIENTATION" != "landscape-inverted" ]]; then
                echo -e "${ORANGE}[WARN] Portrait selected. The OWL dashboard is laid out for landscape (1280x720 or wider) — some panels may not fit. Landscape is strongly recommended.${NC}"
            fi
        fi

        echo -e "${GREEN}[INFO] Display: ${DISPLAY_TYPE} — ${SCREEN_WIDTH}x${SCREEN_HEIGHT} (${DISPLAY_ORIENTATION})${NC}"
    fi

    # GPS Configuration — select source (none / serial / tcp / gpsd)
    echo ""
    echo -e "${GREEN}[INFO] GPS Configuration${NC}"
    echo -e "  Select a GPS source for the controller. This enables"
    echo -e "  speed-adaptive actuation and track recording."
    echo ""
    echo -e "    1) None           — no GPS (default)"
    echo -e "    2) USB serial     — a Ublox or similar USB dongle on /dev/ttyACM* or /dev/ttyUSB*"
    echo -e "    3) Teltonika TCP  — NMEA forwarded by a router to port 8500"
    echo -e "    4) gpsd           — read from the local gpsd daemon (localhost:2947)"
    echo ""

    GPS_SOURCE="none"
    GPS_BOOM_WIDTH="12.0"
    GPS_SERIAL_DEV="/dev/ttyACM0"
    GPS_SERIAL_BAUD="9600"
    GPS_INSTALL_GPSD="no"

    while true; do
        read -p "Select GPS source (1-4, default 1): " gps_choice
        gps_choice=${gps_choice:-1}
        case "$gps_choice" in
            1) GPS_SOURCE="none"; break ;;
            2) GPS_SOURCE="serial"; break ;;
            3) GPS_SOURCE="tcp"; break ;;
            4) GPS_SOURCE="gpsd"; GPS_INSTALL_GPSD="yes"; break ;;
            *) echo -e "${RED}[ERROR] Invalid selection. Choose 1-4.${NC}" ;;
        esac
    done

    if [[ "$GPS_SOURCE" == "serial" ]]; then
        # Auto-probe common serial devices and offer the first we find
        DETECTED_DEV=""
        for cand in /dev/ttyACM0 /dev/ttyACM1 /dev/ttyUSB0 /dev/ttyUSB1; do
            if [ -e "$cand" ]; then
                DETECTED_DEV="$cand"
                break
            fi
        done
        if [ -n "$DETECTED_DEV" ]; then
            echo -e "${GREEN}[INFO] Detected serial device: ${DETECTED_DEV}${NC}"
            GPS_SERIAL_DEV="$DETECTED_DEV"
        fi
        read -p "Serial device path (default: ${GPS_SERIAL_DEV}): " _tmp
        GPS_SERIAL_DEV="${_tmp:-$GPS_SERIAL_DEV}"
        read -p "Serial baud rate (default: ${GPS_SERIAL_BAUD}): " _tmp
        GPS_SERIAL_BAUD="${_tmp:-$GPS_SERIAL_BAUD}"
    fi

    if [[ "$GPS_SOURCE" == "gpsd" ]]; then
        # gpsd needs a device hint for its own config
        DETECTED_DEV=""
        for cand in /dev/ttyACM0 /dev/ttyACM1 /dev/ttyUSB0 /dev/ttyUSB1; do
            if [ -e "$cand" ]; then
                DETECTED_DEV="$cand"
                break
            fi
        done
        if [ -n "$DETECTED_DEV" ]; then
            echo -e "${GREEN}[INFO] gpsd will be configured for detected device: ${DETECTED_DEV}${NC}"
            GPS_SERIAL_DEV="$DETECTED_DEV"
        fi
        read -p "Device for gpsd to read (default: ${GPS_SERIAL_DEV}): " _tmp
        GPS_SERIAL_DEV="${_tmp:-$GPS_SERIAL_DEV}"
    fi

    if [[ "$GPS_SOURCE" != "none" ]]; then
        read -p "Enter boom width in metres (default: 12.0): " _tmp
        GPS_BOOM_WIDTH="${_tmp:-12.0}"
    fi

    case "$GPS_SOURCE" in
        none)   echo -e "${GREEN}[INFO] GPS disabled${NC}" ;;
        serial) echo -e "${GREEN}[INFO] GPS: USB serial on ${GPS_SERIAL_DEV} @ ${GPS_SERIAL_BAUD}, boom ${GPS_BOOM_WIDTH}m${NC}" ;;
        tcp)    echo -e "${GREEN}[INFO] GPS: Teltonika NMEA on port 8500, boom ${GPS_BOOM_WIDTH}m${NC}" ;;
        gpsd)   echo -e "${GREEN}[INFO] GPS: gpsd daemon (${GPS_SERIAL_DEV}), boom ${GPS_BOOM_WIDTH}m${NC}" ;;
    esac

    # Display Summary
    echo -e ""
    echo -e "${GREEN}[INFO] Configuration Summary:${NC}"
    echo -e "======================================="
    if [[ "$NET_INTERFACE" == "wifi" ]]; then
        echo -e "Connection: WiFi (${WIFI_SSID})"
        echo -e "WiFi Password: [HIDDEN]"
    else
        echo -e "Connection: Ethernet (eth0)"
    fi
    echo -e "Static IP: ${STATIC_IP}"
    echo -e "Gateway: ${GATEWAY_IP}"
    echo -e "Hostname: ${HOSTNAME}"
    echo -e "Kiosk Mode: ${KIOSK_MODE}"
    if [[ "$DASHBOARD_UI" == "collect" ]]; then
        echo -e "Dashboard: Data collection (detection off)"
    else
        echo -e "Dashboard: Full control"
    fi
    if [[ "$KIOSK_MODE" =~ ^[Yy]$ ]]; then
        echo -e "Display: ${DISPLAY_TYPE} (${SCREEN_WIDTH}x${SCREEN_HEIGHT}, ${DISPLAY_ORIENTATION})"
    fi
    case "$GPS_SOURCE" in
        none)   echo -e "GPS: Disabled" ;;
        serial) echo -e "GPS: USB serial (${GPS_SERIAL_DEV} @ ${GPS_SERIAL_BAUD}, boom ${GPS_BOOM_WIDTH}m)" ;;
        tcp)    echo -e "GPS: Teltonika TCP (port 8500, boom ${GPS_BOOM_WIDTH}m)" ;;
        gpsd)   echo -e "GPS: gpsd daemon (${GPS_SERIAL_DEV}, boom ${GPS_BOOM_WIDTH}m)" ;;
    esac
    echo -e ""
    echo -e "Access Information:"
    echo -e "  Dashboard: https://${HOSTNAME}.local/ or https://${STATIC_IP}/"
    echo -e "  MQTT Broker: ${STATIC_IP}:1883"
    echo -e ""

    read -p "Continue with these settings? (y/n): " confirm
    if [[ ! "$confirm" =~ ^[Yy]$ ]]; then
        echo -e "${RED}[ERROR] Setup cancelled by user.${NC}"
        exit 1
    fi
}

# Step 1: Install system packages
install_system_packages() {
    echo -e "${GREEN}[INFO] Updating system package list...${NC}"
    apt-get update
    apt full-upgrade -y
    check_status "System update" "PACKAGES"

    echo -e "${GREEN}[INFO] Installing required system packages...${NC}"
    apt-get install -y \
        mosquitto mosquitto-clients \
        nginx \
        ufw \
        openssl \
        avahi-daemon \
        net-tools \
        python3-pip \
        python3-venv python3-full \
        chromium \
        wlr-randr \
        network-manager

    check_status "Installing system packages" "PACKAGES"
}

# Step 2: Setup Python virtual environment
setup_python_venv() {
    echo -e "${GREEN}[INFO] Setting up Python virtual environment...${NC}"

    VENV_PATH="/home/${CURRENT_USER}/controller_venv"

    # Create venv as the actual user
    sudo -u $CURRENT_USER python3 -m venv "${VENV_PATH}"
    check_status "Creating virtual environment" "PYTHON_VENV"

    echo -e "${GREEN}[INFO] Installing Python dependencies...${NC}"
    # Controller deps live in requirements-controller.txt (single source of
    # truth, also used by owl_update.sh --profile controller) — do not
    # pip-install individual packages here.
    local REPO_ROOT
    REPO_ROOT=$(realpath "${SCRIPT_DIR}/../..")
    sudo -u $CURRENT_USER bash -c "source ${VENV_PATH}/bin/activate && pip install --upgrade pip && pip install -r '${REPO_ROOT}/requirements-controller.txt'"
    check_status "Installing Python dependencies" "PYTHON_VENV"
}

# Step 2b: AI agent dependencies — now installed unconditionally via
# requirements-controller.txt (httpx). This step is informational only.
install_agent_dependencies() {
  echo ""
  echo -e "${GREEN}[INFO] AI Agent${NC}"
  echo -e "  The dashboard chat assistant is installed by default."
  echo -e "  It activates once an Anthropic or OpenAI API key is entered"
  echo -e "  in the dashboard's agent tab."
  echo ""
  STATUS_AGENT_DEPS="${TICK}"
}

# Step 3: Configure hostname
configure_hostname() {
    echo -e "${GREEN}[INFO] Setting hostname to ${HOSTNAME}...${NC}"
    hostnamectl set-hostname "${HOSTNAME}"

    # Update hosts file
    sed -i "/${HOSTNAME}/d" /etc/hosts
    echo "127.0.0.1 ${HOSTNAME}" >> /etc/hosts
    echo "127.0.1.1 ${HOSTNAME}" >> /etc/hosts

    check_status "Hostname configuration" "HOSTNAME"
}

# Step 4: Configure MQTT broker
configure_mqtt_broker() {
    echo -e "${GREEN}[INFO] Configuring MQTT broker...${NC}"

    # A rig that asks its OWLs for a login keeps doing so after a re-run:
    # owl-broker-login wrote that file ([MQTT] require_login in CONTROLLER.ini)
    if grep -q '^allow_anonymous false' /etc/mosquitto/conf.d/owl_controller.conf 2>/dev/null; then
        echo -e "${GREEN}[INFO] This rig asks OWLs for a login: broker settings kept${NC}"
    else
        # Create MQTT configuration
        tee /etc/mosquitto/conf.d/owl_controller.conf > /dev/null <<EOF
# OWL Controller MQTT Configuration
# Extends the main mosquitto.conf settings

# Open to the rig network. [MQTT] require_login = True in CONTROLLER.ini makes
# every OWL log in instead (see the networked controller docs).
allow_anonymous true

# Listen on all interfaces so network clients can connect
listener 1883 0.0.0.0
EOF
    fi

    # Ensure log directory exists
    mkdir -p /var/log/mosquitto
    chown mosquitto:mosquitto /var/log/mosquitto

    check_status "MQTT broker configuration" "MQTT_BROKER"
}

# Step 5: Generate SSL certificate
generate_ssl_certificate() {
    echo -e "${GREEN}[INFO] Generating SSL certificate...${NC}"

    mkdir -p /etc/ssl/private /etc/ssl/certs

    openssl req -x509 -nodes -days 3650 \
        -newkey rsa:4096 \
        -keyout /etc/ssl/private/owl-controller.key \
        -out /etc/ssl/certs/owl-controller.crt \
        -subj "/CN=${HOSTNAME}.local/C=US/ST=State/L=City/O=OWL/OU=Controller" \
        2>/dev/null

    chmod 600 /etc/ssl/private/owl-controller.key
    chmod 644 /etc/ssl/certs/owl-controller.crt

    check_status "SSL certificate generation" "SSL_CERT"
}

# Step 6: Configure Nginx
configure_nginx() {
    echo -e "${GREEN}[INFO] Configuring Nginx web server...${NC}"

    # Disable default site
    rm -f /etc/nginx/sites-enabled/default

    # Create OWL controller configuration with MJPEG streaming support
    tee /etc/nginx/sites-available/owl-controller > /dev/null <<EOF
# HTTP server - redirect to HTTPS
server {
    listen 80;
    listen ${STATIC_IP}:80;
    server_name ${HOSTNAME}.local ${STATIC_IP} _;
    return 301 https://\$host\$request_uri;
}

# HTTPS server with MJPEG streaming support
server {
    listen 443 ssl;
    listen ${STATIC_IP}:443 ssl;
    server_name ${HOSTNAME}.local ${STATIC_IP} _;

    ssl_certificate     /etc/ssl/certs/owl-controller.crt;
    ssl_certificate_key /etc/ssl/private/owl-controller.key;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_ciphers         HIGH:!aNULL:!MD5;

    # Allow large model uploads (up to 250MB)
    client_max_body_size 250m;

    # OWL Controller Dashboard (Port 8000)
    location / {
        proxy_pass         http://127.0.0.1:8000;
        proxy_set_header   Host \$host;
        proxy_set_header   X-Real-IP \$remote_addr;
        proxy_set_header   X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto \$scheme;
        proxy_read_timeout 300s;
        proxy_connect_timeout 75s;
        proxy_http_version 1.1;
        proxy_set_header   Upgrade \$http_upgrade;
        proxy_set_header   Connection "upgrade";
    }

    # Proxy for MJPEG video streams from OWL units (Port 8001)
    location /video_feed {
        proxy_pass http://127.0.0.1:8001/stream.mjpg;
        proxy_set_header Host \$host;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 300s;
        chunked_transfer_encoding off;
    }

    # Support for multiple OWL video feeds (if needed)
    location ~ ^/video_feed/(.+)$ {
        proxy_pass http://127.0.0.1:8001/stream.mjpg?\$1;
        proxy_set_header Host \$host;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 300s;
        chunked_transfer_encoding off;
    }

    # MQTT status endpoint for debugging
    location /mqtt-status {
        return 200 "<html><body><h1>MQTT Status</h1><p>MQTT Broker: ${STATIC_IP}:1883</p><p>Status: Running</p></body></html>";
        add_header Content-Type text/html;
    }
}
EOF

    # Enable the site
    ln -sf /etc/nginx/sites-available/owl-controller /etc/nginx/sites-enabled/

    # Test nginx configuration
    nginx -t 2>/dev/null
    check_status "Nginx configuration" "NGINX_CONFIG"
}

# Step 7: Configure Avahi (mDNS)
configure_avahi() {
    echo -e "${GREEN}[INFO] Configuring Avahi for .local domain...${NC}"

    sudo mkdir -p /etc/avahi/services
    sudo tee /etc/avahi/services/owl-controller.service > /dev/null <<EOF
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
    <name replace-wildcards="yes">OWL Controller (${HOSTNAME})</name>
    <service>
        <type>_http._tcp</type>
        <port>80</port>
    </service>
    <service>
        <type>_https._tcp</type>
        <port>443</port>
    </service>
    <service>
        <type>_mqtt._tcp</type>
        <port>1883</port>
    </service>
</service-group>
EOF

    systemctl restart avahi-daemon
    check_status "Avahi service configuration" "AVAHI_CONFIG"
}


# Step 8: Configure UFW firewall
configure_firewall() {
    echo -e "${GREEN}[INFO] Configuring UFW firewall...${NC}"

    ufw --force reset > /dev/null 2>&1
    ufw default deny incoming > /dev/null 2>&1
    ufw default allow outgoing > /dev/null 2>&1
    ufw allow 22/tcp comment 'SSH' > /dev/null 2>&1
    ufw allow 80/tcp comment 'HTTP' > /dev/null 2>&1
    ufw allow 443/tcp comment 'HTTPS' > /dev/null 2>&1
    ufw allow 1883/tcp comment 'MQTT' > /dev/null 2>&1
    # 8500 (GPS NMEA over TCP) is opened by run_ce_hardening, and only when
    # the GPS source chosen above is tcp.
    ufw allow 5353/udp comment 'mDNS' > /dev/null 2>&1

    ufw allow 'Nginx Full'

    check_status "Firewall configuration" "UFW_CONFIG"
}

# Step 9: Create systemd service for dashboard
create_dashboard_service() {
    echo -e "${GREEN}[INFO] Creating systemd service for OWL Controller Dashboard...${NC}"

    VENV_PATH="/home/${CURRENT_USER}/controller_venv"

    tee /etc/systemd/system/owl-controller.service > /dev/null <<EOF
[Unit]
Description=OWL Central Controller Dashboard
After=network-online.target mosquitto.service NetworkManager-wait-online.service
Wants=network-online.target NetworkManager-wait-online.service
Requires=mosquitto.service

[Service]
Type=simple
User=${CURRENT_USER}
Group=$(id -g -n ${CURRENT_USER})
WorkingDirectory=${SCRIPT_DIR}
Environment="PATH=${VENV_PATH}/bin:/usr/local/bin:/usr/bin:/bin"
Environment="PYTHONUNBUFFERED=1"
# Set to 1 to allow full dashboard access from any device on the network (iPad, laptop, etc.)
# Set to 0 or remove to restrict full control to localhost/kiosk only (other devices get /demo)
Environment="DASHBOARD_OPEN=1"
ExecStart=${VENV_PATH}/bin/gunicorn --bind 127.0.0.1:8000 --workers 1 --threads 8 --timeout 300 networked:app
Restart=always
RestartSec=5
KillMode=mixed
KillSignal=SIGINT
TimeoutStopSec=10

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    check_status "Dashboard service configuration" "DASHBOARD_SERVICE"
}

# Step 10: Configure kiosk mode
configure_kiosk_mode() {
    if [[ ! "$KIOSK_MODE" =~ ^[Yy]$ ]]; then
        echo -e "${ORANGE}[INFO] Skipping kiosk mode setup.${NC}"
        STATUS_KIOSK_MODE="SKIPPED"
        return 0
    fi

    echo -e "${GREEN}[INFO] Setting up kiosk mode (labwc, Raspberry Pi way)...${NC}"

    # create labwc autostart directory for the actual user
    sudo -u "$CURRENT_USER" mkdir -p /home/"$CURRENT_USER"/.config/labwc

    tee /home/"$CURRENT_USER"/.config/labwc/autostart > /dev/null <<'EOF'
# Wait for owl-controller (gunicorn) to actually serve a 2xx — not nginx's
# 502 Bad Gateway while gunicorn is still importing. Without -f, curl
# exits 0 on any HTTP response (including 502) and the kiosk loads an
# unstyled error page. With -f we only break out once the backend is up.
for _ in $(seq 1 90); do
    if systemctl is-active --quiet owl-controller \
       && curl -sfk --max-time 3 https://localhost/ > /dev/null 2>&1; then
        break
    fi
    sleep 2
done

# Fresh profile every boot prevents a cached copy of old JS/CSS surviving a
# software update. Without this, `git pull` + service restart would leave
# Chromium serving the previous bundle from disk cache — half the UI loads,
# tabs stop responding, etc. --incognito guarantees no disk persistence.
chromium https://localhost/ \
  --kiosk \
  --incognito \
  --noerrdialogs \
  --disable-infobars \
  --no-first-run \
  --enable-features=OverlayScrollbar \
  --start-maximized \
  --ignore-certificate-errors &
EOF

    # make sure the user owns it
    chown -R "$CURRENT_USER":"$(id -g -n "$CURRENT_USER")" /home/"$CURRENT_USER"/.config/labwc

    # we NO LONGER touch /etc/lightdm/lightdm.conf
    # because we're using the default Pi desktop session (labwc), not openbox

    check_status "Kiosk mode configuration" "KIOSK_MODE"
}

# Step 12b: Rotate the Raspberry Pi Touch Display 2 (DSI panel) for labwc/Wayland.
#
# IMPORTANT: on Raspberry Pi OS (Trixie and Bookworm) the labwc/wlroots compositor IGNORES the
# config.txt panel rotation (dtoverlay rotation= / display_rotate) for the
# DESKTOP — that only rotates the boot logo/console, so the kiosk stays portrait
# even with rotation=90. The desktop is rotated instead with `wlr-randr
# --transform` from the labwc autostart (it runs inside the Wayland session).
# wlroots on the Pi does NOT carry the touch digitizer with that transform, so
# touch is realigned separately with a libinput calibration matrix installed as
# a udev rule. (Rotating via the Screen Configuration GUI saves a kanshi
# transform that rotates pixels but not touch — and can crash labwc — so we
# clear it.) Only the Touch Display 2 needs any of this; EDATEC/HDMI are native.
configure_display_rotation() {
    if [[ "$DSI_TOUCH2" != "yes" ]]; then
        return 0
    fi

    # Orientation -> wlr-randr transform + matching libinput touch matrix.
    # The matrix is the standard 90/180/270 rotation. If a landscape picture is
    # correct but touch is mirrored/inverted, pick the other landscape option
    # (it flips both the transform and the matrix together).
    local WLR_TRANSFORM="normal"
    local TOUCH_MATRIX=""     # empty = identity (no udev rule needed)
    case "$DISPLAY_ORIENTATION" in
        landscape)          WLR_TRANSFORM="90";     TOUCH_MATRIX="0 -1 1 1 0 0" ;;
        landscape-inverted) WLR_TRANSFORM="270";    TOUCH_MATRIX="0 1 0 -1 0 1" ;;
        portrait-inverted)  WLR_TRANSFORM="180";    TOUCH_MATRIX="-1 0 1 0 -1 1" ;;
        portrait)           WLR_TRANSFORM="normal"; TOUCH_MATRIX="" ;;
    esac

    echo -e "${GREEN}[INFO] Configuring Touch Display 2 for ${DISPLAY_ORIENTATION} (wlr-randr transform=${WLR_TRANSFORM})...${NC}"

    # 1) Neutralise any panel/console rotation so it can't fight the compositor
    #    transform or leave the boot logo rotated the opposite way.
    local BOOT_DIR="/boot/firmware"
    [ -f "${BOOT_DIR}/config.txt" ] || BOOT_DIR="/boot"
    local CONFIG_TXT="${BOOT_DIR}/config.txt"
    local CMDLINE_TXT="${BOOT_DIR}/cmdline.txt"
    if [ -f "$CONFIG_TXT" ] && grep -q '^[[:space:]]*dtoverlay=vc4-kms-dsi-ili9881-7inch' "$CONFIG_TXT"; then
        cp "$CONFIG_TXT" "${CONFIG_TXT}.owl.bak.$(date +%s)" 2>/dev/null || true
        # drop any ,rotation=NN param from the overlay line (keep the overlay)
        sed -i 's/\(dtoverlay=vc4-kms-dsi-ili9881-7inch\)[^[:space:]]*/\1/' "$CONFIG_TXT"
    fi
    if [ -f "$CMDLINE_TXT" ]; then
        cp "$CMDLINE_TXT" "${CMDLINE_TXT}.owl.bak.$(date +%s)" 2>/dev/null || true
        sed -i 's/[[:space:]]*video=DSI-[0-9]:[^ ]*//g' "$CMDLINE_TXT"
    fi

    # 2) Clear any saved GUI rotation (kanshi) — it overrides the autostart
    #    transform on login and rotates pixels without touch.
    local KANSHI_CFG="/home/${CURRENT_USER}/.config/kanshi/config"
    if [ -f "$KANSHI_CFG" ]; then
        cp "$KANSHI_CFG" "${KANSHI_CFG}.owl.bak.$(date +%s)" 2>/dev/null || true
        rm -f "$KANSHI_CFG"
        echo -e "${GREEN}[INFO]   Cleared saved Screen Configuration transform (~/.config/kanshi/config)${NC}"
    fi

    # 3) Rotate the labwc desktop from the kiosk autostart (runs in the Wayland
    #    session — same on Bookworm and Trixie, both labwc/wlroots). The DSI
    #    output is DSI-0 on some images and DSI-1 on others, so detect it at
    #    runtime rather than hard-coding.
    local AUTOSTART="/home/${CURRENT_USER}/.config/labwc/autostart"
    if [ -f "$AUTOSTART" ]; then
        # drop any previous OWL-managed rotation block
        sed -i '/# OWL-ROTATE-START/,/# OWL-ROTATE-END/d' "$AUTOSTART"
        if [[ "$WLR_TRANSFORM" != "normal" ]]; then
            local _AS_TMP="${AUTOSTART}.owltmp"
            cat > "$_AS_TMP" <<EOF
# OWL-ROTATE-START — rotate Touch Display 2 to ${DISPLAY_ORIENTATION} (managed by setup)
_owl_dsi=\$(wlr-randr 2>/dev/null | grep -oE '^DSI-[0-9]+' | head -n1)
[ -n "\$_owl_dsi" ] && wlr-randr --output "\$_owl_dsi" --transform ${WLR_TRANSFORM}
# OWL-ROTATE-END
EOF
            cat "$AUTOSTART" >> "$_AS_TMP"
            mv "$_AS_TMP" "$AUTOSTART"
        fi
        chown "$CURRENT_USER":"$(id -g -n "$CURRENT_USER")" "$AUTOSTART" 2>/dev/null || true
    else
        echo -e "${ORANGE}[WARNING] Kiosk autostart not found — desktop rotation not applied.${NC}"
    fi

    # 4) Realign touch to the rotated output with a libinput calibration matrix.
    local TOUCH_RULE="/etc/udev/rules.d/99-owl-touch-rotate.rules"
    if [ -n "$TOUCH_MATRIX" ]; then
        cat > "$TOUCH_RULE" <<EOF
# Managed by OWL in-cab_controller_setup.sh — realign Touch Display 2 touch
# input to the ${DISPLAY_ORIENTATION} wlr-randr transform. wlroots on the Pi
# does not rotate touch with the output, so this matrix does it. Reboot to apply.
ACTION=="add|change", KERNEL=="event*", ENV{ID_INPUT_TOUCHSCREEN}=="1", ENV{LIBINPUT_CALIBRATION_MATRIX}="${TOUCH_MATRIX}"
EOF
    else
        rm -f "$TOUCH_RULE"
    fi

    echo -e "${TICK} Touch Display 2 set to ${DISPLAY_ORIENTATION}"
    echo -e "${GREEN}[INFO]   Display: wlr-randr --transform ${WLR_TRANSFORM} on the DSI output (labwc autostart)${NC}"
    if [ -n "$TOUCH_MATRIX" ]; then
        echo -e "${GREEN}[INFO]   Touch:   libinput matrix '${TOUCH_MATRIX}' (${TOUCH_RULE})${NC}"
    fi
    echo -e "${GREEN}[INFO]   Both take effect after reboot.${NC}"
    STATUS_DISPLAY_ROTATION="${TICK}"
}


# Step 11: Configure network with NetworkManager (WiFi or Ethernet)
configure_network() {
    if [[ "$NET_INTERFACE" == "wifi" ]]; then
        echo -e "${GREEN}[INFO] Configuring WiFi connection: ${WIFI_SSID}...${NC}"

        # Delete any existing connection with the same name
        nmcli con delete "${WIFI_SSID}" 2>/dev/null || true

        # Add new WiFi connection
        nmcli con add type wifi con-name "${WIFI_SSID}" ifname wlan0 ssid "${WIFI_SSID}"

        # Configure WiFi security
        nmcli con modify "${WIFI_SSID}" wifi-sec.key-mgmt wpa-psk
        nmcli con modify "${WIFI_SSID}" wifi-sec.psk "${WIFI_PASSWORD}"

        # Configure static IP
        nmcli con modify "${WIFI_SSID}" ipv4.addresses ${STATIC_IP}/24
        nmcli con modify "${WIFI_SSID}" ipv4.gateway ${GATEWAY_IP}
        nmcli con modify "${WIFI_SSID}" ipv4.dns "8.8.8.8 8.8.4.4"
        nmcli con modify "${WIFI_SSID}" ipv4.method manual

        # Set as default connection
        nmcli con modify "${WIFI_SSID}" connection.autoconnect yes
        nmcli con modify "${WIFI_SSID}" connection.autoconnect-priority 100

        nmcli con up "${WIFI_SSID}" || true
        check_status "WiFi configuration" "WIFI_CONNECT"
    else
        echo -e "${GREEN}[INFO] Configuring Ethernet (eth0) with static IP ${STATIC_IP}...${NC}"

        local CON_NAME="owl-controller-ethernet"

        # Delete any existing OWL controller ethernet connection
        nmcli con delete "${CON_NAME}" 2>/dev/null || true

        # Add new ethernet connection
        nmcli con add type ethernet con-name "${CON_NAME}" ifname eth0

        # Configure static IP
        nmcli con modify "${CON_NAME}" ipv4.addresses ${STATIC_IP}/24
        nmcli con modify "${CON_NAME}" ipv4.gateway ${GATEWAY_IP}
        nmcli con modify "${CON_NAME}" ipv4.dns "8.8.8.8 8.8.4.4"
        nmcli con modify "${CON_NAME}" ipv4.method manual

        # Set as default connection
        nmcli con modify "${CON_NAME}" connection.autoconnect yes
        nmcli con modify "${CON_NAME}" connection.autoconnect-priority 100

        nmcli con up "${CON_NAME}" || true
        check_status "Ethernet configuration" "WIFI_CONNECT"
    fi

    # Wired Ethernet keeps a profile that connects by itself in Wi-Fi mode
    # too: it is the way into the controller when Wi-Fi is not.
    bash "${SCRIPT_DIR}/../../tools/ensure_wired.sh" || \
        echo -e "${ORANGE}[WARNING] Wired Ethernet has no working profile (bash tools/ensure_wired.sh)${NC}"
}

# Step 11b: Configure sudoers for passwordless shutdown/reboot/apt
configure_sudoers() {
    echo -e "${GREEN}[INFO] Configuring sudoers for dashboard system commands...${NC}"

    local SUDOERS_FILE="/etc/sudoers.d/owl-controller"
    local SUDOERS_TMP="/tmp/owl-controller-sudoers.tmp"
    local SHUTDOWN_BIN REBOOT_BIN APT_BIN SYSTEMCTL_BIN SYSTEMD_RUN_BIN REPO_ROOT
    SHUTDOWN_BIN="$(command -v shutdown 2>/dev/null || echo /usr/sbin/shutdown)"
    REBOOT_BIN="$(command -v reboot 2>/dev/null || echo /usr/sbin/reboot)"
    APT_BIN="$(command -v apt 2>/dev/null || echo /usr/bin/apt)"
    SYSTEMCTL_BIN="$(command -v systemctl 2>/dev/null || echo /usr/bin/systemctl)"
    SYSTEMD_RUN_BIN="$(command -v systemd-run 2>/dev/null || echo /usr/bin/systemd-run)"
    REPO_ROOT="$(realpath "${SCRIPT_DIR}/../..")"

    # SECURITY: the systemd-run command must be LITERAL up to the script's
    # own arguments — a wildcard before --uid would allow uid smuggling.
    cat > "$SUDOERS_TMP" <<EOF
# OWL Controller — allow dashboard to shut down, reboot, reinstall firmware,
# restart its own service, and launch the software updater (fleet updates).
# Managed by in-cab_controller_setup.sh — do not edit manually
${CURRENT_USER} ALL=(ALL) NOPASSWD: ${SHUTDOWN_BIN} now
${CURRENT_USER} ALL=(ALL) NOPASSWD: ${REBOOT_BIN}
${CURRENT_USER} ALL=(ALL) NOPASSWD: ${APT_BIN} reinstall -y ed-hmi3010-101c-firmware
${CURRENT_USER} ALL=(ALL) NOPASSWD: ${SYSTEMCTL_BIN} restart owl-controller.service
${CURRENT_USER} ALL=(ALL) NOPASSWD: ${SYSTEMD_RUN_BIN} --unit=owl-update --collect --property=RuntimeMaxSec=1800 --uid=${CURRENT_USER} --gid=${CURRENT_USER} /bin/bash ${REPO_ROOT}/owl_update.sh *
EOF

    # Validate before installing
    if visudo -c -f "$SUDOERS_TMP" > /dev/null 2>&1; then
        cp "$SUDOERS_TMP" "$SUDOERS_FILE"
        chmod 0440 "$SUDOERS_FILE"
        rm -f "$SUDOERS_TMP"
        echo -e "${TICK} Sudoers configured for ${CURRENT_USER} (shutdown, reboot, apt reinstall)"
    else
        echo -e "${CROSS} Sudoers validation failed — skipping"
        rm -f "$SUDOERS_TMP"
        return 1
    fi
}

# Step 12: Start and enable services
start_services() {
    echo -e "${GREEN}[INFO] Starting and enabling services...${NC}"

    # Enable services
    systemctl enable mosquitto nginx avahi-daemon owl-controller

    # Start/restart services
    systemctl restart mosquitto
    sleep 2
    systemctl restart nginx
    systemctl restart avahi-daemon

    # Enable firewall
    ufw --force enable > /dev/null 2>&1

    # Start dashboard service
    systemctl start owl-controller
    sleep 3

    # Check if dashboard service started successfully
    if systemctl is-active --quiet owl-controller; then
        echo -e "${TICK} OWL Controller dashboard service started successfully"
        check_status "Starting services" "SERVICES"
    else
        echo -e "${CROSS} OWL Controller dashboard service failed to start"
        echo -e "${ORANGE}[INFO] Checking service logs...${NC}"
        systemctl status owl-controller --no-pager -l
        check_status "Starting services" "SERVICES"
    fi
}

# Step 14b: security settings that need root (tools/ce_hardening_setup.sh).
# After start_services, which enables the firewall configure_firewall reset,
# and after CONTROLLER.ini exists: the script reads [GPS] source from it and
# opens port 8500 only for source = tcp. Re-run it after changing the source:
#   sudo bash ~/owl/tools/ce_hardening_setup.sh
run_ce_hardening() {
    echo -e "${GREEN}[INFO] Applying security settings...${NC}"
    local repo
    repo="$(realpath "${SCRIPT_DIR}/../..")"
    OWL_USER="${CURRENT_USER}" OWL_REPO_DIR="${repo}" \
        bash "${repo}/tools/ce_hardening_setup.sh" --controller
    check_status "Security settings (tools/ce_hardening_setup.sh)" "CE_HARDENING"
}

# Step 13: Create CONTROLLER.ini for networked.py
create_controller_ini() {
    echo -e "${GREEN}[INFO] Creating CONTROLLER.ini for the networked dashboard...${NC}"

    local CONFIG_DIR="${SCRIPT_DIR}/../../config"
    local CTRL_INI="${CONFIG_DIR}/CONTROLLER.ini"

    if [ ! -d "$CONFIG_DIR" ]; then
        echo -e "${ORANGE}[WARNING] Config directory not found at ${CONFIG_DIR}, skipping${NC}"
        check_status "CONTROLLER.ini creation" "CONTROLLER_INI"
        return 1
    fi

    # Re-running setup (for example to switch the dashboard) must not unpair
    # the rig from Noktura or reset the collect screen's settings: the bridge
    # config in /etc/mosquitto survives a re-run, so keep [Cloud] and
    # [Collect] verbatim (same rule as controller/shared/setup.sh).
    PRESERVED_SECTIONS=""
    # The rig's broker login survives a re-run too: whether OWLs must log in,
    # and the controller's own password (the broker already knows it).
    local REQUIRE_LOGIN="False" BROKER_PASSWORD_LINE="" kept
    if [[ -f "$CTRL_INI" ]]; then
        kept=$(awk '/^\[/ { in_mqtt = ($0 == "[MQTT]") }
                    in_mqtt && /^require_login[ \t]*=/ { sub(/^[^=]*=[ \t]*/, ""); print; exit }' "$CTRL_INI")
        [[ "${kept,,}" =~ ^(true|yes|on|1)$ ]] && REQUIRE_LOGIN="True"
        BROKER_PASSWORD_LINE=$(awk '/^\[/ { in_mqtt = ($0 == "[MQTT]") }
                    in_mqtt && /^broker_password[ \t]*=[ \t]*[a-f0-9]+[ \t]*$/ { print; exit }' "$CTRL_INI")
    fi
    if [[ -f "$CTRL_INI" ]]; then
        PRESERVED_SECTIONS=$(awk '
            /^\[/ { keep = ($0 == "[Cloud]" || $0 == "[Collect]" || $0 == "[Agent]" || $0 == "[Actuation]") }
            keep { print }
        ' "$CTRL_INI")
    fi

    cat > "$CTRL_INI" <<EOF
[MQTT]
enable = True
broker_ip = localhost
broker_port = 1883
device_id = auto
# True: this rig's broker refuses an OWL that does not log in. Each OWL gets
# its login when it joins the rig with the OWL app. Leave False until every
# OWL on the rig has one. After changing: sudo bash ~/owl/tools/ce_hardening_setup.sh --controller
require_login = ${REQUIRE_LOGIN}
${BROKER_PASSWORD_LINE}

[WebDashboard]
port = 8000
# Screen the kiosk opens: full (detection + config) or collect (data
# collection only, detection held off). Both stay reachable at /full and
# /collect. Restart owl-controller after changing.
ui = ${DASHBOARD_UI}

[Network]
mode = networked
static_ip = ${STATIC_IP}
controller_ip = localhost

[GPS]
# GPS data source (none / serial / tcp / gpsd)
source = ${GPS_SOURCE}
# Serial GPS settings (only when source = serial or gpsd)
port = ${GPS_SERIAL_DEV}
baudrate = ${GPS_SERIAL_BAUD}

# TCP listener (only when source = tcp).
# The 'enable' key is a deprecated back-compat alias for source=tcp.
enable = False
nmea_port = 8500
boom_width = ${GPS_BOOM_WIDTH}
track_save_directory = tracks
EOF

    # The output distance and timing set on the dashboard or in the app are kept.
    # offset_cm is left out: the OWL asks for it until somebody measures it.
    if ! grep -q '^\[Actuation\]' <<< "$PRESERVED_SECTIONS"; then
        cat >> "$CTRL_INI" <<'EOF'

[Actuation]
# Relay timing, used when there is no GPS speed
actuation_duration = 0.15
delay = 0.0
# Speed-adaptive actuation. offset_cm (camera to outputs) is not set yet
actuation_length_cm = 10
speed_avg_window = 2.0
EOF
    fi

    if [[ -n "$PRESERVED_SECTIONS" ]]; then
        printf '\n%s\n' "$PRESERVED_SECTIONS" >> "$CTRL_INI"
        echo -e "${GREEN}[INFO]   Kept existing [Cloud] / [Collect] settings${NC}"
    fi

    chown "${CURRENT_USER}:${CURRENT_USER}" "$CTRL_INI"
    # It holds the controller's broker password: owner and group only
    chmod 640 "$CTRL_INI"

    echo -e "${TICK} CONTROLLER.ini written to ${CTRL_INI}"
    echo -e "${GREEN}[INFO]   Dashboard: ${DASHBOARD_UI}${NC}"
    echo -e "${GREEN}[INFO]   MQTT: broker=localhost:1883 (this controller IS the broker)${NC}"
    echo -e "${GREEN}[INFO]   Network: mode=networked, static_ip=${STATIC_IP}${NC}"
    case "$GPS_SOURCE" in
        none)   echo -e "${GREEN}[INFO]   GPS: disabled — re-run setup, or edit CONTROLLER.ini (for source = tcp also run: sudo bash ~/owl/tools/ce_hardening_setup.sh)${NC}" ;;
        serial) echo -e "${GREEN}[INFO]   GPS: USB serial on ${GPS_SERIAL_DEV} @ ${GPS_SERIAL_BAUD}${NC}" ;;
        tcp)    echo -e "${GREEN}[INFO]   GPS: Teltonika TCP on port 8500${NC}" ;;
        gpsd)   echo -e "${GREEN}[INFO]   GPS: gpsd daemon reading ${GPS_SERIAL_DEV}${NC}" ;;
    esac
    check_status "CONTROLLER.ini creation" "CONTROLLER_INI"
}

# Step 11c-pre: Grant serial device access to the service user
# Required for GPS_SOURCE=serial (pyserial opens /dev/ttyACM* or /dev/ttyUSB*)
# and GPS_SOURCE=gpsd (gpsd itself runs as root, but the user may want to
# run gpsmon/cgps interactively without sudo).
grant_serial_access() {
    if [[ "$GPS_SOURCE" != "serial" && "$GPS_SOURCE" != "gpsd" ]]; then
        return 0
    fi

    if id -nG "$CURRENT_USER" | tr ' ' '\n' | grep -qx dialout; then
        echo -e "${TICK} ${CURRENT_USER} is already in the dialout group"
        return 0
    fi

    echo -e "${GREEN}[INFO] Adding ${CURRENT_USER} to the dialout group for serial GPS access...${NC}"
    if usermod -aG dialout "$CURRENT_USER"; then
        echo -e "${TICK} ${CURRENT_USER} added to dialout"
        echo -e "${ORANGE}[INFO] Group membership takes effect after reboot.${NC}"
    else
        echo -e "${CROSS} Failed to add ${CURRENT_USER} to dialout — serial GPS may fail with PermissionError"
    fi
}

# Step 11c: Install and configure gpsd (only when source = gpsd)
configure_gpsd() {
    if [[ "$GPS_INSTALL_GPSD" != "yes" ]]; then
        return 0
    fi
    echo -e "${GREEN}[INFO] Installing gpsd (selected as GPS source)...${NC}"
    apt-get install -y gpsd gpsd-clients
    if [ $? -ne 0 ]; then
        echo -e "${CROSS} gpsd install failed; GPS will not work until this is resolved"
        return 1
    fi

    # Seed /etc/default/gpsd with the chosen device so the daemon auto-starts
    local GPSD_DEFAULT="/etc/default/gpsd"
    if [ -f "$GPSD_DEFAULT" ]; then
        cp "$GPSD_DEFAULT" "${GPSD_DEFAULT}.bak.$(date +%s)" 2>/dev/null || true
    fi
    tee "$GPSD_DEFAULT" > /dev/null <<EOF
# Managed by OWL in-cab_controller_setup.sh
START_DAEMON="true"
GPSD_OPTIONS="-n"
DEVICES="${GPS_SERIAL_DEV}"
USBAUTO="false"
EOF

    systemctl enable --now gpsd.socket gpsd 2>/dev/null || systemctl enable --now gpsd
    echo -e "${TICK} gpsd configured for ${GPS_SERIAL_DEV}"
}

# Step 14: Create configuration summary file
create_config_summary() {
    echo -e "${GREEN}[INFO] Creating configuration summary...${NC}"

    local CONN_SUMMARY
    if [[ "$NET_INTERFACE" == "wifi" ]]; then
        CONN_SUMMARY="WiFi (SSID: ${WIFI_SSID}, Password: [HIDDEN])"
    else
        CONN_SUMMARY="Ethernet (eth0)"
    fi

    tee /opt/owl-controller-config.txt > /dev/null <<EOF
OWL Controller Configuration
============================
Hostname: ${HOSTNAME}
Static IP: ${STATIC_IP}
Gateway: ${GATEWAY_IP}
Connection: ${CONN_SUMMARY}
Kiosk Mode: ${KIOSK_MODE}
Display: ${DISPLAY_TYPE} (${SCREEN_WIDTH}x${SCREEN_HEIGHT}, ${DISPLAY_ORIENTATION})

Access URLs:
- Dashboard: https://${HOSTNAME}.local/ or https://${STATIC_IP}/ (kiosk only)
- Demo page: https://${STATIC_IP}/demo (any device on network)
- MQTT Broker: ${STATIC_IP}:1883

Service Configuration:
- MQTT Config: /etc/mosquitto/conf.d/owl_controller.conf
- MQTT Log: /var/log/mosquitto/mosquitto.log
- Nginx Config: /etc/nginx/sites-available/owl-controller
- SSL Certificate: /etc/ssl/certs/owl-controller.crt
- SSL Private Key: /etc/ssl/private/owl-controller.key
- Avahi Service: /etc/avahi/services/owl-controller.service
- Dashboard Service: /etc/systemd/system/owl-controller.service
- OWL Config: ${SCRIPT_DIR}/../../config/CONTROLLER.ini
- Python Venv: /home/${CURRENT_USER}/controller_venv

Testing Commands:
- mosquitto_pub -h localhost -t "test/message" -m "Hello World"
- mosquitto_sub -h localhost -t "owl/#"
- curl -k https://localhost/
- systemctl status owl-controller mosquitto nginx

OWL Configuration:
- Set network_mode to 'networked_owl' in OWL config
- Set controller_ip to '${STATIC_IP}'
- Set mqtt_broker to '${STATIC_IP}'

Generated: $(date)
EOF

    chmod 644 /opt/owl-controller-config.txt
}

# Step 14: Final validation
final_validation() {
    echo -e "\n${GREEN}[INFO] Performing final system validation...${NC}"

    # Test MQTT broker
    test_mqtt_broker
    final_mqtt_validation

    # Test dashboard service
    echo -e "${GREEN}[INFO] Testing dashboard service...${NC}"
    if curl -k -s https://localhost/ > /dev/null 2>&1; then
        echo -e "${TICK} Dashboard service is responding"
    else
        echo -e "${ORANGE}[WARNING] Dashboard service may not be ready yet${NC}"
    fi

    # Test network connectivity if connected
    echo -e "${GREEN}[INFO] Testing network connectivity...${NC}"
    local CON_NAME IFACE
    if [[ "$NET_INTERFACE" == "wifi" ]]; then
        CON_NAME="${WIFI_SSID}"
        IFACE="wlan0"
    else
        CON_NAME="owl-controller-ethernet"
        IFACE="eth0"
    fi

    nmcli con show --active | grep -F "${CON_NAME}" > /dev/null 2>&1
    if [ $? -eq 0 ]; then
        echo -e "${TICK} Connected via ${CON_NAME}"

        # Check if we have the static IP
        ip addr show "${IFACE}" | grep "${STATIC_IP}" > /dev/null 2>&1
        if [ $? -eq 0 ]; then
            echo -e "${TICK} Static IP ${STATIC_IP} configured"
            STATUS_STATIC_IP="${TICK}"
        else
            echo -e "${ORANGE}[WARNING] Static IP may not be set yet${NC}"
            STATUS_STATIC_IP="${ORANGE}[WARN]${NC}"
        fi
    else
        echo -e "${ORANGE}[INFO] ${NET_INTERFACE} connection will be activated on next boot${NC}"
    fi
}

# Step 11d: root-owned helper behind "Connect to Noktura" on the collect
# screen (POST /api/collect/cloud/provision). Same helper and sudoers rule the
# OWLs get, installed by controller/setup/install_firstboot.sh --cloud-helper.
install_cloud_helper() {
    local installer
    installer="$(realpath "${SCRIPT_DIR}/../..")/controller/setup/install_firstboot.sh"
    if [[ ! -f "$installer" ]]; then
        echo -e "${ORANGE}[WARNING] ${installer} not found; Connect to Noktura will not work${NC}"
        STATUS_CLOUD_HELPER="${CROSS}"
        return
    fi
    if bash "$installer" --cloud-helper; then
        echo -e "${TICK} Noktura cloud helper installed"
        STATUS_CLOUD_HELPER="${TICK}"
    else
        echo -e "${ORANGE}[WARNING] Cloud helper install failed; connect to Noktura by running owl_cloud_provision.sh by hand${NC}"
        STATUS_CLOUD_HELPER="${CROSS}"
    fi
}

# Main execution flow
main() {
    # Step 1: Collect user input
    collect_user_input

    # Step 2: Install system packages
    install_system_packages

    # Step 3: Setup Python environment
    setup_python_venv

    # Step 3b: AI agent dependencies (optional)
    install_agent_dependencies

    # Step 4: Configure hostname
    configure_hostname

    # Step 5: Configure MQTT broker
    configure_mqtt_broker

    # Step 6: Generate SSL certificate
    generate_ssl_certificate

    # Step 7: Configure Nginx
    configure_nginx

    # Step 8: Configure Avahi
    configure_avahi

    # Step 9: Configure firewall
    configure_firewall

    # Step 10: Create dashboard service
    create_dashboard_service

    # Step 11: Create CONTROLLER.ini
    create_controller_ini

    # Step 11b: Configure sudoers for dashboard
    configure_sudoers

    # Step 11c-pre: Grant dialout group for serial GPS access
    grant_serial_access

    # Step 11d: Noktura cloud helper (Connect to Noktura on the collect screen)
    install_cloud_helper

    # Step 11c: Configure gpsd (only when source = gpsd)
    configure_gpsd

    # Step 12: Configure kiosk mode
    configure_kiosk_mode

    # Step 12b: Rotate the DSI panel (Raspberry Pi Touch Display 2 only)
    configure_display_rotation

    # Step 13: Configure network
    configure_network

    # Step 14: Start services
    start_services

    # Step 14b: Security settings (port 8500 follows the GPS source)
    run_ce_hardening

    # Step 15: Create config summary
    create_config_summary

    # Step 16: Final validation
    final_validation

    # Final Summary
    echo -e "\n${GREEN}============================================${NC}"
    echo -e "${GREEN}[INFO] OWL Controller Setup Summary:${NC}"
    echo -e "${GREEN}============================================${NC}"
    echo -e "$STATUS_PACKAGES System Packages"
    echo -e "$STATUS_PYTHON_VENV Python Environment"
    echo -e "$STATUS_AGENT_DEPS AI Agent Dependencies"
    echo -e "$STATUS_CLOUD_HELPER Noktura Cloud Helper"
    echo -e "$STATUS_MQTT_BROKER MQTT Broker Configuration"
    echo -e "$STATUS_SSL_CERT SSL Certificate"
    echo -e "$STATUS_NGINX_CONFIG Nginx Configuration"
    echo -e "$STATUS_AVAHI_CONFIG Avahi (.local) Configuration"
    echo -e "$STATUS_UFW_CONFIG Firewall Configuration"
    echo -e "$STATUS_CE_HARDENING Security Settings"
    echo -e "$STATUS_DASHBOARD_SERVICE Dashboard Service"
    echo -e "$STATUS_CONTROLLER_INI CONTROLLER.ini"
    echo -e "$STATUS_SERVICES Service Management"

    if [[ "$STATUS_KIOSK_MODE" == "${TICK}" ]]; then
        echo -e "$STATUS_KIOSK_MODE Kiosk Mode Configuration"
    elif [[ "$STATUS_KIOSK_MODE" == "SKIPPED" ]]; then
        echo -e "${ORANGE}[SKIPPED]${NC} Kiosk Mode"
    fi

    if [[ -n "$STATUS_DISPLAY_ROTATION" ]]; then
        echo -e "$STATUS_DISPLAY_ROTATION Display Rotation (${DISPLAY_ORIENTATION})"
    fi

    if [[ "$NET_INTERFACE" == "wifi" ]]; then
        echo -e "$STATUS_WIFI_CONNECT WiFi Configuration"
    else
        echo -e "$STATUS_WIFI_CONNECT Ethernet Configuration"
    fi
    echo -e "$STATUS_STATIC_IP Static IP Configuration"

    echo -e "\n${GREEN}[INFO] Controller Access Information:${NC}"
    echo -e "======================================="
    echo -e "  Controller IP: ${STATIC_IP}"
    echo -e "  Dashboard URL: https://${HOSTNAME}.local/ or https://${STATIC_IP}/"
    echo -e "  Demo page:    https://${STATIC_IP}/demo  (public, read-only)"
    echo -e "  MQTT Broker: ${STATIC_IP}:1883"
    echo -e "  Hostname: ${HOSTNAME}"
    echo -e "  Configuration: /opt/owl-controller-config.txt"
    echo -e ""
    echo -e "  Note: Dashboard is restricted to the kiosk (localhost)."
    echo -e "  The /demo page is accessible from any device on the network."

    echo -e "\n${GREEN}[INFO] Testing Commands:${NC}"
    echo -e "  mosquitto_pub -h ${STATIC_IP} -t 'owl/test' -m 'hello'"
    echo -e "  mosquitto_sub -h ${STATIC_IP} -t 'owl/#'"
    echo -e "  systemctl status owl-controller mosquitto nginx"
    echo -e "  journalctl -u owl-controller -f"

    echo -e "\n${GREEN}[INFO] Next Steps for OWL Configuration:${NC}"
    echo -e "1. On each OWL unit, run: sudo bash owl/controller/shared/setup.sh"
    echo -e "2. Choose 'networked' mode when prompted"
    echo -e "3. Enter this controller's IP: ${STATIC_IP}"
    echo -e "4. OWLs will automatically connect to this controller"
    echo -e ""
    case "$GPS_SOURCE" in
        none)
            echo -e "${GREEN}[INFO] GPS Setup (optional):${NC}"
            echo -e "  GPS disabled. Re-run setup or edit [GPS] source in CONTROLLER.ini."
            ;;
        serial)
            echo -e "${GREEN}[INFO] GPS Configuration:${NC}"
            echo -e "  Source: USB serial on ${GPS_SERIAL_DEV} @ ${GPS_SERIAL_BAUD}"
            echo -e "  Boom width: ${GPS_BOOM_WIDTH}m"
            ;;
        tcp)
            echo -e "${GREEN}[INFO] GPS Configuration:${NC}"
            echo -e "  Source: Teltonika NMEA on port 8500"
            echo -e "  Boom width: ${GPS_BOOM_WIDTH}m"
            echo -e "  Configure your router to forward NMEA to ${STATIC_IP}:8500"
            ;;
        gpsd)
            echo -e "${GREEN}[INFO] GPS Configuration:${NC}"
            echo -e "  Source: gpsd daemon (device: ${GPS_SERIAL_DEV})"
            echo -e "  Boom width: ${GPS_BOOM_WIDTH}m"
            echo -e "  Check gpsd status: sudo systemctl status gpsd"
            ;;
    esac

    # Check overall success
    if [[ "$STATUS_PACKAGES" == "${TICK}" && "$STATUS_PYTHON_VENV" == "${TICK}" && "$STATUS_MQTT_BROKER" == "${TICK}" && "$STATUS_NGINX_CONFIG" == "${TICK}" && "$STATUS_SSL_CERT" == "${TICK}" && "$STATUS_AVAHI_CONFIG" == "${TICK}" && "$STATUS_UFW_CONFIG" == "${TICK}" && "$STATUS_DASHBOARD_SERVICE" == "${TICK}" && "$STATUS_CONTROLLER_INI" == "${TICK}" && "$STATUS_SERVICES" == "${TICK}" ]]; then
        echo -e "\n${GREEN}[COMPLETE] OWL Controller setup completed successfully!${NC}"
        echo -e "${GREEN}============================================${NC}"

        echo -e "\nA reboot is recommended to ensure all services start properly."
        echo -e ""
        echo -e "After reboot:"
        if [[ "$NET_INTERFACE" == "wifi" ]]; then
            echo -e "  • Controller will connect to WiFi '${WIFI_SSID}'"
        else
            echo -e "  • Controller will come up on Ethernet (eth0) with static IP ${STATIC_IP}"
        fi
        echo -e "  • Dashboard will be available at https://${STATIC_IP}/"
        echo -e "  • MQTT broker will be running on port 1883"

        case "$GPS_SOURCE" in
            serial) echo -e "  • GPS: reading NMEA from ${GPS_SERIAL_DEV} @ ${GPS_SERIAL_BAUD}" ;;
            tcp)    echo -e "  • GPS: listener will accept Teltonika NMEA on port 8500" ;;
            gpsd)   echo -e "  • GPS: reading from gpsd daemon (${GPS_SERIAL_DEV})" ;;
        esac

        if [[ "$STATUS_KIOSK_MODE" == "${TICK}" ]]; then
            echo -e "  • Kiosk mode will launch automatically on boot"
        fi
        if [[ "$DSI_TOUCH2" == "yes" ]]; then
            echo -e "  • Touch Display 2 will come up in ${DISPLAY_ORIENTATION} — display and touch rotated together"
            echo -e "    (if it boots upside down, re-run and pick the inverted orientation)"
        fi

        echo -e ""
        read -p "Reboot now? (y/n): " reboot_choice

        if [[ "$reboot_choice" =~ ^[Yy]$ ]]; then
            echo -e "${GREEN}[INFO] Rebooting system...${NC}"
            reboot
        else
            echo -e "${GREEN}[INFO] Reboot skipped. Remember to reboot later for full functionality.${NC}"
            echo -e "${GREEN}[INFO] You can reboot manually with: sudo reboot${NC}"
        fi
    else
        echo -e "\n${RED}[ERROR] Some components failed to install. Check the status above.${NC}"

        # Show specific errors
        if [[ -n "$ERROR_PACKAGES" ]]; then echo -e "${RED}[ERROR] Packages: $ERROR_PACKAGES${NC}"; fi
        if [[ -n "$ERROR_PYTHON_VENV" ]]; then echo -e "${RED}[ERROR] Python Environment: $ERROR_PYTHON_VENV${NC}"; fi
        if [[ -n "$ERROR_MQTT_BROKER" ]]; then echo -e "${RED}[ERROR] MQTT Broker: $ERROR_MQTT_BROKER${NC}"; fi
        if [[ -n "$ERROR_SSL_CERT" ]]; then echo -e "${RED}[ERROR] SSL Certificate: $ERROR_SSL_CERT${NC}"; fi
        if [[ -n "$ERROR_NGINX_CONFIG" ]]; then echo -e "${RED}[ERROR] Nginx: $ERROR_NGINX_CONFIG${NC}"; fi
        if [[ -n "$ERROR_AVAHI_CONFIG" ]]; then echo -e "${RED}[ERROR] Avahi: $ERROR_AVAHI_CONFIG${NC}"; fi
        if [[ -n "$ERROR_UFW_CONFIG" ]]; then echo -e "${RED}[ERROR] Firewall: $ERROR_UFW_CONFIG${NC}"; fi
        if [[ -n "$ERROR_DASHBOARD_SERVICE" ]]; then echo -e "${RED}[ERROR] Dashboard Service: $ERROR_DASHBOARD_SERVICE${NC}"; fi
        if [[ -n "$ERROR_SERVICES" ]]; then echo -e "${RED}[ERROR] Services: $ERROR_SERVICES${NC}"; fi
        if [[ -n "$ERROR_KIOSK_MODE" ]]; then echo -e "${RED}[ERROR] Kiosk Mode: $ERROR_KIOSK_MODE${NC}"; fi
        if [[ -n "$ERROR_WIFI_CONNECT" ]]; then
            if [[ "$NET_INTERFACE" == "wifi" ]]; then
                echo -e "${RED}[ERROR] WiFi: $ERROR_WIFI_CONNECT${NC}"
            else
                echo -e "${RED}[ERROR] Ethernet: $ERROR_WIFI_CONNECT${NC}"
            fi
        fi

        echo -e "\n${RED}[ERROR] Please fix the above issues and try again.${NC}"
        exit 1
    fi
}

# Run main function
main