import datetime
import json
import os
import re
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOST_BIND = "0.0.0.0"
PORT_BIND = 8080
PRINTER_TCP_PORT = 9100
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zq630_fleet_state.json")

# Código EPC fijo solicitado para escribir en el tag RFID y en el código de barras EAN128 (GS1-128)
TEST_EPC_CODE = "484800000917649873"

DEFAULT_HOSTS = [
    "ZQ630-ALMACEN-01",
    "ZQ630-EXPEDICION-02",
    "ZQ630-MUELLE-03",
]


def load_state():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                hosts = data.get("hosts") or DEFAULT_HOSTS
                idx = min(int(data.get("idx", 0)), max(len(hosts) - 1, 0))
                return {"hosts": hosts, "idx": idx}
        except Exception:
            pass
    return {"hosts": list(DEFAULT_HOSTS), "idx": 0}


def save_state(state):
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


STATE = load_state()


def is_ipv4(value):
    return bool(re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", str(value or "").strip()))


def resolve_host_strict(host):
    """
    Resuelve exclusivamente el hostname/dominio seleccionado en el momento.
    Si no resuelve en DNS/mDNS, lanza error para que se muestre OFFLINE.
    """
    host_str = str(host or "").strip()
    if not host_str:
        raise OSError("Hostname vacío")
    if is_ipv4(host_str):
        if host_str == "0.0.0.0":
            raise OSError("IP inválida 0.0.0.0")
        return host_str
    resolved = socket.gethostbyname(host_str)
    if not is_ipv4(resolved) or resolved == "0.0.0.0":
        raise OSError(f"No se pudo resolver '{host_str}'")
    return resolved


def tcp_send(target_ip, payload, timeout=2.5, read_reply=False):
    with socket.create_connection((target_ip, PRINTER_TCP_PORT), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(payload.encode("utf-8", errors="replace"))
        if not read_reply:
            return ""
        chunks = []
        while True:
            try:
                data = sock.recv(1024)
                if not data:
                    break
                chunks.append(data)
                if len(data) < 1024:
                    break
            except socket.timeout:
                break
        return b"".join(chunks).decode("utf-8", errors="ignore").strip()


def clean_sgd_value(raw):
    if not raw:
        return ""
    val = raw.strip().strip('"').strip("'").strip()
    if val.lower() in ("?", "error", "unknown", "none", "n/a", "na", ""):
        return ""
    return val


def probe_printer(host):
    """
    Al seleccionar o consultar la impresora por su hostname+dominio,
    resuelve estrictamente ese hostname+dominio. Si no resuelve o no
    responde por TCP 9100, devuelve ONLINE=False (OFFLINE).
    Si responde, devuelve su IP resuelta/reportada, salud y ciclos de batería.
    """
    try:
        resolved_ip = resolve_host_strict(host)

        # Consulta IP mediante SGD por TCP 9100 usando la IP resuelta
        q_ip = '! U1 getvar "wlan.ip.addr"\r\n! U1 getvar "ip.addr"\r\n'
        raw_ip = tcp_send(resolved_ip, q_ip, timeout=3.5, read_reply=True)
        ip_match = re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", raw_ip)
        ip_val = next((x for x in ip_match if x != "0.0.0.0"), resolved_ip)

        # Consulta estado/salud y ciclos de batería usando la IP resuelta
        raw_health = tcp_send(resolved_ip, '! U1 getvar "power.battery_health"\r\n', timeout=2.0, read_reply=True)
        health_val = clean_sgd_value(raw_health)
        if not health_val:
            raw_pct_health = tcp_send(resolved_ip, '! U1 getvar "power.percent_health"\r\n', timeout=2.0, read_reply=True)
            pct_h = clean_sgd_value(raw_pct_health)
            if pct_h:
                health_val = f"Salud {pct_h}%" if pct_h.isdigit() else pct_h

        raw_cycles = tcp_send(resolved_ip, '! U1 getvar "power.cycle_count"\r\n', timeout=2.0, read_reply=True)
        cycles_val = clean_sgd_value(raw_cycles)
        if not cycles_val:
            raw_cycles2 = tcp_send(resolved_ip, '! U1 getvar "power.battery_cycle_count"\r\n', timeout=2.0, read_reply=True)
            cycles_val = clean_sgd_value(raw_cycles2)

        parts = []
        if health_val:
            parts.append(health_val)
        parts.append(f"Ciclos: {cycles_val if cycles_val else 'N/D'}")
        bat_summary = " · ".join(parts)

        return {
            "online": True,
            "ip": ip_val,
            "battery": bat_summary,
            "battery_health": health_val,
            "battery_cycles": cycles_val,
        }
    except Exception as exc:
        return {"online": False, "ip": "", "battery": "", "error": str(exc)}


def resolve_action_ip(host, session_ip=""):
    """
    Una vez que la impresora está ONLINE y se resolvió su IP en la sesión actual,
    usa siempre esa IP resuelta para ejecutar las acciones sobre ella.
    """
    ip_str = str(session_ip or "").strip()
    if is_ipv4(ip_str) and ip_str != "0.0.0.0":
        return ip_str
    return resolve_host_strict(host)


def safe_zpl(text):
    return re.sub(r"[\^~]", " ", str(text or "")).strip()


def fast_calibrate_zpl():
    # Configura overstrike (VOID sin bloquear cola), formato A6 (8 in),
    # potencia 22 dBm y posición base F119 guardada en Flash (^JUS),
    # sin enviar ~JA justo antes ni tocar rfid.country_code.
    return (
        '! U1 setvar "rfid.enable" "on"\r\n'
        '! U1 setvar "rfid.error.response" "overstrike"\r\n'
        '! U1 setvar "ezpl.label_length_max" "8"\r\n'
        '! U1 setvar "rfid.reader_1.power.read" "22"\r\n'
        '! U1 setvar "rfid.reader_1.power.write" "22"\r\n'
        '! U1 setvar "rfid.position.program" "F119"\r\n'
        "^XA^RS8,F119,,2^JUS^XZ\r\n"
    )


def auto_calibrate_hr_zpl():
    # Prepara A6 + VOID y ejecuta auto-calibración RFID (^HR) + guardado en Flash (^JUS)
    # sin sobrescribir rfid.country_code.
    return (
        '! U1 setvar "rfid.enable" "on"\r\n'
        '! U1 setvar "rfid.error.response" "overstrike"\r\n'
        '! U1 setvar "ezpl.label_length_max" "8"\r\n'
        '! U1 setvar "rfid.reader_1.power.read" "22"\r\n'
        '! U1 setvar "rfid.reader_1.power.write" "22"\r\n'
        "^XA^HR^JUS^XZ\r\n"
    )


def check_rfid_write_ok(target_ip, epc_code):
    """
    Consulta el estado del módulo/lector RFID sin emitir una etiqueta en blanco
    previa. Devuelve (rfid_ok: bool, detalle: str).
    """
    status_raw = tcp_send(
        target_ip,
        '! U1 getvar "rfid.enable"\r\n! U1 getvar "rfid.error.response"\r\n~HQ\r\n',
        timeout=2.5,
        read_reply=True,
    )
    upper_s = (status_raw or "").upper()
    if not upper_s:
        return False, "Sin respuesta RFID"
    if '"OFF"' in upper_s or "RFID DISABLED" in upper_s or "NO RFID" in upper_s:
        return False, "RFID deshabilitado o sin módulo"
    error_markers = ("NO TAG", "ERROR", "FAIL", "VOID", "LOCK", "TIMEOUT", "UNSUPPORTED")
    if any(m in upper_s for m in error_markers):
        return False, status_raw.splitlines()[0][:80]
    return True, "Lector RFID listo para grabar"


def test_labels_zpl(host, ip_val, bat_val, count, force_ko=False, rfid_write_ok=True):
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    h_txt = safe_zpl(host) or "ZQ630"
    ip_txt = safe_zpl(ip_val) or "N/D"
    bat_txt = safe_zpl(bat_val).replace("·", "-") or "Ciclos: N/D"
    epc_code = TEST_EPC_CODE
    is_ko = bool(force_ko) or (not bool(rfid_write_ok))
    status_word = "VOID" if is_ko else "OK"
    out = []

    # Posición horizontal centrada/ajustada dentro de 10 cm (812 dots a 203 dpi) con ^LS0
    # para evitar quedar pegado al borde derecho (700) ni fuera a la izquierda.
    pw = 812
    x_left = 450
    x_bc = 450

    for i in range(1, count + 1):
        y = 30
        lines = [
            "^XA",
            f"^PW{pw}",
            "^LS0",
            "^RS8,F119,,2",
        ]
        if not is_ko:
            lines.append(f"^RFW,H^FD{epc_code}^FS")

        lines.append(f"^FO{x_left},{y}^A0N,38,32^FDTEST ZQ630 ({i}/{count}) - {status_word}^FS")
        y += 48
        lines.append(f"^FO{x_left},{y}^A0N,32,26^FDHOST: {h_txt}^FS")
        # IP desplazada ~2 cm (~160 dots a 203 dpi) más abajo
        y += 196
        lines.append(f"^FO{x_left},{y}^A0N,34,28^FDIP: {ip_txt}^FS")
        y += 44
        lines.append(f"^FO{x_left},{y}^A0N,30,26^FDBATERIA: {bat_txt}^FS")
        y += 40
        lines.append(f"^FO{x_left},{y}^A0N,30,26^FDFECHA/HORA: {now_str}^FS")
        y += 48

        # Código de barras EAN-128 (GS1-128: Code 128 con FNC1 inicial >8)
        lines.append("^BY3,2,105")
        lines.append(f"^FO{x_bc},{y}^BCN,105,Y,N,N^FD>;>8{epc_code}^FS")
        y += 155

        # Recuadro OK o KO - VOID grande y visible
        lines.append(f"^FO{x_left},{y}^GB260,115,6^FS")
        lines.append(f"^FO{x_left},{y + 15}^FB260,1,0,C,0^A0N,72,62^FD{status_word}^FS")
        lines.append("^XZ")
        out.append("\r\n".join(lines))

    return "\r\n".join(out), now_str, is_ko


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover" />
  <title>ZQ630 Express (PC + iPhone)</title>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A//www.w3.org/2000/svg%22%20viewBox%3D%220%200%20180%20180%22%3E%3Crect%20width%3D%22180%22%20height%3D%22180%22%20rx%3D%2238%22%20fill%3D%22%23090e1a%22/%3E%3Crect%20x%3D%2214%22%20y%3D%2214%22%20width%3D%22152%22%20height%3D%22152%22%20rx%3D%2228%22%20fill%3D%22%23131c2e%22%20stroke%3D%22%232a3954%22%20stroke-width%3D%223%22/%3E%3Cpath%20d%3D%22M54%2034%20L126%2034%20L132%2062%20L48%2062%20Z%22%20fill%3D%22%23f8fafc%22%20stroke%3D%22%2394a3b8%22%20stroke-width%3D%223%22%20stroke-linejoin%3D%22round%22/%3E%3Cline%20x1%3D%2264%22%20y1%3D%2245%22%20x2%3D%22116%22%20y2%3D%2245%22%20stroke%3D%22%232563eb%22%20stroke-width%3D%223%22%20stroke-linecap%3D%22round%22/%3E%3Cline%20x1%3D%2264%22%20y1%3D%2254%22%20x2%3D%22102%22%20y2%3D%2254%22%20stroke%3D%22%2364748b%22%20stroke-width%3D%223%22%20stroke-linecap%3D%22round%22/%3E%3Crect%20x%3D%2234%22%20y%3D%2260%22%20width%3D%22112%22%20height%3D%2278%22%20rx%3D%2216%22%20fill%3D%22%231e293b%22%20stroke%3D%22%233b82f6%22%20stroke-width%3D%223.5%22/%3E%3Crect%20x%3D%2244%22%20y%3D%2270%22%20width%3D%2292%22%20height%3D%2210%22%20rx%3D%224%22%20fill%3D%22%23090e1a%22/%3E%3Crect%20x%3D%2252%22%20y%3D%2288%22%20width%3D%2244%22%20height%3D%2224%22%20rx%3D%225%22%20fill%3D%22%230f172a%22%20stroke%3D%22%2310b981%22%20stroke-width%3D%222.5%22/%3E%3Ctext%20x%3D%2274%22%20y%3D%22104%22%20text-anchor%3D%22middle%22%20fill%3D%22%2334d399%22%20font-family%3D%22monospace%22%20font-size%3D%2211%22%20font-weight%3D%22bold%22%3ERFID%3C/text%3E%3Ccircle%20cx%3D%22116%22%20cy%3D%2294%22%20r%3D%225%22%20fill%3D%22%2310b981%22/%3E%3Ccircle%20cx%3D%22130%22%20cy%3D%2294%22%20r%3D%225%22%20fill%3D%22%232563eb%22/%3E%3Cpath%20d%3D%22M112%20114%20Q122%20106%20132%20114%22%20fill%3D%22none%22%20stroke%3D%22%2394a3b8%22%20stroke-width%3D%222.5%22%20stroke-linecap%3D%22round%22/%3E%3Cpath%20d%3D%22M107%20119%20Q122%20108%20137%20119%22%20fill%3D%22none%22%20stroke%3D%22%2394a3b8%22%20stroke-width%3D%222.5%22%20stroke-linecap%3D%22round%22/%3E%3Crect%20x%3D%2252%22%20y%3D%22122%22%20width%3D%2276%22%20height%3D%2210%22%20rx%3D%224%22%20fill%3D%22%23090e1a%22/%3E%3Ctext%20x%3D%2290%22%20y%3D%22156%22%20text-anchor%3D%22middle%22%20fill%3D%22%23e2e8f0%22%20font-family%3D%22sans-serif%22%20font-size%3D%2215%22%20font-weight%3D%22800%22%20letter-spacing%3D%221%22%3EZQ630%3C/text%3E%3C/svg%3E" />
  <link rel="apple-touch-icon" href="data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A//www.w3.org/2000/svg%22%20viewBox%3D%220%200%20180%20180%22%3E%3Crect%20width%3D%22180%22%20height%3D%22180%22%20rx%3D%2238%22%20fill%3D%22%23090e1a%22/%3E%3Crect%20x%3D%2214%22%20y%3D%2214%22%20width%3D%22152%22%20height%3D%22152%22%20rx%3D%2228%22%20fill%3D%22%23131c2e%22%20stroke%3D%22%232a3954%22%20stroke-width%3D%223%22/%3E%3Cpath%20d%3D%22M54%2034%20L126%2034%20L132%2062%20L48%2062%20Z%22%20fill%3D%22%23f8fafc%22%20stroke%3D%22%2394a3b8%22%20stroke-width%3D%223%22%20stroke-linejoin%3D%22round%22/%3E%3Cline%20x1%3D%2264%22%20y1%3D%2245%22%20x2%3D%22116%22%20y2%3D%2245%22%20stroke%3D%22%232563eb%22%20stroke-width%3D%223%22%20stroke-linecap%3D%22round%22/%3E%3Cline%20x1%3D%2264%22%20y1%3D%2254%22%20x2%3D%22102%22%20y2%3D%2254%22%20stroke%3D%22%2364748b%22%20stroke-width%3D%223%22%20stroke-linecap%3D%22round%22/%3E%3Crect%20x%3D%2234%22%20y%3D%2260%22%20width%3D%22112%22%20height%3D%2278%22%20rx%3D%2216%22%20fill%3D%22%231e293b%22%20stroke%3D%22%233b82f6%22%20stroke-width%3D%223.5%22/%3E%3Crect%20x%3D%2244%22%20y%3D%2270%22%20width%3D%2292%22%20height%3D%2210%22%20rx%3D%224%22%20fill%3D%22%23090e1a%22/%3E%3Crect%20x%3D%2252%22%20y%3D%2288%22%20width%3D%2244%22%20height%3D%2224%22%20rx%3D%225%22%20fill%3D%22%230f172a%22%20stroke%3D%22%2310b981%22%20stroke-width%3D%222.5%22/%3E%3Ctext%20x%3D%2274%22%20y%3D%22104%22%20text-anchor%3D%22middle%22%20fill%3D%22%2334d399%22%20font-family%3D%22monospace%22%20font-size%3D%2211%22%20font-weight%3D%22bold%22%3ERFID%3C%2Ftext%3E%3Ccircle%20cx%3D%22116%22%20cy%3D%2294%22%20r%3D%225%22%20fill%3D%22%2310b981%22/%3E%3Ccircle%20cx%3D%22130%22%20cy%3D%2294%22%20r%3D%225%22%20fill%3D%22%232563eb%22%2F%3E%3Cpath%20d%3D%22M112%20114%20Q122%20106%20132%20114%22%20fill%3D%22none%22%20stroke%3D%22%2394a3b8%22%20stroke-width%3D%222.5%22%20stroke-linecap%3D%22round%22%2F%3E%3Cpath%20d%3D%22M107%20119%20Q122%20108%20137%20119%22%20fill%3D%22none%22%20stroke%3D%22%2394a3b8%22%20stroke-width%3D%222.5%22%20stroke-linecap%3D%22round%22%2F%3E%3Crect%20x%3D%2252%22%20y%3D%22122%22%20width%3D%2276%22%20height%3D%2210%22%20rx%3D%224%22%20fill%3D%22%23090e1a%22%2F%3E%3Ctext%20x%3D%2290%22%20y%3D%22156%22%20text-anchor%3D%22middle%22%20fill%3D%22%23e2e8f0%22%20font-family%3D%22sans-serif%22%20font-size%3D%2215%22%20font-weight%3D%22800%22%20letter-spacing%3D%221%22%3EZQ630%3C%2Ftext%3E%3C/svg%3E" />
  <style>
    :root {
      --bg: #090e1a; --card: #131c2e; --card2: #1c2840; --border: #2a3954;
      --text: #f8fafc; --muted: #94a3b8; --blue: #2563eb; --green: #059669;
      --red: #ef4444; --amber: #f59e0b;
    }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    body {
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg); color: var(--text); padding: 14px 14px 32px;
    }
    .wrap { max-width: 520px; margin: 0 auto; }
    header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
    header h1 { margin: 0; font-size: 19px; font-weight: 800; }
    header span { font-size: 12px; color: var(--muted); }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 18px; padding: 16px; margin-bottom: 14px; }
    .row-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; gap: 8px; }
    .label-sec { font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px; color: var(--muted); }
    .selector-grid { display: grid; grid-template-columns: 48px 1fr 48px; gap: 8px; align-items: center; }
    select, textarea {
      width: 100%; background: #090e1a; color: var(--text); border: 1px solid var(--border);
      border-radius: 12px; padding: 12px; font-size: 16px; min-height: 48px; outline: none;
    }
    button, .file-label {
      appearance: none; border: 1px solid var(--border); background: var(--card2); color: var(--text);
      border-radius: 12px; padding: 12px; font-size: 15px; font-weight: 700; min-height: 48px;
      cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
    }
    button:disabled { opacity: 0.55; cursor: not-allowed; }
    button.sm { min-height: 36px; padding: 6px 11px; font-size: 12px; border-radius: 9px; }
    button.green { background: var(--green); border-color: var(--green); color: #fff; }
    button.red { background: var(--red); border-color: var(--red); color: #fff; }
    .btn-calib {
      width: 100%; min-height: 64px; font-size: 17px; font-weight: 800; border-radius: 16px;
      background: linear-gradient(135deg, #2563eb, #1d4ed8); border: 1px solid #3b82f6; color: #fff;
    }
    .status-box {
      margin-top: 12px; background: #090e1a; border: 1px solid var(--border);
      border-radius: 14px; padding: 12px 14px; display: flex; align-items: center; gap: 10px;
    }
    .dot { width: 12px; height: 12px; border-radius: 50%; background: var(--amber); flex-shrink: 0; }
    .dot.online { background: #10b981; box-shadow: 0 0 10px rgba(16,185,129,.7); }
    .dot.offline { background: var(--red); box-shadow: 0 0 10px rgba(239,68,68,.7); }
    .status-text strong { display: block; font-size: 15px; }
    .status-text small { display: block; font-size: 12px; color: var(--muted); }
    .txt-drawer { display: none; margin-top: 12px; padding-top: 12px; border-top: 1px dashed var(--border); }
    .txt-drawer.open { display: block; }
    .log {
      background: #050811; border: 1px solid var(--border); border-radius: 12px; padding: 10px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; max-height: 150px; overflow-y: auto;
    }
    .ok { color: #34d399; } .warn { color: #fbbf24; } .err { color: #f87171; }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div style="display:flex; align-items:center; gap:10px;">
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180" width="42" height="42" style="flex-shrink:0;border-radius:11px;"><rect width="180" height="180" rx="38" fill="#090e1a"/><rect x="14" y="14" width="152" height="152" rx="28" fill="#131c2e" stroke="#2a3954" stroke-width="3"/><path d="M54 34 L126 34 L132 62 L48 62 Z" fill="#f8fafc" stroke="#94a3b8" stroke-width="3" stroke-linejoin="round"/><line x1="64" y1="45" x2="116" y2="45" stroke="#2563eb" stroke-width="3" stroke-linecap="round"/><line x1="64" y1="54" x2="102" y2="54" stroke="#64748b" stroke-width="3" stroke-linecap="round"/><rect x="34" y="60" width="112" height="78" rx="16" fill="#1e293b" stroke="#3b82f6" stroke-width="3.5"/><rect x="44" y="70" width="92" height="10" rx="4" fill="#090e1a"/><rect x="52" y="88" width="44" height="24" rx="5" fill="#0f172a" stroke="#10b981" stroke-width="2.5"/><text x="74" y="104" text-anchor="middle" fill="#34d399" font-family="monospace" font-size="11" font-weight="bold">RFID</text><circle cx="116" cy="94" r="5" fill="#10b981"/><circle cx="130" cy="94" r="5" fill="#2563eb"/><path d="M112 114 Q122 106 132 114" fill="none" stroke="#94a3b8" stroke-width="2.5" stroke-linecap="round"/><path d="M107 119 Q122 108 137 119" fill="none" stroke="#94a3b8" stroke-width="2.5" stroke-linecap="round"/><rect x="52" y="122" width="76" height="10" rx="4" fill="#090e1a"/><text x="90" y="156" text-anchor="middle" fill="#e2e8f0" font-family="sans-serif" font-size="15" font-weight="800" letter-spacing="1">ZQ630</text></svg>
        <div>
          <h1>ZQ630 RFID Express</h1>
          <span id="hdrHost">Host: -- · 10cm · F119 · VOID</span>
        </div>
      </div>
      <button type="button" class="sm" id="btnToggleTxt">Cargar .TXT</button>
    </header>

    <div class="card">
      <div class="row-top">
        <span class="label-sec">Impresora</span>
        <button type="button" class="sm" id="btnCheck">Consultar Estado</button>
      </div>
      <div class="selector-grid">
        <button type="button" id="btnPrev"><</button>
        <select id="printerSelect"></select>
        <button type="button" id="btnNext">></button>
      </div>
      <div class="status-box">
        <span class="dot" id="dot"></span>
        <div class="status-text">
          <strong id="stTitle">Consultando...</strong>
          <small id="stSub">Host: -- · IP: -- · Batería: --</small>
        </div>
      </div>
      <div class="txt-drawer" id="txtDrawer">
        <div style="display:flex; gap:8px; margin-bottom:8px;">
          <label class="file-label sm" for="fileInput" style="flex:1;">Seleccionar archivo .TXT</label>
          <input type="file" id="fileInput" accept=".txt,text/plain,*/*" style="display:none;" />
          <button type="button" class="sm" id="btnCloseTxt">Cerrar</button>
        </div>
        <textarea id="txtArea" rows="4" placeholder="Un hostname o IP por línea..."></textarea>
        <button type="button" class="sm" id="btnSaveList" style="width:100%; margin-top:8px; background:#2563eb; border-color:#2563eb;">Guardar lista</button>
      </div>
    </div>

    <div class="card">
      <button type="button" class="btn-calib" id="btnCalib">Calibrar Rápido F119 y Guardar</button>
      <button type="button" id="btnAutoCalib" style="width:100%; margin-top:8px; min-height:44px; font-size:14px; background:#d97706; border-color:#d97706; color:#fff;">
        Auto-Calibrar RFID (^HR + ^JUS)
      </button>
      <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:10px;">
        <button type="button" class="green" id="btnTest1">1 Etiqueta Test</button>
        <button type="button" class="green" id="btnTest2">2 Etiquetas Test</button>
      </div>
      <button type="button" class="red" id="btnTestKo" style="width:100%; margin-top:8px; min-height:42px; font-size:13px;">
        Test KO (KO Grande)
      </button>
    </div>

    <div class="card" style="margin-bottom:0;">
      <div class="row-top">
        <span class="label-sec">Actividad</span>
        <button type="button" class="sm" id="btnClear">Limpiar</button>
      </div>
      <div class="log" id="logBox"></div>
    </div>
  </div>

  <script>
    (function () {
      "use strict";
      var state = { hosts: [], idx: 0, online: false, lastIp: "", lastBat: "", busy: false };
      function $(id) { return document.getElementById(id); }
      function log(msg, cls) {
        var box = $("logBox"), d = document.createElement("div");
        if (cls) d.className = cls;
        d.textContent = "[" + new Date().toTimeString().slice(0, 8) + "] " + msg;
        box.appendChild(d); box.scrollTop = box.scrollHeight;
      }
      function currentHost() { return state.hosts[state.idx] || ""; }
      function setBusy(v) {
        state.busy = v;
        $("btnCalib").disabled = v;
        $("btnAutoCalib").disabled = v;
        $("btnTest1").disabled = v;
        $("btnTest2").disabled = v;
        $("btnTestKo").disabled = v;
      }
      function renderHosts() {
        var sel = $("printerSelect"); sel.innerHTML = "";
        state.hosts.forEach(function (h, i) {
          var o = document.createElement("option"); o.value = i; o.textContent = h;
          if (i === state.idx) o.selected = true;
          sel.appendChild(o);
        });
        $("txtArea").value = state.hosts.join("\n");
        var hCur = currentHost();
        if ($("hdrHost")) $("hdrHost").textContent = "Host: " + (hCur || "--") + " · 10cm · F119 · VOID";
      }
      function api(path, body) {
        return fetch(path, {
          method: body ? "POST" : "GET",
          headers: body ? { "Content-Type": "application/json" } : {},
          body: body ? JSON.stringify(body) : undefined
        }).then(function (r) { return r.json(); });
      }
      function checkPrinter() {
        var host = currentHost();
        if (!host) return;
        state.online = false;
        state.lastIp = "";
        state.lastBat = "";
        $("dot").className = "dot";
        $("stTitle").textContent = "Consultando...";
        $("stSub").textContent = "Host: " + host;
        api("/api/status?host=" + encodeURIComponent(host)).then(function (res) {
          if (res.online) {
            state.online = true;
            state.lastIp = res.ip || "";
            state.lastBat = res.battery || "Ciclos: N/D";
            $("dot").className = "dot online";
            $("stTitle").textContent = "ONLINE";
            $("stSub").textContent = "Host: " + host + " · IP: " + (state.lastIp || "sin reportar") + " · Batería: " + state.lastBat;
            log(host + " -> ONLINE (IP resuelta: " + (state.lastIp || "-") + ", Bat: " + state.lastBat + ")", "ok");
          } else {
            state.online = false;
            state.lastIp = "";
            state.lastBat = "";
            $("dot").className = "dot offline";
            $("stTitle").textContent = "OFFLINE";
            $("stSub").textContent = "Host: " + host + " · Sin conexión por hostname+dominio";
            log(host + " -> OFFLINE (" + (res.error || "Sin conexión") + ")", "err");
          }
        }).catch(function (e) {
          state.online = false;
          state.lastIp = "";
          state.lastBat = "";
          $("dot").className = "dot offline";
          $("stTitle").textContent = "OFFLINE";
          $("stSub").textContent = "Host: " + host + " · " + e.message;
        });
      }
      function calibrate(mode) {
        if (state.busy) return;
        var host = currentHost();
        if (!state.online || !state.lastIp) {
          log("Impresora " + host + " OFFLINE. Pulsa Consultar Estado cuando responda por hostname+dominio.", "warn");
          return;
        }
        setBusy(true);
        var isAuto = mode === "auto";
        log((isAuto ? "Auto-calibrando RFID (^HR) en " : "Calibrando rápido F119 en ") + host + " [" + state.lastIp + "]...");
        api("/api/calibrate", { host: host, ip: state.lastIp, mode: isAuto ? "auto" : "fast" }).then(function (res) {
          if (res.ok) log((isAuto ? "Auto-calibración ^HR + ^JUS guardada en " : "Calibración F119 + 22 dBm + A6 + VOID guardada en ") + host + " [" + res.ip + "]", "ok");
          else log("Error calibrando " + host + ": " + res.error, "err");
        }).finally(function () { setBusy(false); });
      }
      function printTest(count, forceKo) {
        if (state.busy) return;
        var host = currentHost();
        if (!state.online || !state.lastIp) {
          log("Impresora " + host + " OFFLINE. Pulsa Consultar Estado cuando responda por hostname+dominio.", "warn");
          return;
        }
        setBusy(true);
        log("Enviando " + count + " etiqueta(s) 10cm " + (forceKo ? "KO" : "OK (RFID + EAN128 484800000917649873)") + " a " + host + " [" + state.lastIp + "]...");
        api("/api/print-test", {
          host: host, ip: state.lastIp, battery: state.lastBat, count: count, force_ko: !!forceKo
        }).then(function (res) {
          if (res.ok) {
            if (res.rfid_ok) {
              log("Test OK en " + host + " [" + res.ip + "] · RFID + EAN128 (" + res.epc + ") · OK grande (" + res.timestamp + ")", "ok");
            } else {
              log("Test KO en " + host + " [" + res.ip + "] · " + (res.rfid_msg || "Fallo RFID") + " · KO grande (" + res.timestamp + ")", "err");
            }
          } else {
            log("Error al imprimir en " + host + ": " + res.error, "err");
          }
        }).finally(function () { setBusy(false); });
      }
      function saveHostsList(raw) {
        var list = raw.split(/\r?\n/).map(function (s) { return s.trim(); }).filter(function (s) { return s && s[0] !== "#"; });
        if (!list.length) { log("Lista vacía.", "warn"); return; }
        api("/api/hosts", { hosts: list, idx: 0 }).then(function (res) {
          state.hosts = res.hosts; state.idx = res.idx;
          renderHosts(); $("txtDrawer").classList.remove("open");
          log("Cargadas " + state.hosts.length + " impresoras.", "ok");
          checkPrinter();
        });
      }
      $("printerSelect").addEventListener("change", function (e) {
        state.idx = parseInt(e.target.value, 10) || 0;
        renderHosts();
        api("/api/hosts", { hosts: state.hosts, idx: state.idx });
        checkPrinter();
      });
      $("btnPrev").addEventListener("click", function () {
        state.idx = (state.idx - 1 + state.hosts.length) % state.hosts.length;
        renderHosts(); api("/api/hosts", { hosts: state.hosts, idx: state.idx }); checkPrinter();
      });
      $("btnNext").addEventListener("click", function () {
        state.idx = (state.idx + 1) % state.hosts.length;
        renderHosts(); api("/api/hosts", { hosts: state.hosts, idx: state.idx }); checkPrinter();
      });
      $("btnCheck").addEventListener("click", checkPrinter);
      $("btnToggleTxt").addEventListener("click", function () { $("txtDrawer").classList.toggle("open"); });
      $("btnCloseTxt").addEventListener("click", function () { $("txtDrawer").classList.remove("open"); });
      $("btnSaveList").addEventListener("click", function () { saveHostsList($("txtArea").value); });
      $("fileInput").addEventListener("change", function (e) {
        var f = e.target.files && e.target.files[0]; if (!f) return;
        var r = new FileReader(); r.onload = function (ev) { saveHostsList(String(ev.target.result || "")); };
        r.readAsText(f);
      });
      $("btnCalib").addEventListener("click", function () { calibrate("fast"); });
      $("btnAutoCalib").addEventListener("click", function () { calibrate("auto"); });
      $("btnTest1").addEventListener("click", function () { printTest(1, false); });
      $("btnTest2").addEventListener("click", function () { printTest(2, false); });
      $("btnTestKo").addEventListener("click", function () { printTest(1, true); });
      $("btnClear").addEventListener("click", function () { $("logBox").innerHTML = ""; });

      api("/api/state").then(function (s) {
        state.hosts = s.hosts; state.idx = s.idx;
        renderHosts(); checkPrinter();
      });
    })();
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _json_response(self, code, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif parsed.path == "/api/state":
            self._json_response(200, STATE)
        elif parsed.path == "/api/status":
            qs = dict(part.split("=", 1) for part in parsed.query.split("&") if "=" in part)
            host = qs.get("host") or (STATE["hosts"][STATE["idx"]] if STATE["hosts"] else "")
            self._json_response(200, probe_printer(host))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        if self.path == "/api/hosts":
            hosts = body.get("hosts") or STATE["hosts"]
            idx = min(max(int(body.get("idx", 0)), 0), len(hosts) - 1)
            STATE["hosts"] = hosts
            STATE["idx"] = idx
            save_state(STATE)
            self._json_response(200, STATE)
        elif self.path == "/api/calibrate":
            host = body.get("host") or STATE["hosts"][STATE["idx"]]
            session_ip = body.get("ip") or ""
            mode = body.get("mode") or "fast"
            try:
                target_ip = resolve_action_ip(host, session_ip)
                cmd = auto_calibrate_hr_zpl() if mode == "auto" else fast_calibrate_zpl()
                tcp_send(target_ip, cmd, timeout=4.0, read_reply=False)
                self._json_response(200, {"ok": True, "mode": mode, "ip": target_ip})
            except Exception as exc:
                self._json_response(200, {"ok": False, "error": str(exc)})
        elif self.path == "/api/print-test":
            host = body.get("host") or STATE["hosts"][STATE["idx"]]
            session_ip = body.get("ip") or ""
            bat_val = body.get("battery") or "Ciclos: N/D"
            count = int(body.get("count", 1) or 1)
            force_ko = bool(body.get("force_ko", False))
            try:
                target_ip = resolve_action_ip(host, session_ip)
                rfid_ok = False
                rfid_msg = "KO forzado"
                if not force_ko:
                    rfid_ok, rfid_msg = check_rfid_write_ok(target_ip, TEST_EPC_CODE)
                zpl, ts, is_ko = test_labels_zpl(
                    host, target_ip, bat_val, count, force_ko=force_ko, rfid_write_ok=rfid_ok
                )
                tcp_send(target_ip, zpl, timeout=4.0, read_reply=False)
                self._json_response(200, {
                    "ok": True,
                    "ip": target_ip,
                    "rfid_ok": not is_ko,
                    "epc": TEST_EPC_CODE,
                    "rfid_msg": rfid_msg,
                    "timestamp": ts,
                })
            except Exception as exc:
                self._json_response(200, {"ok": False, "error": str(exc)})
        else:
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST_BIND, PORT_BIND), Handler)
    print(f"ZQ630 Express activo en http://localhost:{PORT_BIND} (y en la IP de este PC en el puerto {PORT_BIND})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()