"""
Control de equipos audiovisuales de los salones (videobeams y televisores) vía PJLink.

Uso:
    python control_salones.py                 # usa los equipos reales del inventario
    python control_salones.py --simular       # crea equipos falsos en este PC para probar
    python control_salones.py --puerto 8080 --clave-acceso 1234

Luego abrir en el navegador: http://localhost:8080
Solo usa la librería estándar de Python (no requiere instalar nada).
"""
import argparse
import os
import csv
import hashlib
import json
import random
import secrets
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

CARPETA = Path(__file__).resolve().parent
INVENTARIO = CARPETA / "inventario_equipos.csv"
PANEL = CARPETA / "panel.html"
BITACORA = CARPETA / "bitacora_control.csv"
TIEMPO_ESPERA = 3  # segundos por equipo

ESTADOS = {"0": "apagado", "1": "encendido", "2": "enfriando", "3": "calentando"}
ERRORES = {
    "ERR1": "El equipo no reconoce el comando",
    "ERR2": "Parámetro no válido",
    "ERR3": "El equipo está ocupado (calentando o enfriando); intente en unos segundos",
    "ERR4": "Falla del equipo (revise lámpara, filtro o temperatura)",
}
_bloqueo_bitacora = threading.Lock()


class ErrorPJLink(Exception):
    pass


# ---------------------------------------------------------------- PJLink ----
def _leer_linea(s):
    datos = b""
    while not datos.endswith(b"\r"):
        trozo = s.recv(1)
        if not trozo:
            break
        datos += trozo
    return datos.decode("utf-8", "replace").strip()


def pjlink(ip, puerto, clave, comando):
    """Envía un comando PJLink (ej. '%1POWR ?') y devuelve el valor de respuesta."""
    try:
        with socket.create_connection((ip, int(puerto)), timeout=TIEMPO_ESPERA) as s:
            s.settimeout(TIEMPO_ESPERA)
            saludo = _leer_linea(s)
            prefijo = ""
            if saludo.startswith("PJLINK 1"):
                if not clave:
                    raise ErrorPJLink("El equipo pide contraseña y el inventario no la tiene")
                aleatorio = saludo.split()[2]
                prefijo = hashlib.md5((aleatorio + clave).encode()).hexdigest()
            elif saludo.startswith("PJLINK ERRA"):
                raise ErrorPJLink("Contraseña rechazada por el equipo")
            elif not saludo.startswith("PJLINK 0"):
                raise ErrorPJLink(f"Respuesta inesperada: {saludo!r}")
            s.sendall(f"{prefijo}{comando}\r".encode())
            respuesta = _leer_linea(s)
    except (socket.timeout, TimeoutError):
        raise ErrorPJLink("Sin respuesta (equipo apagado de la corriente o fuera de red)")
    except ConnectionRefusedError:
        raise ErrorPJLink("El equipo rechazó la conexión (PJLink desactivado o red en reposo apagada)")
    except OSError as e:
        raise ErrorPJLink(f"No se pudo conectar: {e.strerror or e}")
    if "ERRA" in respuesta:
        raise ErrorPJLink("Contraseña incorrecta")
    valor = respuesta.split("=", 1)[-1]
    if valor in ERRORES:
        raise ErrorPJLink(ERRORES[valor])
    return valor


# ------------------------------------------------------------ Inventario ----
def cargar_inventario():
    with open(INVENTARIO, encoding="utf-8-sig", newline="") as f:
        return [{k.strip(): (v or "").strip() for k, v in fila.items()} for fila in csv.DictReader(f)]


def consultar(equipo):
    info = {k: v for k, v in equipo.items() if k != "clave"}
    if equipo.get("protocolo", "").lower() != "pjlink":
        info.update(estado="sin_control", detalle="Protocolo no configurado para este equipo")
        return info
    try:
        estado = pjlink(equipo["ip"], equipo["puerto"] or 4352, equipo["clave"], "%1POWR ?")
        info.update(estado=ESTADOS.get(estado, "desconocido"), detalle="")
        if equipo.get("tipo", "").lower() == "proyector":
            try:
                lamp = pjlink(equipo["ip"], equipo["puerto"] or 4352, equipo["clave"], "%1LAMP ?")
                info["horas_lampara"] = int(lamp.split()[0])
            except (ErrorPJLink, ValueError, IndexError):
                pass
    except ErrorPJLink as e:
        info.update(estado="sin_conexion", detalle=str(e))
    return info


def accionar(equipo, accion):
    if equipo.get("protocolo", "").lower() != "pjlink":
        return False, "Protocolo no configurado"
    try:
        pjlink(equipo["ip"], equipo["puerto"] or 4352, equipo["clave"],
               "%1POWR 1" if accion == "encender" else "%1POWR 0")
        return True, "OK"
    except ErrorPJLink as e:
        return False, str(e)


def registrar(cliente, equipo, accion, ok, detalle):
    with _bloqueo_bitacora:
        nuevo = not BITACORA.exists()
        with open(BITACORA, "a", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            if nuevo:
                w.writerow(["fecha", "usuario_ip", "id", "sede", "salon", "equipo", "accion", "resultado", "detalle"])
            w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"), cliente, equipo["id"], equipo["sede"],
                        equipo["salon"], equipo["equipo"], accion, "OK" if ok else "FALLO", detalle])


def leer_bitacora(n=40):
    if not BITACORA.exists():
        return []
    with open(BITACORA, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))[-n:][::-1]


# --------------------------------------------------------------- Horarios ----
HORARIOS = CARPETA / "horarios.json"
_bloqueo_horarios = threading.Lock()
HORARIOS_INICIALES = [
    {"id": "h1", "nombre": "Apagado nocturno", "accion": "apagar", "hora": "22:00",
     "dias": [0, 1, 2, 3, 4, 5], "sede": "", "salon": "", "activo": True},
]


def cargar_horarios():
    with _bloqueo_horarios:
        if not HORARIOS.exists():
            HORARIOS.write_text(json.dumps(HORARIOS_INICIALES, ensure_ascii=False, indent=2), encoding="utf-8")
        return json.loads(HORARIOS.read_text(encoding="utf-8"))


def guardar_horarios(lista):
    limpios = []
    for h in lista:
        hora = str(h.get("hora", ""))
        if (h.get("accion") not in ("encender", "apagar") or len(hora) != 5 or hora[2] != ":"
                or not hora.replace(":", "").isdigit() or int(hora[:2]) > 23 or int(hora[3:]) > 59):
            raise ValueError("Cada horario necesita acción (encender/apagar) y hora en formato HH:MM")
        dias = sorted({int(d) for d in h.get("dias", []) if 0 <= int(d) <= 6})
        if not dias:
            raise ValueError("Cada horario necesita al menos un día")
        limpios.append({"id": str(h.get("id") or f"h{int(time.time() * 1000)}"),
                        "nombre": str(h.get("nombre", "")).strip() or "Sin nombre",
                        "accion": h["accion"], "hora": hora, "dias": dias,
                        "sede": str(h.get("sede", "")), "salon": str(h.get("salon", "")),
                        "activo": bool(h.get("activo", True))})
    with _bloqueo_horarios:
        HORARIOS.write_text(json.dumps(limpios, ensure_ascii=False, indent=2), encoding="utf-8")
    return limpios


_ejecutados = set()


def ejecutar_horarios(ahora):
    """Ejecuta los horarios que coinciden con este minuto (una sola vez por minuto)."""
    minuto = ahora.strftime("%Y-%m-%d %H:%M")
    for h in cargar_horarios():
        if (not h.get("activo", True) or h["hora"] != ahora.strftime("%H:%M")
                or ahora.weekday() not in h["dias"] or (h["id"], minuto) in _ejecutados):
            continue
        _ejecutados.add((h["id"], minuto))
        equipos = [e for e in cargar_inventario()
                   if (not h["sede"] or e["sede"] == h["sede"]) and (not h["salon"] or e["salon"] == h["salon"])
                   and e.get("protocolo", "").lower() == "pjlink"]

        def uno(e, h=h):
            ok, detalle = accionar(e, h["accion"])
            registrar(f"Horario: {h['nombre']}", e, h["accion"], ok, detalle)

        with ThreadPoolExecutor(max_workers=32) as ex:
            list(ex.map(uno, equipos))
        print(f"[{minuto}] Horario '{h['nombre']}': {h['accion']} en {len(equipos)} equipos")


def programador():
    while True:
        try:
            ejecutar_horarios(datetime.now())
        except Exception as e:  # el programador nunca debe detenerse
            print("Error en horarios:", e)
        time.sleep(20)


# ------------------------------------------------------- Clases docentes ----
CLASES = CARPETA / "clases.csv"
REGISTRO_CLASES = CARPETA / "registro_clases.csv"
DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_inicio_demo = datetime.now().replace(second=0, microsecond=0)


def cargar_clases():
    if not CLASES.exists():
        return []
    with open(CLASES, encoding="utf-8-sig", newline="") as f:
        return [{k.strip(): (v or "").strip() for k, v in fila.items()} for fila in csv.DictReader(f)]


def _ventana(clase, ahora):
    """Devuelve (inicio, fin) de la clase hoy, o None si no es hoy."""
    dia = clase["dia"].lower().replace("miercoles", "miércoles").replace("sabado", "sábado")
    if dia == "demo":  # clases de demostración: siempre "en curso" desde que arranca el servidor
        inicio = _inicio_demo.replace(minute=0) if _inicio_demo.minute < 30 else _inicio_demo.replace(minute=30)
        return inicio, inicio + timedelta(hours=2)
    if dia != DIAS_SEMANA[ahora.weekday()]:
        return None
    try:
        hi = datetime.strptime(clase["hora_inicio"], "%H:%M").time()
        hf = datetime.strptime(clase["hora_fin"], "%H:%M").time()
    except ValueError:
        return None
    return datetime.combine(ahora.date(), hi), datetime.combine(ahora.date(), hf)


def clase_de_docente(documento, ahora=None):
    """Clase en curso (o que empieza en los próximos 30 min); si no hay, la siguiente de hoy."""
    ahora = ahora or datetime.now()
    nombre, candidatas = "", []
    for c in cargar_clases():
        if c["documento"] != documento:
            continue
        nombre = c["docente"]
        v = _ventana(c, ahora)
        if v and v[1] > ahora:
            candidatas.append((v[0], v[1], c))
    if not nombre:
        return None, None
    candidatas.sort(key=lambda x: x[0])
    for inicio, fin, c in candidatas:
        estado = "en_curso" if inicio - timedelta(minutes=30) <= ahora else "proxima"
        return nombre, {**c, "inicio": inicio.strftime("%H:%M"), "fin": fin.strftime("%H:%M"), "momento": estado}
    return nombre, None


def equipos_de_salon(sede, salon):
    return [e for e in cargar_inventario() if e["sede"] == sede and e["salon"] == salon]


def registrar_clase(clase, evento):
    nuevo = not REGISTRO_CLASES.exists()
    with _bloqueo_bitacora:
        with open(REGISTRO_CLASES, "a", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            if nuevo:
                w.writerow(["fecha", "evento", "id_clase", "documento", "docente", "asignatura", "grupo", "sede", "salon"])
            w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"), evento, clase["id"], clase["documento"],
                        clase["docente"], clase["asignatura"], clase["grupo"], clase["sede"], clase["salon"]])


# ------------------------------------------------------- Chat de soporte ----
CHATS = {}
REGISTRO_CHATS = CARPETA / "registro_chats.csv"
_bloqueo_chats = threading.Lock()
_contador_chats = [0]


def _guardar_mensaje(chat, m):
    nuevo = not REGISTRO_CHATS.exists()
    with open(REGISTRO_CHATS, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if nuevo:
            w.writerow(["fecha", "chat", "docente", "sede", "salon", "de", "nombre", "mensaje"])
        w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"), chat["id"], chat["docente"], chat["sede"],
                    chat["salon"], m["de"], m["nombre"], m["texto"]])


def agregar_mensaje(chat, de, nombre, texto):
    m = {"n": len(chat["mensajes"]), "de": de, "nombre": nombre, "texto": texto[:1000],
         "hora": datetime.now().strftime("%H:%M")}
    chat["mensajes"].append(m)
    chat["actualizado"] = time.time()
    _guardar_mensaje(chat, m)
    return m


def abrir_chat(clase, motivo):
    with _bloqueo_chats:
        for ch in CHATS.values():  # si ya tiene uno abierto, se reutiliza
            if ch["documento"] == clase["documento"] and ch["estado"] != "cerrado":
                return ch
        _contador_chats[0] += 1
        ch = {"id": f"CH{_contador_chats[0]:04d}", "documento": clase["documento"], "docente": clase["docente"],
              "asignatura": clase["asignatura"], "grupo": clase["grupo"], "sede": clase["sede"],
              "salon": clase["salon"], "motivo": motivo, "estado": "esperando", "asesor": "",
              "creado": datetime.now().strftime("%H:%M"), "mensajes": [], "actualizado": time.time()}
        CHATS[ch["id"]] = ch
        agregar_mensaje(ch, "docente", clase["docente"], motivo)
        agregar_mensaje(ch, "sistema", "Soporte", "Su solicitud fue enviada. Un asesor se unirá en un momento.")
    notificar("chat", f"Nuevo chat de soporte {ch['id']}",
              f"{ch['docente']} - {ch['asignatura']}, {ch['salon'] or 'sin salón'} {ch['sede']}. Motivo: {motivo[:140]}", True)
    return ch


def resumen_chat(ch):
    return {**{k: v for k, v in ch.items() if k != "mensajes"}, **{
        "ultimo": ch["mensajes"][-1]["texto"] if ch["mensajes"] else "", "total": len(ch["mensajes"])}}


# ---------------------------------------------------- Notificaciones ----
NOTIF_CONFIG = {"webhook": "", "ntfy": ""}
NOTIFICACIONES = []
_bloqueo_notif = threading.Lock()


def notificar(tipo, titulo, texto, urgente=False):
    """Avisa en la plataforma (gestores y asesores conectados) y, si está configurado, al celular."""
    with _bloqueo_notif:
        NOTIFICACIONES.append({"n": len(NOTIFICACIONES), "tipo": tipo, "titulo": titulo, "texto": texto,
                               "hora": datetime.now().strftime("%H:%M"), "urgente": urgente})
    threading.Thread(target=_notificar_externo, args=(titulo, texto, urgente), daemon=True).start()


def _notificar_externo(titulo, texto, urgente):
    import urllib.request
    envios = []
    if NOTIF_CONFIG["webhook"]:  # Teams Workflows, Google Chat, Slack...
        envios.append((NOTIF_CONFIG["webhook"], {"text": f"{titulo}: {texto}"}))
    if NOTIF_CONFIG["ntfy"]:  # notificación push al celular con la app gratuita ntfy
        destino = NOTIF_CONFIG["ntfy"]
        servidor, tema = (destino.rsplit("/", 1) if destino.startswith("http") else ("https://ntfy.sh", destino))
        envios.append((servidor, {"topic": tema, "title": titulo, "message": texto,
                                  "priority": 5 if urgente else 4, "tags": ["rotating_light" if urgente else "bell"]}))
    for url, cuerpo in envios:
        try:
            req = urllib.request.Request(url, data=json.dumps(cuerpo, ensure_ascii=False).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=8)
        except Exception as e:
            print(f"No se pudo enviar la notificación a {url}: {e}")


# ---------------------------------------------- Asesores y sus estados ----
ASESORES = CARPETA / "asesores.csv"
REGISTRO_ESTADOS = CARPETA / "registro_estados.csv"
SESIONES = {}
EVENTOS = {}  # usuario -> [(datetime, evento)]
ETIQUETAS = {"entrada": "Entrada", "pausa_manana": "Pausa mañana", "almuerzo": "Almuerzo",
             "regreso": "Regreso a disponible", "salida": "Salida"}
PERMITIDOS = {"sin_ingreso": ["entrada"], "fuera": ["entrada"], "disponible": ["pausa_manana", "almuerzo", "salida"],
              "pausa_manana": ["regreso", "salida"], "almuerzo": ["regreso", "salida"]}


def cargar_asesores():
    with open(ASESORES, encoding="utf-8-sig", newline="") as f:
        return {fila["usuario"].strip().lower(): {k: (v or "").strip() for k, v in fila.items()}
                for fila in csv.DictReader(f) if fila.get("usuario")}


def cargar_eventos_de_hoy():
    if not REGISTRO_ESTADOS.exists():
        return
    hoy = datetime.now().date()
    with open(REGISTRO_ESTADOS, encoding="utf-8-sig", newline="") as f:
        for fila in csv.DictReader(f):
            try:
                momento = datetime.strptime(fila["fecha"], "%Y-%m-%d %H:%M:%S")
            except (ValueError, KeyError):
                continue
            if momento.date() == hoy:
                EVENTOS.setdefault(fila["usuario"], []).append((momento, fila["estado"]))


def eventos_de_hoy(usuario):
    hoy = datetime.now().date()
    return [(m, e) for m, e in EVENTOS.get(usuario, []) if m.date() == hoy]


def situacion(usuario):
    ev = eventos_de_hoy(usuario)
    if not ev:
        return "sin_ingreso", None
    ultimo, momento = ev[-1][1], ev[-1][0]
    return {"entrada": "disponible", "regreso": "disponible", "salida": "fuera"}.get(ultimo, ultimo), momento


def cambiar_estado(usuario, evento):
    actual, _ = situacion(usuario)
    if evento not in PERMITIDOS.get(actual, []):
        raise ValueError(f"No puede marcar «{ETIQUETAS.get(evento, evento)}» desde el estado actual.")
    ahora = datetime.now().replace(microsecond=0)
    EVENTOS.setdefault(usuario, []).append((ahora, evento))
    a = cargar_asesores()[usuario]
    with _bloqueo_bitacora:
        nuevo = not REGISTRO_ESTADOS.exists()
        with open(REGISTRO_ESTADOS, "a", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            if nuevo:
                w.writerow(["fecha", "usuario", "nombre", "estado", "etiqueta"])
            w.writerow([ahora.strftime("%Y-%m-%d %H:%M:%S"), usuario, a["nombre"], evento, ETIQUETAS[evento]])


def resumen_asesor(usuario, datos):
    ev = eventos_de_hoy(usuario)
    estado, desde = situacion(usuario)
    minutos = {"pausa_manana": 0, "almuerzo": 0}
    for i, (m, e) in enumerate(ev):
        if e in minutos:
            fin = ev[i + 1][0] if i + 1 < len(ev) else datetime.now()
            minutos[e] += int((fin - m).total_seconds() // 60)
    entradas = [m for m, e in ev if e == "entrada"]
    salidas = [m for m, e in ev if e == "salida"]
    hoy = datetime.now().strftime("%Y-%m-%d")
    return {"usuario": usuario, "nombre": datos["nombre"], "rol": datos["rol"], "estado": estado,
            "desde": desde.strftime("%H:%M") if desde else "", "conectado": usuario in SESIONES.values(),
            "entrada": entradas[0].strftime("%H:%M") if entradas else "",
            "salida": salidas[-1].strftime("%H:%M") if salidas and estado == "fuera" else "",
            "min_pausa": minutos["pausa_manana"], "min_almuerzo": minutos["almuerzo"],
            "chats": sum(1 for c in CHATS.values() if c.get("asesor_usuario") == usuario),
            "recorridos": sum(1 for r in leer_recorridos() if r["usuario"] == usuario and r["fecha"].startswith(hoy)),
            "solicitudes": sum(1 for s in cargar_solicitudes() if s["creado_por"] == usuario and s["creado"].startswith(hoy))}


# ------------------------------------------------------- Solicitudes ----
SOLICITUDES = CARPETA / "solicitudes.json"
_bloqueo_sol = threading.Lock()
TIPOS_SOLICITUD = {"inmediata": "Inmediata", "a_demanda": "A demanda (después del recorrido)"}


def cargar_solicitudes():
    if not SOLICITUDES.exists():
        return []
    return json.loads(SOLICITUDES.read_text(encoding="utf-8"))


def _guardar_solicitudes(lista):
    SOLICITUDES.write_text(json.dumps(lista, ensure_ascii=False, indent=1), encoding="utf-8")


def crear_solicitud(datos, usuario, nombre):
    tipo = datos.get("tipo")
    descripcion = str(datos.get("descripcion", "")).strip()
    if tipo not in TIPOS_SOLICITUD or not descripcion or not datos.get("sede") or not datos.get("salon"):
        raise ValueError("Indique el tipo, la sede, el salón y la descripción de la solicitud.")
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M")
    with _bloqueo_sol:
        lista = cargar_solicitudes()
        s = {"id": f"SOL-{len(lista) + 1:04d}", "tipo": tipo, "origen": str(datos.get("origen") or "manual"),
             "sede": str(datos["sede"]), "salon": str(datos["salon"]), "docente": str(datos.get("docente", "")).strip(),
             "descripcion": descripcion[:2000], "observaciones": str(datos.get("observaciones", "")).strip()[:2000],
             "estado": "abierta", "creado": ahora, "creado_por": usuario, "creado_por_nombre": nombre,
             "historial": [{"fecha": ahora, "usuario": nombre, "estado": "abierta", "nota": "Solicitud registrada"}]}
        lista.append(s)
        _guardar_solicitudes(lista)
    titulo = "Solicitud INMEDIATA" if tipo == "inmediata" else "Solicitud a demanda"
    notificar("solicitud", f"{titulo} {s['id']}", f"{s['salon']}, {s['sede']}: {descripcion[:140]}", tipo == "inmediata")
    return s


def actualizar_solicitud(datos, nombre):
    estado, nota = datos.get("estado"), str(datos.get("nota", "")).strip()
    if estado not in ("abierta", "en_proceso", "cerrada"):
        raise ValueError("Estado no válido")
    with _bloqueo_sol:
        lista = cargar_solicitudes()
        s = next((x for x in lista if x["id"] == datos.get("id")), None)
        if not s:
            raise ValueError("Solicitud no encontrada")
        s["estado"] = estado
        s["historial"].append({"fecha": datetime.now().strftime("%Y-%m-%d %H:%M"), "usuario": nombre,
                               "estado": estado, "nota": nota})
        _guardar_solicitudes(lista)
    return s


# -------------------------------------------------------- Recorridos ----
RECORRIDOS = CARPETA / "recorridos.csv"
CHEQUEO = ["Videobeam", "Televisor", "Computador docente", "Conectividad", "Sonido", "Aseo y orden"]
CAMPOS_RECORRIDO = ["id", "fecha", "usuario", "asesor", "sede", "salon", *CHEQUEO, "docente_presente", "docente",
                    "percepcion", "novedades", "observaciones"]


def leer_recorridos(n=None):
    if not RECORRIDOS.exists():
        return []
    with open(RECORRIDOS, encoding="utf-8-sig", newline="") as f:
        filas = list(csv.DictReader(f))
    return filas[-n:][::-1] if n else filas


def guardar_recorrido(datos, usuario, nombre):
    if not datos.get("sede") or not datos.get("salon"):
        raise ValueError("Indique la sede y el salón recorrido.")
    chequeo = datos.get("chequeo", {})
    novedades = [n for n in datos.get("novedades", []) if str(n.get("descripcion", "")).strip()]
    percepcion = datos.get("percepcion")
    if percepcion not in (None, "", 1, 2, 3, 4, 5):
        raise ValueError("La percepción debe estar entre 1 y 5.")
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _bloqueo_bitacora:
        n = len(leer_recorridos()) + 1
        fila = {"id": f"REC-{n:04d}", "fecha": ahora, "usuario": usuario, "asesor": nombre,
                "sede": datos["sede"], "salon": datos["salon"],
                **{c: {"ok": "OK", "novedad": "Novedad", "na": "No aplica"}.get(chequeo.get(c), "Sin revisar") for c in CHEQUEO},
                "docente_presente": "Sí" if datos.get("docente_presente") else "No",
                "docente": str(datos.get("docente", "")).strip(), "percepcion": percepcion or "",
                "novedades": " | ".join(f"[{n.get('tipo', 'Otro')}] {str(n['descripcion']).strip()}" for n in novedades),
                "observaciones": str(datos.get("observaciones", "")).strip()}
        nuevo = not RECORRIDOS.exists()
        with open(RECORRIDOS, "a", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CAMPOS_RECORRIDO)
            if nuevo:
                w.writeheader()
            w.writerow(fila)
    if percepcion:
        registrar_percepcion("recorrido", fila["id"], fila["docente"], fila["sede"], fila["salon"], percepcion,
                             fila["observaciones"], nombre)
    if novedades:
        notificar("novedad", f"Novedades en {fila['salon']}",
                  f"{nombre} reportó {len(novedades)} novedad(es) en {fila['salon']}, {fila['sede']}: {fila['novedades'][:140]}")
    return fila


# --------------------------------------------------------- Percepción ----
PERCEPCION = CARPETA / "percepcion.csv"


def registrar_percepcion(origen, referencia, docente, sede, salon, puntaje, comentario, asesor):
    with _bloqueo_bitacora:
        nuevo = not PERCEPCION.exists()
        with open(PERCEPCION, "a", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            if nuevo:
                w.writerow(["fecha", "origen", "referencia", "docente", "sede", "salon", "puntaje", "comentario", "asesor"])
            w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"), origen, referencia, docente, sede, salon,
                        puntaje, str(comentario)[:1000], asesor])


def resumen_percepcion():
    if not PERCEPCION.exists():
        return {"total": 0, "promedio": None, "distribucion": [0] * 5, "por_origen": {}, "comentarios": []}
    with open(PERCEPCION, encoding="utf-8-sig", newline="") as f:
        filas = [r for r in csv.DictReader(f) if r["puntaje"].isdigit()]
    puntajes = [int(r["puntaje"]) for r in filas]
    por_origen = {}
    for r in filas:
        por_origen.setdefault(r["origen"], []).append(int(r["puntaje"]))
    return {"total": len(puntajes), "promedio": round(sum(puntajes) / len(puntajes), 2) if puntajes else None,
            "distribucion": [puntajes.count(i) for i in range(1, 6)],
            "satisfechos": round(100 * sum(1 for p in puntajes if p >= 4) / len(puntajes)) if puntajes else None,
            "por_origen": {k: {"n": len(v), "promedio": round(sum(v) / len(v), 2)} for k, v in por_origen.items()},
            "comentarios": [r for r in filas if r["comentario"].strip()][-15:][::-1]}


# --------------------------------------------------------------- Servidor ----
class Manejador(BaseHTTPRequestHandler):
    clave_acceso = ""
    whatsapp = ""
    telefono = ""
    opcion = ""

    def log_message(self, *a):
        pass

    def _json(self, datos, codigo=200):
        cuerpo = json.dumps(datos, ensure_ascii=False).encode()
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(cuerpo)

    def _html(self, archivo):
        cuerpo = archivo.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def _cuerpo(self):
        try:
            return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except json.JSONDecodeError:
            return {}

    def _usuario(self, gestor=False):
        """Asesor con sesión iniciada (encabezado X-Token). Si no hay sesión válida responde 401."""
        usuario = SESIONES.get(self.headers.get("X-Token", ""))
        datos = cargar_asesores().get(usuario) if usuario else None
        if not datos:
            self._json({"error": "Su sesión terminó. Ingrese de nuevo.", "sesion": False}, 401)
            return None
        if gestor and datos["rol"] != "gestor":
            self._json({"error": "Solo disponible para gestores"}, 403)
            return None
        return {**datos, "usuario": usuario}

    def _autorizado(self):
        if not self.clave_acceso or self.headers.get("X-Clave") == self.clave_acceso:
            return True
        if SESIONES.get(self.headers.get("X-Token", "")):
            return True
        self._json({"error": "Clave de acceso incorrecta"}, 401)
        return False

    def do_GET(self):
        ruta = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(ruta.query).items()}
        p = ruta.path
        if p in ("/", "/index.html"):
            self._html(PANEL)
        elif p == "/docente":
            self._html(CARPETA / "docente.html")
        elif p == "/asesor":
            self._html(CARPETA / "asesor.html")
        elif p == "/api/config":
            self._json({"requiere_clave": bool(self.clave_acceso), "whatsapp": self.whatsapp,
                        "telefono": self.telefono, "opcion": self.opcion})
        elif p == "/api/estado":
            if self._autorizado():
                with ThreadPoolExecutor(max_workers=32) as ex:
                    self._json({"equipos": list(ex.map(consultar, cargar_inventario())),
                                "hora": datetime.now().strftime("%H:%M:%S")})
        elif p == "/api/horarios":
            if self._autorizado():
                self._json({"horarios": cargar_horarios()})
        elif p == "/api/bitacora":
            if self._autorizado():
                self._json({"registros": leer_bitacora()})
        elif p == "/api/docente/salon":
            with ThreadPoolExecutor(max_workers=16) as ex:
                self._json({"equipos": list(ex.map(consultar, equipos_de_salon(q.get("sede", ""), q.get("salon", ""))))})
        elif p == "/api/chat":  # mensajes nuevos de un chat (docente o asesor)
            ch = CHATS.get(q.get("id", ""))
            if not ch:
                return self._json({"error": "Chat no encontrado"}, 404)
            desde = int(q.get("desde", 0) or 0)
            self._json({"chat": resumen_chat(ch), "mensajes": ch["mensajes"][desde:]})
        elif p == "/api/chats":  # bandeja del asesor
            if self._usuario():
                lista = sorted(CHATS.values(), key=lambda c: (c["estado"] == "cerrado", -c["actualizado"]))
                self._json({"chats": [resumen_chat(c) for c in lista]})
        elif p == "/api/asesor/yo":
            u = self._usuario()
            if u:
                self._json(resumen_asesor(u["usuario"], u))
        elif p == "/api/notificaciones":
            if self._usuario():
                desde = int(q.get("desde", 0) or 0)
                self._json({"notificaciones": NOTIFICACIONES[desde:], "total": len(NOTIFICACIONES)})
        elif p == "/api/salones":
            if self._usuario():
                salones = {}
                for e in cargar_inventario():
                    salones.setdefault(e["sede"], [])
                    if e["salon"] not in salones[e["sede"]]:
                        salones[e["sede"]].append(e["salon"])
                self._json({"salones": salones, "chequeo": CHEQUEO})
        elif p == "/api/solicitudes":
            if self._usuario():
                self._json({"solicitudes": cargar_solicitudes()[::-1]})
        elif p == "/api/recorridos":
            if self._usuario():
                self._json({"recorridos": leer_recorridos(60)})
        elif p == "/api/equipo":
            if self._usuario(gestor=True):
                self._json({"asesores": [resumen_asesor(u, d) for u, d in cargar_asesores().items()],
                            "etiquetas": ETIQUETAS})
        elif p == "/api/percepcion":
            if self._usuario(gestor=True):
                self._json(resumen_percepcion())
        else:
            self._json({"error": "No encontrado"}, 404)

    def do_POST(self):
        p = urlparse(self.path).path
        datos = self._cuerpo()

        # ---- Vista docente (no pide clave del panel; se identifica con su documento)
        if p == "/api/docente/ingresar":
            doc = str(datos.get("documento", "")).strip()
            nombre, clase = clase_de_docente(doc)
            if not nombre:
                return self._json({"error": "No encontramos ese documento en la programación de clases."}, 404)
            abierto = next((c["id"] for c in CHATS.values() if c["documento"] == doc and c["estado"] != "cerrado"), "")
            return self._json({"docente": nombre, "clase": clase, "chat_abierto": abierto})
        if p in ("/api/docente/iniciar", "/api/docente/finalizar"):
            nombre, clase = clase_de_docente(str(datos.get("documento", "")))
            if not clase or clase["id"] != datos.get("clase"):
                return self._json({"error": "La clase ya no está disponible. Vuelva a ingresar."}, 400)
            accion = "encender" if p.endswith("iniciar") else "apagar"
            registrar_clase(clase, "inicio" if accion == "encender" else "fin")

            def ejecutar(e):
                ok, detalle = accionar(e, accion)
                registrar(f"Docente: {nombre}", e, accion, ok, detalle)
                return {"id": e["id"], "equipo": e["equipo"], "ok": ok, "detalle": detalle}

            with ThreadPoolExecutor(max_workers=16) as ex:
                return self._json({"resultados": list(ex.map(ejecutar, equipos_de_salon(clase["sede"], clase["salon"])))})
        if p == "/api/chat/abrir":
            nombre, clase = clase_de_docente(str(datos.get("documento", "")))
            if not nombre:
                return self._json({"error": "Documento no válido"}, 400)
            clase = clase or {"id": "", "documento": datos.get("documento"), "docente": nombre,
                              "asignatura": "Sin clase en este momento", "grupo": "", "sede": "", "salon": ""}
            motivo = str(datos.get("motivo", "")).strip() or "Necesito asistencia técnica"
            return self._json({"chat": resumen_chat(abrir_chat(clase, motivo))})
        if p == "/api/chat/enviar":
            ch = CHATS.get(datos.get("id", ""))
            texto = str(datos.get("texto", "")).strip()
            if not ch or not texto or ch["estado"] == "cerrado":
                return self._json({"error": "No se pudo enviar el mensaje"}, 400)
            if datos.get("de") == "asesor":
                u = self._usuario()
                if not u:
                    return
                if u["rol"] != "gestor" and situacion(u["usuario"])[0] != "disponible":
                    return self._json({"error": "Marque su entrada o regrese de la pausa para atender chats."}, 409)
                asesor = u["nombre"]
                if ch["estado"] == "esperando":
                    ch["estado"], ch["asesor"], ch["asesor_usuario"] = "atendiendo", asesor, u["usuario"]
                    agregar_mensaje(ch, "sistema", "Soporte", f"{asesor} se unió a la conversación.")
                return self._json({"mensaje": agregar_mensaje(ch, "asesor", asesor, texto)})
            if datos.get("documento") != ch["documento"]:
                return self._json({"error": "Este chat no le pertenece"}, 403)
            return self._json({"mensaje": agregar_mensaje(ch, "docente", ch["docente"], texto)})
        if p == "/api/chat/derivar":  # el docente continúa la conversación por WhatsApp institucional
            ch = CHATS.get(datos.get("id", ""))
            if not ch or datos.get("documento") != ch["documento"]:
                return self._json({"error": "Chat no encontrado"}, 404)
            if ch["estado"] != "cerrado":
                agregar_mensaje(ch, "sistema", "Soporte", "El docente continuó la conversación por WhatsApp institucional.")
                ch["estado"], ch["canal"] = "cerrado", "whatsapp"
            return self._json({"chat": resumen_chat(ch)})
        if p == "/api/chat/cerrar":
            ch = CHATS.get(datos.get("id", ""))
            if not ch:
                return self._json({"error": "Chat no encontrado"}, 404)
            if datos.get("de") == "asesor" and not self._usuario():
                return
            if datos.get("de") != "asesor" and datos.get("documento") != ch["documento"]:
                return self._json({"error": "Este chat no le pertenece"}, 403)
            if ch["estado"] != "cerrado":
                quien = "el asesor" if datos.get("de") == "asesor" else "el docente"
                agregar_mensaje(ch, "sistema", "Soporte", f"La conversación fue cerrada por {quien}.")
                ch["estado"] = "cerrado"
            return self._json({"chat": resumen_chat(ch)})

        # ---- Percepción desde el chat (la responde el docente al cerrar la conversación)
        if p == "/api/percepcion":
            ch = CHATS.get(datos.get("id", ""))
            puntaje = datos.get("puntaje")
            if not ch or datos.get("documento") != ch["documento"] or puntaje not in (1, 2, 3, 4, 5):
                return self._json({"error": "Calificación no válida"}, 400)
            if ch.get("calificado"):
                return self._json({"ok": True})
            ch["calificado"] = puntaje
            registrar_percepcion("chat", ch["id"], ch["docente"], ch["sede"], ch["salon"], puntaje,
                                 str(datos.get("comentario", "")).strip(), ch.get("asesor", ""))
            return self._json({"ok": True})

        # ---- Asesores: ingreso, estados, solicitudes y recorridos
        if p == "/api/asesor/ingresar":
            usuario = str(datos.get("usuario", "")).strip().lower()
            a = cargar_asesores().get(usuario)
            if not a or a["clave"] != str(datos.get("clave", "")):
                return self._json({"error": "Usuario o clave incorrectos"}, 401)
            token = secrets.token_urlsafe(24)
            SESIONES[token] = usuario
            return self._json({"token": token, **resumen_asesor(usuario, a), "etiquetas": ETIQUETAS,
                               "notificaciones_total": len(NOTIFICACIONES)})
        if p == "/api/asesor/salir":
            SESIONES.pop(self.headers.get("X-Token", ""), None)
            return self._json({"ok": True})
        if p == "/api/asesor/estado":
            u = self._usuario()
            if not u:
                return
            try:
                cambiar_estado(u["usuario"], datos.get("estado"))
            except ValueError as e:
                return self._json({"error": str(e)}, 409)
            return self._json(resumen_asesor(u["usuario"], u))
        if p in ("/api/solicitudes", "/api/solicitudes/actualizar", "/api/recorridos"):
            u = self._usuario()
            if not u:
                return
            if u["rol"] != "gestor" and situacion(u["usuario"])[0] != "disponible":
                return self._json({"error": "Marque su entrada (o regrese de la pausa) para registrar información."}, 409)
            try:
                if p == "/api/solicitudes":
                    return self._json({"solicitud": crear_solicitud(datos, u["usuario"], u["nombre"])})
                if p == "/api/solicitudes/actualizar":
                    return self._json({"solicitud": actualizar_solicitud(datos, u["nombre"])})
                return self._json({"recorrido": guardar_recorrido(datos, u["usuario"], u["nombre"])})
            except ValueError as e:
                return self._json({"error": str(e)}, 400)

        # ---- Panel administrativo
        if p == "/api/horarios":
            if not self._autorizado():
                return
            try:
                return self._json({"horarios": guardar_horarios(datos.get("horarios", []))})
            except (ValueError, TypeError) as e:
                return self._json({"error": str(e)}, 400)
        if p != "/api/accion":
            return self._json({"error": "No encontrado"}, 404)
        if not self._autorizado():
            return
        accion, ids = datos.get("accion"), set(datos.get("ids", []))
        if accion not in ("encender", "apagar") or not ids:
            return self._json({"error": "Indique la acción y al menos un equipo"}, 400)
        equipos = [e for e in cargar_inventario() if e["id"] in ids]
        cliente = datos.get("usuario") or self.client_address[0]

        def ejecutar(e):
            ok, detalle = accionar(e, accion)
            registrar(cliente, e, accion, ok, detalle)
            return {"id": e["id"], "ok": ok, "detalle": detalle}

        with ThreadPoolExecutor(max_workers=32) as ex:
            self._json({"resultados": list(ex.map(ejecutar, equipos))})


class Servidor(ThreadingHTTPServer):
    # En Windows, reutilizar la dirección dejaría arrancar dos paneles en el mismo puerto
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


# -------------------------------------------------------------- Simulador ----
def _simular_equipo(puerto, clave, falla=False):
    """Equipo PJLink falso en 127.0.0.1 para probar sin hardware."""
    estado = {"p": "0" if falla else random.choice(["0", "1"]), "hasta": 0, "destino": None, "lamp": random.randint(200, 4800)}

    def actual():
        if estado["destino"] and time.time() >= estado["hasta"]:
            estado["p"], estado["destino"] = estado["destino"], None
        return estado["p"]

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name != "nt":  # en Windows esta opción permitiría duplicar puertos
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", puerto))
    srv.listen(8)
    while True:
        c, _ = srv.accept()
        with c:
            c.settimeout(5)
            aleatorio = f"{random.getrandbits(32):08x}"
            c.sendall(f"PJLINK 1 {aleatorio}\r".encode() if clave else b"PJLINK 0\r")
            try:
                linea = _leer_linea(c)
            except OSError:
                continue
            if clave:
                esperado = hashlib.md5((aleatorio + clave).encode()).hexdigest()
                if not linea.startswith(esperado):
                    c.sendall(b"PJLINK ERRA\r")
                    continue
                linea = linea[32:]
            cmd = linea[2:6]
            p = actual()
            if linea.endswith("?"):
                val = p if cmd == "POWR" else (f"{estado['lamp']} {1 if p == '1' else 0}" if cmd == "LAMP" else "ERR1")
            elif cmd == "POWR":
                pedido = linea.split()[-1]
                if falla and pedido == "1":
                    val = "ERR4"
                elif p in ("2", "3"):
                    val = "ERR3"
                else:
                    if pedido != p:
                        estado["p"] = "3" if pedido == "1" else "2"
                        estado["destino"], estado["hasta"] = pedido, time.time() + 4
                    val = "OK"
            else:
                val = "ERR1"
            c.sendall(f"%1{cmd}={val}\r".encode())


def preparar_simulacion():
    global INVENTARIO
    equipos = cargar_inventario()
    controlables = [e["id"] for e in equipos if e["protocolo"].lower() == "pjlink"]
    fuera_de_red = controlables[-1]   # simula un equipo desconectado
    con_falla = controlables[-3]      # simula un videobeam con lámpara dañada
    for i, e in enumerate(equipos):
        e["ip"], e["puerto"] = "127.0.0.1", str(14352 + i)
        if e["protocolo"].lower() == "pjlink" and e["id"] != fuera_de_red:
            threading.Thread(target=_simular_equipo, args=(14352 + i, e["clave"], e["id"] == con_falla),
                             daemon=True).start()
    print(f"Simulación: {fuera_de_red} queda fuera de red y {con_falla} falla al encender")
    INVENTARIO = CARPETA / "inventario_simulado.csv"
    with open(INVENTARIO, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(equipos[0].keys()))
        w.writeheader()
        w.writerows(equipos)
    time.sleep(0.3)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Panel de control de equipos de salones (PJLink)")
    ap.add_argument("--puerto", type=int, default=8080)
    ap.add_argument("--host", default="0.0.0.0", help="0.0.0.0 = accesible desde otros PC de la red")
    ap.add_argument("--clave-acceso", default="", help="Clave que se pedirá al abrir el panel")
    ap.add_argument("--simular", action="store_true", help="Probar con equipos falsos en este PC")
    ap.add_argument("--abrir", action="store_true", help="Abrir el panel en el navegador al iniciar")
    ap.add_argument("--whatsapp", default="573219295847",
                    help="Número de WhatsApp institucional con indicativo de país, sin + ni espacios")
    ap.add_argument("--telefono", default="2970200", help="Línea telefónica de soporte que se muestra primero en el chat")
    ap.add_argument("--opcion", default="2", help="Opción del menú telefónico")
    ap.add_argument("--ntfy", default="", help="Tema de ntfy (o URL completa) para avisos push al celular del gestor")
    ap.add_argument("--webhook-chat", default="", help="URL de webhook del chat institucional (Teams, Google Chat...)")
    args = ap.parse_args()
    if args.simular:
        preparar_simulacion()
        print("Modo simulación: equipos falsos creados en 127.0.0.1")
    Manejador.clave_acceso = args.clave_acceso
    NOTIF_CONFIG["webhook"], NOTIF_CONFIG["ntfy"] = args.webhook_chat, args.ntfy.strip()
    Manejador.telefono, Manejador.opcion = args.telefono, args.opcion
    cargar_eventos_de_hoy()
    Manejador.whatsapp = "".join(c for c in args.whatsapp if c.isdigit())
    threading.Thread(target=programador, daemon=True).start()
    servidor = None
    for puerto in range(args.puerto, args.puerto + 20):   # si el puerto está ocupado, prueba el siguiente
        try:
            servidor = Servidor((args.host, puerto), Manejador)
            break
        except OSError:
            print(f"El puerto {puerto} está ocupado, probando el siguiente...")
    if not servidor:
        raise SystemExit("No se encontró un puerto libre. Cierre otras ventanas del panel e intente de nuevo.")
    url = f"http://localhost:{puerto}"
    print(f"Panel administrativo:  {url}")
    print(f"Vista del docente:     {url}/docente")
    print(f"Consola del asesor:    {url}/asesor   (usuarios en asesores.csv)")
    print("No cierre esta ventana mientras use el panel. Para detenerlo presione Ctrl + C.")
    if args.abrir:
        import webbrowser
        paginas = [url, url + "/docente", url + "/asesor"] if args.simular else [url]
        threading.Timer(1, lambda: [webbrowser.open(x) for x in paginas]).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("Panel detenido.")
