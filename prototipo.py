"""Clínicas Odontológicas (Flask + HTML), con los datos en Neon (PostgreSQL en la nube).

Necesita:  pip install -r requirements.txt
Variables: DATABASE_URL (cadena de conexión de Neon), SECRET_KEY, el almacenamiento de las fotos (ALMACEN_*, ver
           abajo) y, opcionales, CLAVE_INICIAL y SITIO
Ejecutar:  python prototipo.py   (crea las tablas si no existen)
"""
import atexit
import base64
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import re
import secrets
import threading
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import boto3
import click
import psycopg
from botocore.config import Config
from flask import (Flask, Response, abort, flash, g, redirect, render_template, request,
                   send_file, session, url_for)
from PIL import Image, ImageOps
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from reportlab.graphics import renderSVG
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from werkzeug.security import check_password_hash as _revisar, generate_password_hash as _cifrar

# Cuentas iniciales: dos por cada tipo y una de la Facultad. Se crean una sola vez en la base de datos.
# El modelo pide correo y, al estudiante, su año de la carrera; la Facultad los corrige en la ficha de la cuenta
CUENTAS_INICIALES = {"00000001": ("Dra. Grace Mendoza", "profesor", None),
                     "00000004": ("Dr. Gustavo Rivas", "profesor", None),
                     "00000002": ("Grace Alvarado", "estudiante", 1),
                     "00000005": ("Gabriel Espinoza", "estudiante", 1),
                     "00000007": ("Gina Saavedra", "facultad", None)}
# Se guarda cifrada, nunca en texto plano. El repositorio es publico: en Fly no hay clave por defecto y, sin
# CLAVE_INICIAL, las cuentas iniciales no se crean. "uam2026" solo vale en la computadora de desarrollo y en las pruebas
CLAVE_INICIAL = os.environ.get("CLAVE_INICIAL") or (None if "FLY_APP_NAME" in os.environ else "uam2026")
CORREO_PENDIENTE = "@correo-pendiente.uam"  # correo provisional de una cuenta que todavía no tiene el suyo
# Dirección pública del sistema: es la que va en el QR de las clases, para que abra desde el celular del
# estudiante aunque el profesor tenga el sistema abierto en otra dirección (por ejemplo, localhost)
SITIO = os.environ.get("SITIO", "https://clinicas-odontologicas-uam.fly.dev").rstrip("/")
ROLES = {"profesor": "Profesor", "estudiante": "Estudiante", "facultad": "Facultad"}
# Pestanas de cada rol: (nombre, endpoint). La bitacora la revisan el profesor y la Facultad
MENUS = {"estudiante": [("Inicio", "menu"), ("Mis pacientes", "pacientes"), ("Mis citas", "citas"), ("Clínicas", "salas"),
                        ("Materiales", "materiales"), ("Requisitos", "control"), ("Estado de cuenta", "estado_de_cuenta"),
                        ("Comentarios", "comentarios")],
         # El profesor supervisa: sus clases, las citas y tratamientos de sus estudiantes y sus requisitos
         "profesor": [("Inicio", "menu"), ("Mis grupos", "clases"), ("Pacientes", "pacientes"), ("Citas", "citas"),
                      ("Clínicas", "salas"), ("Requisitos", "control"), ("Bitácora", "bitacora"),
                      ("Comentarios", "comentarios")],
         "facultad": [("Inicio", "menu"), ("Pacientes", "pacientes"), ("Citas", "citas"), ("Clínicas", "salas"),
                      ("Tarifario", "tarifario"), ("Inventario", "inventario"), ("Cuentas", "administrar_cuentas"),
                      ("Grupos", "clases"), ("Requisitos", "control"), ("Estado de cuenta", "estado_de_cuenta"),
                      ("Comentarios", "comentarios"), ("Bitácora", "bitacora")]}
QUE_HACE = {"estudiante": ["Entrar al grupo de su profesor con el código QR que él le da",
                           "Registrar a sus pacientes y la razón por la que vienen",
                           "Agendar sus citas (las aprueba su profesor), confirmarlas, reprogramarlas o cancelarlas",
                           "Marcar si el paciente llegó a su cita o no se presentó",
                           "Subir las fotos del paciente, llenar el odontograma y pedir la revisión del profesor",
                           "Llenar la historia clínica y anotar el plan de tratamiento por fases",
                           "Pedir materiales a proveeduría",
                           "Recoger la firma del paciente en el consentimiento informado e imprimirlo",
                           "Ver su estado de cuenta e imprimir el comprobante de cada práctica realizada",
                           "Entregar impreso el formato de requisitos firmado por el docente"],
            "profesor": ["Generar los códigos QR con los que sus estudiantes entran a sus grupos",
                         "Aprobar a los pacientes que registra cada estudiante o rechazarlos con una observación",
                         "Aprobar las citas que agendan sus estudiantes, o agendarlas él mismo (ya aprobadas)",
                         "Aprobar los tratamientos que realizan sus estudiantes",
                         "Aprobar el odontograma o devolverlo con lo que hay que corregir",
                         "Firmar en el formato de requisitos los tratamientos que realizan sus estudiantes",
                         "Revisar la bitácora del sistema"],
            "facultad": ["Crear, corregir y desactivar las cuentas, crear los grupos y sus subgrupos y repartir a los estudiantes",
                         "Entregar los materiales que piden los estudiantes y llevar las entradas y salidas del inventario",
                         "Administrar las clínicas, el tarifario y resolver las fallas reportadas",
                         "Llevar el estado de cuenta de cada estudiante y registrar sus pagos en caja",
                         "Cambiar un paciente de estudiante con el resumen del trabajo del anterior",
                         "Ver todo lo que pasa en el sistema y revisar la bitácora"]}

# Odontograma: numeracion FDI, como se ven de frente al paciente: 32 permanentes y 20 temporales (de leche)
ARRIBA = [*range(18, 10, -1), *range(21, 29)]
ABAJO = [*range(48, 40, -1), *range(31, 39)]
TEMPORALES_ARRIBA = [*range(55, 50, -1), *range(61, 66)]
TEMPORALES_ABAJO = [*range(85, 80, -1), *range(71, 76)]
PERMANENTES = set(ARRIBA + ABAJO)
DIENTES = PERMANENTES | set(TEMPORALES_ARRIBA + TEMPORALES_ABAJO)
# Estado del diente entero (dientes.estado) -> como se muestra. Lo de cada cara va aparte (HALLAZGOS_CARA)
ESTADOS = {"sano": "Sano", "endodoncia": "Endodoncia", "corona": "Corona", "implante": "Implante",
           "fractura": "Fractura", "extraccion": "Extracción indicada", "ausente": "Ausente",
           "caries": "Caries extensa (toda la corona)", "obturado": "Obturado (toda la corona)",
           "pilar_puente": "Pilar de puente", "mantenedor": "Soporte de mantenedor de espacio",
           "espacio": "Espacio a mantener"}
# Los que en el odontograma de la Facultad (UAM-F0-001) van en rojo si son necesidad y en azul si ya se hicieron:
# cómo se llaman ya hechos (dientes.hecho)
EFECTUADOS = {"ausente": "Diente repuesto", "extraccion": "Extracción efectuada", "corona": "Corona efectuada",
              "pilar_puente": "Pilar de puente efectuado", "mantenedor": "Soporte de mantenedor de espacio efectuado",
              "espacio": "Espacio mantenido"}
# Modelo de abreviaturas de la Facultad: van en el recuadro de cada diente (dientes.abreviaturas)
ABREVIATURAS = {"Ag": "Amalgama", "Ba": "Banda", "Br": "Bracket", "C": "Caries", "Ce": "Cemento", "Co": "Corona",
                "Fi": "Fístula", "Fd": "Fractura de dentina", "Fe": "Fractura de esmalte", "Fp": "Fractura penetrante",
                "In": "Incrustación", "Mb": "Mancha blanca", "Mm": "Mancha marrón", "Mt": "Mancha traslúcida",
                "Mc": "Mantenedor de espacio", "Pm": "Perno muñón", "Pr": "Prótesis", "Rr": "Resto radicular",
                "Se": "Sellador", "R": "Resina", "Sp": "Surco profundo", "Sr": "Surco remineralizado",
                "Tc": "Tratamiento de conducto"}
# Lo hallado en una cara del diente (caras.hallazgo): rojo lo que hay que tratar, azul lo ya tratado
HALLAZGOS_CARA = {"caries": "Caries", "obturado": "Obturación", "sellante": "Sellante"}
SUPERFICIES = {"oclusal": "Oclusal", "mesial": "Mesial", "distal": "Distal", "vestibular": "Vestibular",
               "lingual": "Lingual"}
# Ciclo de vida de una cita (RF11): de cada estado activo, a cuales puede pasar. Las demas ya no cambian
ESTADOS_CITA = {"programada": "Programada", "confirmada": "Confirmada", "atendida": "Atendida",
                "cancelada": "Cancelada", "no_asistio": "No se presentó"}
ACTIVAS = ("programada", "confirmada")
SIGUIENTE = {"programada": ("confirmada", "atendida", "no_asistio", "cancelada"),
             "confirmada": ("atendida", "no_asistio", "cancelada")}
COLOR_CITA = {"programada": "", "confirmada": "verde", "atendida": "verde", "cancelada": "tenue", "no_asistio": "rojo"}
# Horario de la clínica (lo exige la base): lunes a sábado de 07:00 a 16:00; una cita dura hasta 4 horas
APERTURA, CIERRE = "07:00", "16:00"
DURACIONES = (30, 45, 60, 90, 120, 180, 240)  # minutos que se pueden elegir para una cita
FASES = {"urgencia": "Urgencia", "basica": "Básica", "rehabilitacion": "Rehabilitación", "mantenimiento": "Mantenimiento"}
TIPOS_FALLA = {"equipo": "Equipo", "electricidad": "Electricidad", "agua": "Agua", "mobiliario": "Mobiliario",
               "limpieza": "Limpieza", "otro": "Otro"}
AREAS = ("Diagnóstico", "Periodoncia", "Operatoria", "Endodoncia", "Cirugía", "Prótesis", "Odontopediatría", "Otra")
SEXOS = {"F": "Femenino", "M": "Masculino"}
TIPOS_FOTO = {"intraoral": "Intraoral", "extraoral": "Extraoral", "radiografia": "Radiografía"}
METODOS_PAGO = {"efectivo": "Efectivo", "tarjeta": "Tarjeta", "transferencia": "Transferencia"}
# Campos de la historia clinica (RF05) que van en la tabla historias: columna -> como se muestra.
# La fecha de nacimiento y el sexo son datos del paciente (tabla pacientes) y se llenan en el mismo formulario
HISTORIA = {"direccion": "Dirección", "emergencia_nombre": "Contacto de emergencia",
            "emergencia_telefono": "Teléfono de emergencia", "antecedentes": "Antecedentes médicos",
            "alergias": "Alergias", "medicamentos": "Medicamentos que toma",
            "antecedentes_odontologicos": "Antecedentes odontológicos", "presion": "Presión arterial",
            "examen_extraoral": "Examen extraoral", "examen_intraoral": "Examen intraoral",
            "diagnostico": "Diagnóstico"}
DEL_PACIENTE = {"nacimiento": "Fecha de nacimiento", "sexo": "Sexo"}
# Para marcarla completa (RF05) estos no pueden quedar vacios: si no hay alergias se escribe "Ninguna"
HISTORIA_COMPLETA = ("nacimiento", "sexo", "emergencia_nombre", "emergencia_telefono", "antecedentes", "alergias",
                     "medicamentos", "presion", "examen_intraoral", "diagnostico")
IMAGEN_MAXIMA = 5 * 1024 * 1024  # RNF09: fotos JPG o PNG de hasta 5 MB
PIXELES_MAXIMOS = 40_000_000  # de una foto subida, para que no llene la memoria al abrirla
FIRMA_MAXIMA = 300_000  # caracteres de la firma dibujada (PNG en base64); una normal pesa unos 20 000
REVISIONES = {"": "Sin pedir", "pedida": "Pedida, esperando al profesor", "aprobada": "Aprobada",
              "devuelta": "Devuelta para corregir"}

# El esquema de la base (modelo de datos v15 y sus extensiones) esta en base-de-datos/esquema.sql
ESQUEMA = (Path(__file__).parent / "base-de-datos" / "esquema.sql").read_text(encoding="utf-8")
MIGRAR_V15 = (Path(__file__).parent / "base-de-datos" / "migrar-v14-a-v15.sql").read_text(encoding="utf-8")
# Modelo v16 (odontograma por caras, periodontograma y subgrupos): se corre en cada despliegue, no cambia nada si ya esta
MODELO_V16 = (Path(__file__).parent / "base-de-datos" / "modelo-v16.sql").read_text(encoding="utf-8")
# Modelo v17 (los formatos en papel de la Facultad: estado de cuenta, requisitos, odontograma UAM-F0-001...), igual
MODELO_V17 = (Path(__file__).parent / "base-de-datos" / "modelo-v17.sql").read_text(encoding="utf-8")
# Los 153 municipios de Nicaragua con las coordenadas de su cabecera (de Wikidata), para anotar en la bitacora el
# municipio desde donde se entro sin mandar la ubicacion a ningun servicio de afuera (ver municipio_de)
with open(Path(__file__).parent / "base-de-datos" / "municipios-de-nicaragua.csv", encoding="utf-8", newline="") as _f:
    MUNICIPIOS = [(m["municipio"], m["departamento"], float(m["latitud"]), float(m["longitud"]))
                  for m in csv.DictReader(_f)]

app = Flask(__name__)
# Sin SECRET_KEY las sesiones se pierden al reiniciar, pero nunca quedan firmadas con una clave conocida
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex()
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE="FLY_APP_NAME" in os.environ,
                  # Las computadoras de la clinica son compartidas: la sesion se cierra tras 15 min sin uso (RNF05)
                  PERMANENT_SESSION_LIFETIME=timedelta(minutes=15),
                  # la foto presencial de un celular pesa unos MB; se achica antes de guardarla
                  MAX_CONTENT_LENGTH=12_000_000)

# Al vencer los 15 min el navegador borra la sesion y el servidor ya no sabe que alguien habia entrado. Esta marca
# (sin datos) queda al entrar: si llega sin sesion, la pantalla de entrada explica por que se cerro
HUBO_SESION = "hubo_sesion"

def marcar_sesion(respuesta):
    respuesta.set_cookie(HUBO_SESION, "1", httponly=True, samesite="Lax", secure=app.config["SESSION_COOKIE_SECURE"])
    return respuesta

FORMATO = "%d/%m/%Y"  # las fechas se muestran como dd/mm/aaaa; se eligen en el calendario
MANAGUA = timezone(timedelta(hours=-6))  # Nicaragua no cambia de horario; el servidor esta en UTC
GRUPOS = {1: "Clínicas pregrado", 2: "Clínicas posgrado"}  # valor de salas.en_sala
# Las salas reales, según el plano del edificio: pregrado tiene 30 unidades (3 filas de 10) y posgrado 20
# (columnas de 7, 7 y 6). Se numeran seguidas: de la 1 a la 30 pregrado y de la 31 a la 50 posgrado
PREGRADO, POSGRADO = 30, 20
MOTIVO_MAXIMO = 500  # caracteres del motivo de una clinica que no funciona
OBSERVACIONES_MAXIMO = 1000  # caracteres de las observaciones de un formato (odontograma, evaluación...)
RECIBO_MAXIMO = 40  # caracteres del numero de recibo
FALLOS_MAXIMOS, MINUTOS_BLOQUEO = 5, 15  # tras 5 claves equivocadas seguidas la cuenta espera 15 min
CLAVE_MINIMA = 8  # caracteres de la contraseña que la Facultad le pone a una cuenta
CODIGOS_MAXIMO, DIAS_MAXIMO = 200, 30  # de una clase: cuántos códigos QR se generan a la vez y cuánto duran
CIF_MAXIMO, NOMBRE_MAXIMO = 20, 80  # caracteres de lo que escribe el estudiante al registrarse
FOTO_LADO = 1600  # pixeles del lado mas largo de la foto presencial guardada
DIAS = {1: "Lunes", 2: "Martes", 3: "Miércoles", 4: "Jueves", 5: "Viernes", 6: "Sábado"}  # turnos.dia (ISO)
PERIODO = re.compile(r"\d{4}-(I|II|III)")  # periodo de una clase, por ejemplo 2026-II
ANIOS = range(1, 7)  # año de la carrera
CORREO = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


_conexiones = []
_candado_conexiones = threading.Lock()

def bd():
    """Una conexion a Neon por peticion. Se toman de un grupo que las reutiliza: abrir una nueva en cada pagina
    (con su cifrado TLS) era lo mas lento con muchos usuarios a la vez (RNF02)."""
    if "bd" not in g:
        with _candado_conexiones:  # el grupo se crea en cada proceso de gunicorn, al primer uso
            if not _conexiones:
                _conexiones.append(ConnectionPool(
                    os.environ["DATABASE_URL"], min_size=1, max_size=4, check=ConnectionPool.check_connection,
                    kwargs={"autocommit": True, "row_factory": dict_row,
                            "prepare_threshold": None}))  # el pooler de Neon no admite sentencias preparadas
                atexit.register(_conexiones[0].close)  # al terminar un comando (crear-tablas) se cierra en orden
        g.bd = _conexiones[0].getconn()
    return g.bd

@app.teardown_appcontext
def cerrar_bd(_):
    if (conexion := g.pop("bd", None)) is not None:
        _conexiones[0].putconn(conexion)

# Cada clave cifrada con scrypt usa 32 MB de memoria mientras se calcula. Con muchos entrando a la vez (al empezar
# un turno) la maquina de 512 MB se quedaba sin memoria; de a dos por proceso alcanza y no se cae (RNF02)
_claves = threading.BoundedSemaphore(2)

def cifrar(clave):
    with _claves:
        return _cifrar(clave)

def clave_correcta(cifrada, clave):
    with _claves:
        return _revisar(cifrada, clave)

# Con un CIF que no existe tambien se revisa una clave (esta, que no es de nadie): asi la respuesta tarda lo mismo
# y no delata que cuentas existen
CLAVE_DE_RELLENO = _cifrar(secrets.token_hex())

# Ademas del bloqueo de cada cuenta, un tope de claves equivocadas por IP: sin el, se podria probar una clave
# comun en cientos de CIF sin bloquear ninguno. Es alto porque las computadoras de la clinica salen por la misma IP
FALLOS_POR_IP, MINUTOS_POR_IP = 50, 10
_fallos_ip = {}  # ponytail: en memoria y por proceso (2 de gunicorn: el tope real es el doble); a la base si hay varias maquinas
_candado_ip = threading.Lock()

def ip_frenada(ip, sumar=False):
    """True si desde esa IP hubo FALLOS_POR_IP intentos fallidos en los ultimos minutos. Con sumar anota uno mas."""
    ahora = datetime.now().timestamp()
    with _candado_ip:
        recientes = [t for t in _fallos_ip.pop(ip, []) if ahora - t < MINUTOS_POR_IP * 60] + ([ahora] if sumar else [])
        if recientes:
            _fallos_ip[ip] = recientes
        return len(recientes) >= FALLOS_POR_IP

DEMASIADOS_DESDE_LA_RED = f"Demasiados intentos fallidos desde esta red. Espere {MINUTOS_POR_IP} minutos."

def sql(consulta, *args):
    # Sin argumentos no se buscan marcadores: asi un % escrito en la consulta (o en esquema.sql) es un % normal
    return bd().execute(consulta, args or None)


def crear_tablas():
    with app.app_context():
        if "FLY_APP_NAME" in os.environ and not ALMACEN["bucket"]:
            # En Fly el disco se borra en cada reinicio: sin un almacenamiento de verdad las fotos se perderian.
            # Fallar aqui detiene el despliegue y la version anterior sigue funcionando
            raise SystemExit("Falta configurar el almacenamiento de fotos: ALMACEN_BUCKET, ALMACEN_ENDPOINT,"
                             " ALMACEN_ID y ALMACEN_CLAVE (fly secrets set ...).")
        if "FLY_APP_NAME" in os.environ and not os.environ.get("SECRET_KEY"):
            # Sin ella cada proceso de gunicorn firma las sesiones con otra clave y los usuarios salen al azar
            raise SystemExit("Falta SECRET_KEY (fly secrets set SECRET_KEY=...).")
        if modelo_anterior():
            # Fallar aqui detiene el despliegue: la base se pasa al modelo nuevo a proposito, nunca sola
            raise SystemExit("La base tiene el modelo de datos anterior a la v14. Pásela con"
                             " migraciones/migrar_al_modelo_v14.py en una rama nueva de Neon y use esa rama.")
        if not sql("SELECT to_regclass('clases') AS t").fetchone()["t"]:
            with bd().transaction():  # el esquema entero o nada
                sql(ESQUEMA)
        elif modelo_v14():
            with bd().transaction():  # v14 -> v15 entero o nada; si falla, el despliegue se detiene
                sql(MIGRAR_V15)
            print("Modelo de datos pasado de v14 a v15 (tabla inscripciones).")
        with bd().transaction():
            sql(MODELO_V16)
            sql(MODELO_V17)
        if not CLAVE_INICIAL:
            print("CLAVE_INICIAL no está configurada: no se crean las cuentas iniciales.")
        for cif, (nombre, rol, anio) in CUENTAS_INICIALES.items() if CLAVE_INICIAL else ():
            sql("INSERT INTO cuentas (cif, nombre, correo, anio, rol, clave_hash) VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (cif) DO NOTHING", cif, nombre, cif + CORREO_PENDIENTE, anio, rol, cifrar(CLAVE_INICIAL))
        # Las clínicas se crean una sola vez: 30 de pregrado y 20 de posgrado, como en el plano del edificio
        if not sql("SELECT 1 FROM salas LIMIT 1").fetchone():
            with bd().transaction():
                for n in range(1, PREGRADO + POSGRADO + 1):
                    sql("INSERT INTO salas (nombre, en_sala) VALUES (%s, %s)", f"Clínica {n}", 1 if n <= PREGRADO else 2)

def modelo_anterior():
    """True si la base es del modelo anterior al v14 (cuentas sin columna id)."""
    return bool(sql("SELECT 1 FROM information_schema.tables t WHERE t.table_schema = current_schema()"
                    " AND t.table_name = 'cuentas' AND NOT EXISTS (SELECT 1 FROM information_schema.columns c"
                    " WHERE c.table_schema = t.table_schema AND c.table_name = 'cuentas' AND c.column_name = 'id')"
                    ).fetchone())

def modelo_v14():
    """True si la base es del modelo v14: la clase del estudiante es una columna de cuentas (cuentas.clase_id)."""
    return bool(sql("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()"
                    " AND table_name = 'cuentas' AND column_name = 'clase_id'").fetchone())

@app.cli.command("crear-tablas")
def crear_tablas_cli():
    crear_tablas()


# RNF07: respaldo diario propio. Neon solo deja volver 6 horas atras en el plan gratis y no programa copias,
# asi que la maquina respaldo-diario de Fly corre `flask --app prototipo respaldar` cada dia (documentacion/operacion/respaldos.md).
# El respaldo es un .zip con cada tabla en formato COPY y va al mismo almacen privado de las fotos.
RESPALDOS_GUARDADOS = 30  # ponytail: arma el .zip en memoria; pasar a archivo temporal si la base pasa de ~100 MB

def tablas_en_orden():
    """Las tablas de la base, cada una despues de las que referencia, para poder cargarlas en ese orden.
    Las llaves diferibles (si hubiera) se revisan al final de la carga y no cuentan para el orden."""
    from graphlib import TopologicalSorter
    orden = TopologicalSorter({t["tablename"]: set() for t in sql(
        "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")})
    for r in sql("SELECT conrelid::regclass::text AS hija, confrelid::regclass::text AS madre FROM pg_constraint"
                 " WHERE contype = 'f' AND connamespace = current_schema()::regnamespace AND conrelid <> confrelid"
                 " AND NOT condeferrable"):
        orden.add(r["hija"], r["madre"])
    return list(orden.static_order())

def columnas_de(tabla):
    return [c["column_name"] for c in sql("SELECT column_name FROM information_schema.columns WHERE table_schema ="
                                          " current_schema() AND table_name = %s ORDER BY ordinal_position", tabla)]

@app.cli.command("respaldar")
def respaldar():
    import zipfile
    archivo = io.BytesIO()
    orden = tablas_en_orden()
    with zipfile.ZipFile(archivo, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("orden.json", json.dumps({t: columnas_de(t) for t in orden}))
        with bd().transaction(), bd().cursor() as cur:  # una sola foto de la base, aunque alguien escriba
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            for t in orden:
                with cur.copy(f'COPY "{t}" TO STDOUT') as copia:
                    z.writestr(f"{t}.copy", b"".join(bytes(b) for b in copia))
    nombre = f"respaldos/{datetime.now(MANAGUA):%Y-%m-%d_%H%M}.zip"
    if ALMACEN["bucket"]:
        s3().put_object(Bucket=ALMACEN["bucket"], Key=nombre, Body=archivo.getvalue())
        viejos = sorted(o["Key"] for o in s3().list_objects_v2(Bucket=ALMACEN["bucket"], Prefix="respaldos/")
                        .get("Contents", []))[:-RESPALDOS_GUARDADOS]
        for clave in viejos:
            s3().delete_object(Bucket=ALMACEN["bucket"], Key=clave)
    else:
        (CARPETA_LOCAL / nombre).parent.mkdir(parents=True, exist_ok=True)
        (CARPETA_LOCAL / nombre).write_bytes(archivo.getvalue())
    print(f"Respaldo guardado: {nombre} ({len(archivo.getvalue()) // 1024} KB, {len(orden)} tablas)")

@app.cli.command("restaurar")
@click.argument("nombre")
def restaurar(nombre):
    """Carga un respaldo en la base de DATABASE_URL, que tiene que estar vacia (una rama nueva de Neon)."""
    import zipfile
    if sql("SELECT to_regclass('cuentas') AS t").fetchone()["t"] and sql("SELECT 1 FROM cuentas LIMIT 1").fetchone():
        raise SystemExit("Esa base ya tiene datos. Restaure en una rama nueva y vacía de Neon, nunca encima de otra.")
    if ALMACEN["bucket"]:
        datos = s3().get_object(Bucket=ALMACEN["bucket"], Key=nombre)["Body"].read()
    else:
        datos = (CARPETA_LOCAL / nombre).read_bytes()
    if not sql("SELECT to_regclass('clases') AS t").fetchone()["t"]:
        sql(ESQUEMA)  # las tablas de esta version del sistema, vacias
    with bd().transaction():  # y lo de los modelos v16 y v17, si falta
        sql(MODELO_V16)
        sql(MODELO_V17)
    with zipfile.ZipFile(io.BytesIO(datos)) as z, bd().transaction(), bd().cursor() as cur:
        # Los datos ya pasaron las reglas cuando se guardaron: las reglas automaticas no se repiten al cargarlos
        cur.execute("SET LOCAL clinicas.restaurando = 'si'")
        orden = json.loads(z.read("orden.json"))
        cur.execute("TRUNCATE " + ", ".join(f'"{t}"' for t in orden) + " RESTART IDENTITY CASCADE")
        v14 = "clase_id" in orden.get("cuentas", [])  # respaldo hecho antes de la v15
        if v14:
            cur.execute("ALTER TABLE cuentas ADD COLUMN clase_id int")  # solo mientras se carga
        for t, cols in orden.items():
            with cur.copy(f'COPY "{t}" ({", ".join(chr(34) + c + chr(34) for c in cols)}) FROM STDIN') as copia:
                copia.write(z.read(f"{t}.copy"))
        if v14:  # la clase de cada estudiante pasa a ser su inscripcion
            cur.execute("INSERT INTO inscripciones (estudiante_id, clase_id) SELECT id, clase_id FROM cuentas"
                        " WHERE clase_id IS NOT NULL")
            cur.execute("ALTER TABLE cuentas DROP COLUMN clase_id")
            orden["inscripciones"] = []
        # Los numeros automaticos siguen despues del ultimo que habia
        for s in cur.execute("SELECT table_name AS t, column_name AS c FROM information_schema.columns WHERE"
                             " table_schema = current_schema() AND column_default LIKE 'nextval%'").fetchall():
            cur.execute(f'SELECT setval(pg_get_serial_sequence(%s, %s), coalesce((SELECT max("{s["c"]}") FROM'
                        f' "{s["t"]}"), 0) + 1, false)', (s["t"], s["c"]))
    cuantas = {t: sql(f'SELECT count(*) AS n FROM "{t}"').fetchone()["n"] for t in orden}
    print(f"Restaurado {nombre}: " + ", ".join(f"{t} {n}" for t, n in cuantas.items()))


def hoy():
    return datetime.now(MANAGUA).date().isoformat()

def dmy(iso):
    """2026-10-28 -> 28/10/2026, el formato que se usa aqui."""
    try:
        return datetime.strptime(iso, "%Y-%m-%d").strftime(FORMATO)
    except (ValueError, TypeError):
        return iso or ""

def cedula_nica(texto):
    """Cédula nicaragüense 000-000000-0000A (RNF08), con o sin guiones; None si no lo es. Los 6 del medio
    son la fecha de nacimiento (ddmmaa), así que tienen que ser una fecha."""
    t = re.sub(r"[\s-]", "", (texto or "").upper())
    if not re.fullmatch(r"\d{13}[A-Z]", t):
        return None
    try:
        datetime.strptime(t[3:9], "%d%m%y")
    except ValueError:
        return None
    return f"{t[:3]}-{t[3:9]}-{t[9:]}"

def telefono_nica(texto):
    """Teléfono de 8 dígitos (RNF08), con o sin espacios, guiones o +505. '' si se deja en blanco; None si no sirve."""
    t = re.sub(r"[\s-]", "", texto or "")
    if t.startswith("+505"):
        t = t[4:]
    return t if re.fullmatch(r"\d{8}", t) or t == "" else None

def sin_signos(cedula):
    """La cédula solo con números y letras, para comparar una escrita con guiones con otra sin ellos."""
    return re.sub(r"[^0-9A-Z]", "", (cedula or "").upper())

def error_de_paciente(form, pid=None):
    """Por qué no se pueden guardar los datos del paciente; None si se pueden. Deja la cédula y el teléfono
    con el formato de siempre."""
    if not form["nombre"] or not form["cedula"]:
        return "El nombre y la cédula del paciente son obligatorios."
    cedula, telefono = cedula_nica(form["cedula"]), telefono_nica(form["telefono"])
    if not cedula:
        return "La cédula debe tener el formato 000-000000-0000A (los 6 números del medio son la fecha de nacimiento)."
    if telefono is None:
        return "El teléfono debe tener 8 dígitos."
    form["cedula"], form["telefono"] = cedula, telefono
    otro = sql("SELECT eliminado_en FROM pacientes WHERE regexp_replace(upper(cedula), '[^0-9A-Z]', '', 'g') = %s"
               " AND id <> %s", sin_signos(cedula), pid or 0).fetchone()
    if form.get("expediente") and sql("SELECT 1 FROM pacientes WHERE expediente = %s AND id <> %s",
                                      form["expediente"], pid or 0).fetchone():
        return "Ese número de expediente ya es de otro paciente."
    if otro and otro["eliminado_en"]:
        return "Esa cédula es de un paciente eliminado. Pida a la Facultad que lo restaure."
    if otro:
        return "Ya existe otro paciente con esa cédula." if pid else "Ya existe un paciente con esa cédula."
    return None

def rango_cita(fecha, hora, minutos):
    """(inicio, fin) de una cita con fecha aaaa-mm-dd, hora HH:MM y duracion en minutos; None si no se entiende."""
    try:
        inicio = datetime.strptime(f"{fecha} {hora}", "%Y-%m-%d %H:%M").replace(tzinfo=MANAGUA)
    except ValueError:
        return None
    return (inicio, inicio + timedelta(minutes=minutos)) if minutos in DURACIONES else None

def error_de_cita(rango, sala_id, paciente_id, estudiante_id, cita_id=None):
    """Por qué no se puede agendar la cita en ese rango (inicio, fin); None si se puede. Lo mismo que exige la
    base (horario de la clínica, clínica y paciente sin dos citas a la vez), con un mensaje claro, y además que el
    estudiante no tenga otra cita encimada y que caiga en sus turnos (RF10). Las citas canceladas o a las que el
    paciente no llegó no cuentan, y al reprogramar tampoco la cita misma (cita_id)."""
    if not rango:
        return "Elija la fecha en el calendario, la hora y cuánto dura la cita."
    inicio, fin = rango
    if inicio < datetime.now(MANAGUA):
        return "No se pueden agendar citas en una fecha u hora que ya pasó."
    if inicio.isoweekday() == 7 or inicio.strftime("%H:%M") < APERTURA or fin.strftime("%H:%M") > CIERRE             or fin.date() != inicio.date():
        return f"La clínica atiende de lunes a sábado, de {APERTURA} a {CIERRE}: la cita tiene que caer en ese horario."
    sala = sql("SELECT nombre, habilitada FROM salas WHERE id = %s", sala_id).fetchone()
    if not sala:
        return "Elija la clínica."
    if not sala["habilitada"]:
        return "Esa clínica no está habilitada."
    otra = ("SELECT 1 FROM citas c WHERE c.estado IN ('programada', 'confirmada', 'atendida') AND c.id <> %s"
            " AND tstzrange(c.inicio, c.fin) && tstzrange(%s, %s) AND ")
    if sql(otra + "c.sala_id = %s", cita_id or 0, inicio, fin, sala_id).fetchone():
        return f"La {sala['nombre']} ya está ocupada a esa hora."
    if sql(otra + "c.paciente_id = %s", cita_id or 0, inicio, fin, paciente_id).fetchone():
        return "El paciente ya tiene otra cita a esa hora."
    if sql(otra + "c.estudiante_id = %s", cita_id or 0, inicio, fin, estudiante_id).fetchone():
        return "El estudiante ya tiene otra cita a esa hora con otro paciente."
    turnos = turnos_de(estudiante_id)
    if turnos and not any(t["dia"] == inicio.isoweekday() and t["desde"] <= inicio.time() and fin.time() <= t["hasta"]
                          for t in turnos):
        return "Esa hora está fuera de los turnos clínicos del estudiante: " + ", ".join(
            f"{DIAS[t['dia']]} de {t['desde']:%H:%M} a {t['hasta']:%H:%M}" for t in turnos) + "."
    return None

def turnos_de(estudiante_id):
    """RF10: los turnos clinicos del estudiante, por dia y hora."""
    return sql("SELECT * FROM turnos WHERE estudiante_id = %s ORDER BY dia, desde", estudiante_id).fetchall()

# Las citas con su fecha, hora y clinica a la vista (la base guarda inicio y fin con su zona horaria)
CITAS = ("SELECT c.*, to_char(c.inicio AT TIME ZONE 'America/Managua', 'YYYY-MM-DD') AS fecha,"
         " to_char(c.inicio AT TIME ZONE 'America/Managua', 'HH24:MI') AS hora,"
         " to_char(c.fin AT TIME ZONE 'America/Managua', 'HH24:MI') AS hora_fin,"
         " (extract(epoch FROM c.fin - c.inicio) / 60)::int AS minutos, s.nombre AS sala"
         " FROM citas c JOIN salas s ON s.id = c.sala_id")

app.jinja_env.filters["dmy"] = dmy
app.jinja_env.globals["GRUPOS"] = GRUPOS


def tipo_de_diente(d):
    """La forma con que se dibuja el diente: los temporales del 4 y el 5 son molares."""
    u = d % 10
    return "incisivo" if u <= 2 else "canino" if u == 3 else "molar" if u >= 6 or d > 50 else "premolar"

def mesial_a_la_derecha(d):
    """En el dibujo, de frente al paciente, la cara mesial mira a la linea media: a la derecha en su lado derecho."""
    return d // 10 in (1, 4, 5, 8)

def nombre_de_cara(d, cara):
    """Oclusal se llama incisal en los dientes de adelante; lingual se llama palatina en los de arriba."""
    if cara == "oclusal" and d % 10 <= 3:
        return "Incisal"
    if cara == "lingual" and d // 10 in (1, 2, 5, 6):
        return "Palatina"
    return SUPERFICIES[cara]

def resumen_del_diente(d, estado, caras, nota="", hecho=False, abreviaturas=()):
    """El diente en palabras, por ejemplo «Endodoncia · caries en oclusal y mesial · Tc · nota»."""
    nombre = EFECTUADOS[estado] if hecho and estado in EFECTUADOS else ESTADOS[estado]
    partes = [nombre] if estado != "sano" or not (caras or abreviaturas) else []
    for hallazgo, nombre in HALLAZGOS_CARA.items():
        en = [nombre_de_cara(d, c).lower() for c in SUPERFICIES if caras.get(c) == hallazgo]
        if en:
            partes.append(f"{nombre.lower()} en " + (", ".join(en[:-1]) + " y " + en[-1] if len(en) > 1 else en[0]))
    texto = " · ".join(partes + ([" ".join(abreviaturas)] if abreviaturas else []) + ([nota] if nota else []))
    return texto[:1].upper() + texto[1:]

def cpo_de(dientes, caras):
    """Índice CPO-D de los dientes permanentes: C cariados (sin tratar), P perdidos (ausentes o con extracción
    indicada o hecha) y O obturados sin caries. dientes = {diente: fila}, caras = {diente: {cara: hallazgo}}."""
    c = p = o = 0
    for d in PERMANENTES:
        f = dientes.get(d) or {}
        estado, en_caras = f.get("estado", "sano"), set(caras.get(d, {}).values())
        if estado in ("ausente", "extraccion"):
            p += 1
        elif estado == "caries" or "caries" in en_caras:
            c += 1
        elif estado == "obturado" or "obturado" in en_caras or (estado == "corona" and f.get("hecho")):
            o += 1
    return {"c": c, "p": p, "o": o, "cpo": c + p + o}

def caras_de(pid):
    """{diente: {cara: hallazgo}} del odontograma del paciente."""
    caras = {}
    for c in sql("SELECT diente, cara, hallazgo FROM caras WHERE paciente_id = %s", pid):
        caras.setdefault(c["diente"], {})[c["cara"]] = c["hallazgo"]
    return caras

def dientes_de(pid):
    """{diente: fila} del odontograma vigente del paciente (el de tratamiento)."""
    return {f["diente"]: f for f in sql("SELECT diente, estado, nota, hecho, abreviaturas FROM dientes"
                                        " WHERE paciente_id = %s", pid)}

app.jinja_env.globals.update(tipo_de_diente=tipo_de_diente, mesial_a_la_derecha=mesial_a_la_derecha,
                             nombre_de_cara=nombre_de_cara, resumen_del_diente=resumen_del_diente)
app.jinja_env.globals["MANAGUA"] = MANAGUA

def whatsapp(nombre, telefono, cita):
    """RF12: enlace de WhatsApp con el recordatorio escrito, para que el estudiante lo envie con un toque.
    El envio automatico necesitaria una cuenta de WhatsApp Business API; esto funciona sin ella."""
    if not telefono:
        return ""
    texto = (f"Hola, {nombre}. Le recordamos su cita en las Clínicas Odontológicas de la UAM el {dmy(cita['fecha'])}"
             f" a las {cita['hora']}" + (f" en la {cita['sala']}" if cita["sala"] else "") + ". ¿Nos confirma que viene?")
    return f"https://wa.me/505{telefono}?text={urllib.parse.quote(texto)}"

app.jinja_env.globals["whatsapp"] = whatsapp

# RF12: recordatorio automatico con la API oficial de WhatsApp (Cloud API de Meta). Lo corre cada hora la
# maquina recordatorios de Fly: `flask --app prototipo recordar` (ver documentacion/operacion/recordatorios-whatsapp.md)
HORARIO_RECORDATORIOS = (8, 18)  # solo se envia de 8:00 a 18:00 de Managua

def enviar_whatsapp(telefono, variables, cita_id):
    """Envia la plantilla aprobada en Meta, con sus dos botones de respuesta (asistira / no podra). Cada boton
    lleva el numero de la cita, para saber a cual responde el paciente. Lanza una excepcion si Meta lo rechaza."""
    botones = [{"type": "button", "sub_type": "quick_reply", "index": str(i),
                "parameters": [{"type": "payload", "payload": f"{accion}:{cita_id}"}]}
               for i, accion in enumerate(("asistira", "no_asistira"))]
    return _a_whatsapp({"messaging_product": "whatsapp", "to": f"505{telefono}", "type": "template",
                        "template": {"name": os.environ["WHATSAPP_PLANTILLA"], "language": {"code": "es"},
                                     "components": [{"type": "body", "parameters": [{"type": "text", "text": v}
                                                                                    for v in variables]}]
                                     + botones}})

# RF12: aviso inmediato al paciente cuando el estudiante le agenda o reprograma una cita. Usa la plantilla
# cita_agendada aprobada en Meta: "Hola, {{1}}. Su cita en las Clinicas Odontologicas de la UAM quedo agendada
# para el {{2}} a las {{3}} en {{4}}. Si necesita cambiarla, responda a este mensaje."
PLANTILLA_AGENDADA = os.environ.get("WHATSAPP_PLANTILLA_AGENDADA", "cita_agendada")

def enviar_aviso_cita(telefono, variables):
    return _a_whatsapp({"messaging_product": "whatsapp", "to": f"505{telefono}", "type": "template",
                        "template": {"name": PLANTILLA_AGENDADA, "language": {"code": "es"},
                                     "components": [{"type": "body", "parameters": [{"type": "text", "text": v}
                                                                                    for v in variables]}]}})

def avisar_cita(p, fecha, hora, sala, que):
    """Manda el aviso si el paciente tiene telefono y WhatsApp esta configurado. Si Meta falla, la cita ya quedo
    guardada: solo se anota que el aviso no salio."""
    if not (p["telefono"] and os.environ.get("WHATSAPP_TOKEN") and os.environ.get("WHATSAPP_NUMERO_ID")):
        return
    cuando = f"{dmy(fecha)} a las {hora}"
    try:
        enviar_aviso_cita(p["telefono"], [p["nombre"].split()[0], dmy(fecha), hora, sala or "la clínica"])
        hecho = f"Aviso por WhatsApp a {p['nombre']}: cita {que} para el {cuando}"
    except Exception as e:  # noqa: BLE001 - la cita no depende del aviso
        app.logger.warning("No se pudo avisar la cita por WhatsApp: %s", e)
        hecho = f"No se pudo avisar por WhatsApp a {p['nombre']} de su cita del {cuando}"
    anotar_sistema(hecho)

def anotar_sistema(accion):
    """Bitacora de lo que hace el sistema solo (recordatorios y respuestas por WhatsApp): sin cuenta."""
    sql("INSERT INTO bitacora (cif_registrado, accion) VALUES ('SISTEMA', %s)", accion)

def responder_whatsapp(telefono, texto):
    """Respuesta de texto al paciente. Va dentro de las 24 h en que el paciente escribio, sin plantilla."""
    return _a_whatsapp({"messaging_product": "whatsapp", "to": telefono, "type": "text", "text": {"body": texto}})

def _a_whatsapp(cuerpo):
    pedido = urllib.request.Request(
        f"https://graph.facebook.com/v25.0/{os.environ['WHATSAPP_NUMERO_ID']}/messages",
        data=json.dumps(cuerpo).encode(), method="POST",
        headers={"Authorization": f"Bearer {os.environ['WHATSAPP_TOKEN']}", "Content-Type": "application/json"})
    with urllib.request.urlopen(pedido, timeout=15) as r:
        return json.load(r)["messages"][0]["id"]

@app.cli.command("recordar")
def recordar():
    if not all(os.environ.get(v) for v in ("WHATSAPP_TOKEN", "WHATSAPP_NUMERO_ID", "WHATSAPP_PLANTILLA")):
        print("WhatsApp no está configurado: faltan WHATSAPP_TOKEN, WHATSAPP_NUMERO_ID y WHATSAPP_PLANTILLA.")
        return
    ahora = datetime.now(MANAGUA)
    if not HORARIO_RECORDATORIOS[0] <= ahora.hour < HORARIO_RECORDATORIOS[1]:
        print(f"Fuera del horario de envío ({ahora:%H:%M}).")
        return
    manana = (ahora + timedelta(days=1)).date().isoformat()
    # Solo las citas ya aprobadas por el profesor: una pendiente todavia puede no realizarse
    citas = sql("SELECT * FROM (" + CITAS + ") c JOIN (SELECT id AS pid, nombre AS paciente, telefono FROM pacientes"
                " WHERE coalesce(telefono, '') <> '' AND eliminado_en IS NULL AND finalizado_en IS NULL) p"
                " ON p.pid = c.paciente_id WHERE c.fecha = %s AND c.estado = 'programada' AND c.aprobado_en IS NOT NULL"
                " AND c.recordada_en IS NULL ORDER BY c.inicio", manana).fetchall()
    enviados = 0
    for c in citas:
        try:
            enviar_whatsapp(c["telefono"], [c["paciente"], dmy(c["fecha"]), c["hora"], c["sala"]],
                            c["id"])
        except Exception as e:  # noqa: BLE001 - uno que falla no detiene a los demas; la proxima hora se reintenta
            print(f"No se pudo enviar el recordatorio de la cita {c['id']}: {e}")
            continue
        sql("UPDATE citas SET recordada_en = now() WHERE id = %s", c["id"])
        anotar_sistema(f"Recordatorio automático por WhatsApp a {c['paciente']} de su cita del {dmy(c['fecha'])} a las {c['hora']}")
        enviados += 1
    print(f"Recordatorios enviados: {enviados} de {len(citas)}.")


# RF12: el bot de WhatsApp. Ademas de los botones del recordatorio, contesta lo que escriba el paciente con un
# menu numerado. Solo trabaja con las citas que ya agendo el estudiante: no agenda citas nuevas
UBICACION = os.environ.get("CLINICA_UBICACION") or (
    "Clínicas Odontológicas de la Universidad Americana (UAM), Managua. Se atiende de lunes a sábado, en los turnos"
    " de su estudiante. Le pedimos llegar 10 minutos antes de su cita.")
MENU_BOT = ("Responda con un número:\n1. Ver mis próximas citas\n2. Confirmar mi próxima cita\n"
            "3. No podré asistir a mi próxima cita\n4. Ubicación y horario\n5. Que mi estudiante me contacte")
NO_REGISTRADO = ("Hola. Este número no está registrado en las Clínicas Odontológicas de la UAM. Si es paciente,"
                 " pídale a su estudiante que anote este número en su expediente.")

def cuando_es(c, con_paciente=False):
    texto = f"{dmy(c['fecha'])} a las {c['hora']} en la {c['sala']}"
    return texto + (f" ({c['paciente']})" if con_paciente else "")

def cita_por_whatsapp(cita_id, telefono, estados):
    """La cita, si es del paciente de ese telefono, esta en uno de esos estados y no ha pasado."""
    return sql("SELECT c.*, p.nombre AS paciente FROM (" + CITAS + ") c JOIN pacientes p ON p.id = c.paciente_id"
               " WHERE c.id = %s AND '505' || p.telefono = %s AND c.estado = ANY(%s) AND c.fecha >= %s"
               " AND p.eliminado_en IS NULL", cita_id, telefono, list(estados), hoy()).fetchone()

def confirmar_por_whatsapp(c):
    if not c["aprobado_en"]:  # la base no deja confirmar una cita que el profesor todavia no aprueba
        return (f"Su cita del {cuando_es(c)} todavía espera la aprobación del profesor. Cuando la apruebe se la"
                " recordaremos por aquí.")
    sql("UPDATE citas SET estado = 'confirmada' WHERE id = %s", c["id"])
    anotar_sistema(f"{c['paciente']} confirmó su cita del {cuando_es(c)} por WhatsApp")
    return f"Gracias. Su cita del {cuando_es(c)} quedó confirmada."

def cancelar_por_whatsapp(c):
    sql("UPDATE citas SET estado = 'cancelada', motivo_cancelacion = %s WHERE id = %s",
        "El paciente avisó por WhatsApp que no podrá asistir", c["id"])
    anotar_sistema(f"{c['paciente']} avisó que no podrá asistir a su cita del {cuando_es(c)} por WhatsApp")
    return f"Gracias por avisar. Su cita del {cuando_es(c)} quedó cancelada; su estudiante le contactará para darle otra."

def preguntar_whatsapp(telefono, texto, botones):
    """Mensaje con botones de respuesta (hasta 3, de hasta 20 letras). Va dentro de las 24 h, sin plantilla."""
    return _a_whatsapp({"messaging_product": "whatsapp", "to": telefono, "type": "interactive", "interactive": {
        "type": "button", "body": {"text": texto},
        "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t}} for i, t in botones]}}})

def atender_whatsapp(m):
    """Lo que contesta el bot a un mensaje del paciente. Devuelve el texto, o None si no hay que contestar."""
    de = m.get("from", "")
    # Lo que toco: un boton del recordatorio (plantilla) o uno de los que manda el bot (interactivo)
    boton = ((m.get("button") or {}).get("payload")
             or ((m.get("interactive") or {}).get("button_reply") or {}).get("id") or "")
    accion, _, cita_id = boton.partition(":")
    if accion in ("asistira", "no_asistira", "cancelar") and cita_id.isdigit():
        # Los botones del recordatorio solo valen mientras la cita esta Programada; el bot tambien cancela confirmadas
        c = cita_por_whatsapp(int(cita_id), de, ACTIVAS if accion == "cancelar" else ("programada",))
        if not c:
            return None
        return confirmar_por_whatsapp(c) if accion == "asistira" else cancelar_por_whatsapp(c)
    # Un mismo telefono puede ser de varios pacientes (una madre y sus hijos): se atienden todos juntos
    suyos = sql("SELECT id, nombre, estudiante_id FROM pacientes WHERE telefono <> '' AND '505' || telefono = %s"
                " AND eliminado_en IS NULL AND finalizado_en IS NULL ORDER BY id", de).fetchall()
    if not suyos:
        return NO_REGISTRADO
    varios = len(suyos) > 1
    escrito = (m.get("text") or {}).get("body", "") if m.get("type") == "text" else ""
    opcion = re.match(r"\s*([1-5])\b", escrito)
    opcion = opcion.group(1) if opcion else ""
    if not opcion:  # un saludo, una pregunta, un audio o el boton "No, mantenerla": se muestra el menu
        saludo = "Hola" if varios else f"Hola, {suyos[0]['nombre'].split()[0]}"
        return f"{saludo}. Soy el asistente de las Clínicas Odontológicas de la UAM.\n{MENU_BOT}"
    if opcion == "4":
        return UBICACION
    if opcion == "5":
        for p in suyos:  # uno pendiente por paciente: escribir 5 varias veces no lo repite
            if sql("INSERT INTO pedidos_contacto (paciente_id) SELECT %s WHERE NOT EXISTS (SELECT 1 FROM"
                   " pedidos_contacto WHERE paciente_id = %s AND atendido_en IS NULL) RETURNING id",
                   p["id"], p["id"]).fetchone():
                anotar_sistema(f"{p['nombre']} pidió por WhatsApp que su estudiante le contacte")
        quienes = ", ".join(sorted({nombre_de(p["estudiante_id"]) for p in suyos}))
        return f"Listo. Le avisamos a su estudiante ({quienes}) para que le contacte."
    proximas = sql("SELECT c.*, p.nombre AS paciente FROM (" + CITAS + ") c JOIN pacientes p ON p.id = c.paciente_id"
                   " WHERE c.paciente_id = ANY(%s) AND c.estado = ANY(%s) AND c.fecha >= %s ORDER BY c.inicio",
                   [p["id"] for p in suyos], list(ACTIVAS), hoy()).fetchall()
    if not proximas:
        return ("No tiene citas próximas. Si necesita una, responda 5 y su estudiante le contactará.\n" + MENU_BOT)
    if opcion == "1":
        return "Sus próximas citas:\n" + "\n".join(f"- {cuando_es(c, varios)}: {ESTADOS_CITA[c['estado']].lower()}"
                                                   for c in proximas[:5])
    c = proximas[0]
    if opcion == "2":
        if c["estado"] == "confirmada":
            return f"Su cita del {cuando_es(c, varios)} ya está confirmada. ¡Le esperamos!"
        return confirmar_por_whatsapp(c)
    # Opcion 3: antes de cancelar se pregunta, con botones
    preguntar_whatsapp(de, f"¿Seguro que no podrá asistir a su cita del {cuando_es(c, varios)}?",
                       [(f"cancelar:{c['id']}", "Sí, cancelarla"), ("menu", "No, mantenerla")])
    return None


@app.route("/whatsapp", methods=["GET", "POST"])
def whatsapp_respuestas():
    """RF12: Meta avisa aqui de cada mensaje que el paciente le escribe al numero de la clinica: los botones del
    recordatorio y lo que conversa con el bot (ver atender_whatsapp)."""
    if request.method == "GET":  # Meta comprueba la direccion una vez, al configurarla
        verificar = os.environ.get("WHATSAPP_VERIFICAR", "")
        if verificar and request.args.get("hub.mode") == "subscribe" and                 hmac.compare_digest(request.args.get("hub.verify_token", ""), verificar):
            return request.args.get("hub.challenge", "")
        abort(403)
    # Solo se acepta lo que firma Meta con el secreto de la app: nadie mas puede confirmar o cancelar citas
    secreto = os.environ.get("WHATSAPP_SECRETO", "").encode()
    firma = "sha256=" + hmac.new(secreto, request.get_data(), hashlib.sha256).hexdigest()
    if not secreto or not hmac.compare_digest(request.headers.get("X-Hub-Signature-256", ""), firma):
        abort(403)
    datos = request.get_json(silent=True) or {}
    mensajes = [m for e in datos.get("entry", []) for c in e.get("changes", [])
                for m in c.get("value", {}).get("messages", [])]
    for m in mensajes:
        try:
            respuesta = atender_whatsapp(m)
            if respuesta:
                responder_whatsapp(m["from"], respuesta)
        except Exception as e:  # noqa: BLE001 - lo que ya se guardo queda; un mensaje que falla no frena a los demas
            app.logger.warning("No se pudo atender un mensaje de WhatsApp: %s", e)
    return "ok"  # siempre 200: si no, Meta reenvia el mismo mensaje


@app.route("/contactos/<int:kid>", methods=["POST"])
def contacto_atendido(kid):
    """RF12: el estudiante marca que ya contacto al paciente que lo pidio por WhatsApp."""
    yo = quien()[0]
    fila = sql("UPDATE pedidos_contacto k SET atendido_en = now(), atendido_por_id = %s FROM pacientes p WHERE k.id = %s"
               " AND p.id = k.paciente_id AND p.estudiante_id = %s AND k.atendido_en IS NULL RETURNING p.nombre",
               yo, kid, yo).fetchone()
    if fila:
        anotar(f"Contactó a {fila['nombre']}, que lo pidió por WhatsApp")
    return redirect(url_for("menu"))

def monto(texto):
    """'1250.5' -> Decimal('1250.50'); None si no es un monto valido (cabe en numeric(10, 2))."""
    try:
        m = Decimal((texto or "").strip())
    except InvalidOperation:
        return None
    return m.quantize(Decimal("0.01")) if m.is_finite() and 0 <= m < 10**8 else None

def cordobas(m):
    return f"C$ {m:,.2f}"

app.jinja_env.filters["cordobas"] = cordobas

def foto_jpeg(archivo):
    """La foto subida, derecha, achicada y en JPEG; None si no es una imagen."""
    try:
        datos = archivo.read(IMAGEN_MAXIMA + 1)
        if len(datos) > IMAGEN_MAXIMA:
            return None
        with Image.open(io.BytesIO(datos)) as imagen:
            if imagen.format not in ("JPEG", "MPO", "PNG"):  # MPO: JPEG de algunas camaras
                return None
            # Un PNG de 5 MB puede decir que mide 170 millones de pixeles y al abrirlo llenar la memoria de la
            # maquina (512 MB). El tamano se lee sin descomprimir; 40 MP alcanzan para la camara de cualquier celular
            if imagen.width * imagen.height > PIXELES_MAXIMOS:
                return None
            imagen = ImageOps.exif_transpose(imagen).convert("RGB")  # el celular guarda la foto girada
            imagen.thumbnail((FOTO_LADO, FOTO_LADO))
            salida = io.BytesIO()
            imagen.save(salida, "JPEG", quality=85)
            return salida.getvalue()
    except (OSError, ValueError, AttributeError, Image.DecompressionBombError):  # sin archivo o no es imagen
        return None

# Las fotos presenciales y las de los recibos no van dentro de la base de datos, que crecia con cada imagen:
# se suben a un almacenamiento de archivos compatible con S3 (por ejemplo el Object Storage de Neon,
# Cloudflare R2 o AWS S3) y la base guarda solo su direccion, en la columna url. El bucket es privado: una foto
# se ve solo a traves del sistema, que revisa antes quien la pide (RNF06), y el enlace que da vence en 5 min.
# Sin ALMACEN_BUCKET (en la computadora de desarrollo y en las pruebas) los archivos van a una carpeta local.
ALMACEN = {c: os.environ.get(f"ALMACEN_{c.upper()}", "").strip() for c in ("bucket", "endpoint", "id", "clave", "region")}
CARPETA_LOCAL = Path(os.environ.get("ALMACEN_CARPETA") or Path(__file__).parent / "archivos")
_cliente = []

def s3():
    if not _cliente:
        _cliente.append(boto3.client(
            "s3", endpoint_url=ALMACEN["endpoint"] or None, region_name=ALMACEN["region"] or "auto",
            aws_access_key_id=ALMACEN["id"] or None, aws_secret_access_key=ALMACEN["clave"] or None,
            config=Config(signature_version="s3v4")))
    return _cliente[0]

def guardar_archivo(carpeta, datos):
    """Sube la imagen JPEG y devuelve la direccion que se guarda en la base: s3://bucket/... o local:..."""
    nombre = f"{carpeta}/{secrets.token_hex(16)}.jpg"  # imposible de adivinar
    if ALMACEN["bucket"]:
        s3().put_object(Bucket=ALMACEN["bucket"], Key=nombre, Body=datos, ContentType="image/jpeg")
        return f"s3://{ALMACEN['bucket']}/{nombre}"
    ruta = CARPETA_LOCAL / nombre
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_bytes(datos)
    return f"local:{nombre}"

def ruta_local(url):
    ruta = (CARPETA_LOCAL / url.removeprefix("local:")).resolve()
    return ruta if ruta.is_relative_to(CARPETA_LOCAL.resolve()) else None

def ver_archivo(url):
    """La respuesta que muestra la imagen. Se llama solo despues de revisar que el usuario puede verla."""
    if url.startswith("s3://"):
        bucket, _, clave = url.removeprefix("s3://").partition("/")
        return redirect(s3().generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": clave},
                                                    ExpiresIn=300))
    ruta = ruta_local(url) if url.startswith("local:") else None
    if not ruta or not ruta.is_file():
        abort(404)
    return send_file(ruta, mimetype="image/jpeg", max_age=0)

def borrar_archivos(urls):
    """Borra los archivos de filas que se borraron; si alguno falla, la base ya no lo usa y no estorba."""
    for url in urls:
        try:
            if url.startswith("s3://"):
                bucket, _, clave = url.removeprefix("s3://").partition("/")
                s3().delete_object(Bucket=bucket, Key=clave)
            elif (ruta := ruta_local(url)) and ruta.is_file():
                ruta.unlink()
        except Exception:  # noqa: BLE001 - un archivo que no se pudo borrar no detiene la operacion
            app.logger.warning("No se pudo borrar el archivo %s", url)

def cuentas():
    """id de la cuenta -> su fila (id, cif, nombre, rol, activa, debe_cambiar_clave, sesion_version). Se lee una
    vez por peticion."""
    # ponytail: trae todas las cuentas cada vez; filtrar por id si llegan a ser miles
    if "cuentas" not in g:
        g.cuentas = {f["id"]: f for f in sql("SELECT id, cif, nombre, rol, activa, debe_cambiar_clave, sesion_version"
                                             " FROM cuentas").fetchall()}
    return g.cuentas

def por_cif(cif):
    """La cuenta con ese CIF; None si no existe."""
    return next((c for c in cuentas().values() if c["cif"] == cif), None)

def quien():
    """(id, nombre, rol) de quien entro; None si no hay sesion, si la Facultad desactivo la cuenta o si su
    contraseña cambio despues de entrar (eso cierra las demas sesiones abiertas: sesion_version)."""
    c = cuentas().get(session.get("cuenta"))
    vigente = c and c["activa"] and session.get("version", 0) == c["sesion_version"]
    return (c["id"], c["nombre"], c["rol"]) if vigente else None

def ip_del_usuario():
    # En Fly la IP real llega en Fly-Client-IP; fuera de Fly ese encabezado lo podria inventar cualquiera
    return (request.headers.get("Fly-Client-IP") if "FLY_APP_NAME" in os.environ else None) or request.remote_addr or ""

# Las IP publicas de la universidad (separadas por coma, por ejemplo 200.62.10.5/32,190.106.0.0/24). Lo que se hace
# desde ahi se anota como hecho en el campus; por IP, la ciudad es solo aproximada y no distingue la UAM de una casa
REDES_UAM = [ipaddress.ip_network(r.strip(), strict=False) for r in os.environ.get("REDES_UAM", "").split(",")
             if r.strip()]
EN_LA_UAM = "UAM — red del campus"
POR_IP = " (aprox. por IP)"

def municipio_de(lat, lon):
    """'Diriamba, Carazo, Nicaragua': el municipio cuya cabecera esta mas cerca de esa posicion; '' si queda fuera
    de Nicaragua. Cerca del limite entre dos municipios puede tomar el vecino (las cabeceras estan a pocos km)."""
    if not (10.7 <= lat <= 15.1 and -87.7 <= lon <= -82.6):  # ponytail: rectangulo del pais; en la frontera puede caer adentro
        return ""
    escala = math.cos(math.radians(lat))  # un grado de longitud mide menos que uno de latitud
    m = min(MUNICIPIOS, key=lambda m: (m[2] - lat) ** 2 + ((m[3] - lon) * escala) ** 2)
    return f"{m[0]}, {m[1]}, Nicaragua"

def anotar_lugar_del_equipo():
    """Al entrar, el navegador manda su posicion si la persona lo permitio (static/ubicacion.js). La sesion queda
    con el municipio, que es lo que anota la bitacora; la posicion no se guarda en ningun lado."""
    try:
        lugar = municipio_de(float(request.form["lat"]), float(request.form["lon"]))
    except (KeyError, ValueError):  # no dio permiso, tardo o mando algo raro: queda la ubicacion por IP
        return
    ip = ip_del_usuario()
    if lugar and not de_la_uam(ip):  # en el campus, «UAM — red del campus» dice mas
        session["lugar"] = [ip, lugar]

def de_la_uam(ip):
    try:
        return any(ipaddress.ip_address(ip) in red for red in REDES_UAM)
    except ValueError:  # vacia o rara
        return False

def lugar_de(ip):
    """«UAM — red del campus» si la conexion sale por la red de la universidad; si no, ciudad, región y país
    aproximados de la IP (no la dirección exacta). Se busca una vez por sesión e IP."""
    guardado = session.get("lugar")
    if guardado and guardado[0] == ip:
        return guardado[1]
    try:
        if de_la_uam(ip):
            lugar = EN_LA_UAM
        else:
            # Una IP de la red local no dice dónde está: se usa la conexión a internet de esa misma red
            consulta = ip if ipaddress.ip_address(ip).is_global else ""
            with urllib.request.urlopen(f"https://ipwho.is/{consulta}?fields=success,ip,city,region,country",
                                        timeout=1) as r:
                datos = json.load(r)
            partes = [datos[c] for c in ("city", "region", "country") if datos.get("success") and datos.get(c)]
            # Con el sistema corriendo dentro de la red de la UAM, la IP publica es la que trae la respuesta.
            # La ciudad por IP es la del proveedor de internet (muchos registran sus IP en Managua): se marca aproximada
            lugar = EN_LA_UAM if de_la_uam(datos.get("ip", "")) else (
                ", ".join(dict.fromkeys(partes)) + POR_IP if partes else "")
    except (OSError, ValueError):  # sin respuesta del servicio o IP rara: la accion se anota igual
        lugar = ""
    session["lugar"] = [ip, lugar]
    return lugar

def anotar(accion, cuenta_id=None):
    """Bitacora: deja constancia de lo que acaba de hacer el usuario (o la cuenta indicada) y desde qué
    lugar aproximado. Guarda tambien el CIF tal como era, por si la cuenta cambia despues. La IP solo se usa
    para saber el lugar; no se guarda."""
    cid = cuenta_id or quien()[0]
    sql("INSERT INTO bitacora (cuenta_id, cif_registrado, accion, lugar) VALUES (%s, %s, %s, %s)",
        cid, cuentas()[cid]["cif"], accion, lugar_de(ip_del_usuario()))

def comun():
    """Datos que necesita la plantilla base en todas las paginas."""
    yo, nombre, rol = quien()
    if rol == "facultad":  # la Facultad ve en la pestana cuantas clinicas fallan y cuantos materiales se acaban
        avisos = sql("SELECT (SELECT count(*) FROM reportes WHERE resuelto_en IS NULL) AS salas,"
                     " (SELECT count(*) FROM existencias WHERE reponer) AS inventario,"
                     " (SELECT count(*) FROM solicitudes WHERE estado = 'pendiente') AS solicitudes,"
                     " (SELECT count(*) FROM comentarios WHERE atendido_en IS NULL) AS comentarios").fetchone()
    elif rol == "profesor":  # y el profesor, lo que espera su firma o su aprobacion, solo de sus estudiantes
        avisos = sql("SELECT (SELECT count(*) FROM tratamientos t JOIN citas c ON c.id = t.cita_id"
                     " WHERE t.verificado_por_id IS NULL AND es_profesor_de(%s, c.estudiante_id)) AS control,"
                     " (SELECT count(*) FROM pacientes WHERE aprobado_en IS NULL AND rechazo = ''"
                     " AND finalizado_en IS NULL AND eliminado_en IS NULL AND es_profesor_de(%s, estudiante_id)) AS pacientes,"
                     " (SELECT count(*) FROM citas WHERE aprobado_en IS NULL AND estado = 'programada' AND inicio > now()"
                     " AND es_profesor_de(%s, estudiante_id)) AS citas", yo, yo, yo).fetchone()
    else:  # y el estudiante, cuantos de sus pacientes rechazo el profesor (RF04: el aviso al estudiante)
        # y cuantos pacientes pidieron por WhatsApp que les contacte (RF12)
        avisos = sql("SELECT count(*) AS pacientes, (SELECT count(*) FROM pedidos_contacto k JOIN pacientes p ON"
                     " p.id = k.paciente_id WHERE k.atendido_en IS NULL AND p.estudiante_id = %s AND p.eliminado_en IS NULL)"
                     " AS menu FROM pacientes WHERE estudiante_id = %s AND rechazo <> ''"
                     " AND finalizado_en IS NULL AND eliminado_en IS NULL", yo, yo).fetchone()
    pestanas = [(f"{t} ({avisos[e]})" if avisos.get(e) else t, e) for t, e in MENUS[rol]]
    return {"yo": yo, "cif": cuentas()[yo]["cif"], "nombre": nombre, "rol": ROLES[rol], "es_rol": rol,
            "pestanas": pestanas, "fallas": avisos.get("salas", 0), "bajos": avisos.get("inventario", 0),
            "solicitudes_pendientes": avisos.get("solicitudes", 0)}

def visibles(alias="pacientes"):
    """Condicion SQL (y sus argumentos) de los pacientes que el usuario puede ver. El estudiante, los suyos;
    el profesor, los de los estudiantes de sus clases (RF06/RNF06); la Facultad, todos."""
    yo, _, rol = quien()
    if rol == "estudiante":
        return f"{alias}.estudiante_id = %s", [yo]
    if rol == "profesor":
        return f"es_profesor_de(%s, {alias}.estudiante_id)", [yo]
    return "true", []

def es_profesor_de(profesor_id, estudiante_id):
    """True si el estudiante esta en una clase de ese profesor (la misma regla de la base)."""
    return bool(sql("SELECT es_profesor_de(%s, %s) AS si", profesor_id, estudiante_id).fetchone()["si"])

def paciente(pid):
    """El paciente, solo si el usuario puede verlo: cada estudiante ve unicamente los suyos.
    Si la Facultad le dio de alta, solo ella puede cambiar algo."""
    _, _, rol = quien()
    condicion, args = visibles("p")
    p = sql("SELECT p.*, p.aprobado_en IS NOT NULL AS aprobado FROM pacientes p WHERE p.id = %s"
            " AND p.eliminado_en IS NULL AND " + condicion, pid, *args).fetchone()
    if p and p["finalizado_en"] and rol != "facultad" and request.method == "POST":
        flash(f"{p['nombre']} ya recibió el alta: su expediente ya no se puede cambiar.", "error")
        return None
    return p

def mis_pacientes(buscar=""):
    """Los pacientes que el usuario puede ver; con `buscar`, solo los que coinciden en parte con el nombre, la
    cédula (con o sin guiones) o el número de expediente (RF06). Trae cuántas veces no llegó a una cita."""
    condicion, args = visibles("p")
    texto = "%" + re.sub(r"([\\%_])", r"\\\1", buscar.strip()) + "%"
    cedula = "%" + sin_signos(buscar) + "%" if sin_signos(buscar) else ""
    return sql("SELECT p.id, p.nombre, p.cedula, p.telefono, p.expediente, p.razon, p.estudiante_id,"
               " p.aprobado_en IS NOT NULL AS aprobado, p.rechazo, p.firma <> '' AS firma, p.finalizado_en,"
               " (SELECT count(*) FROM citas c WHERE c.paciente_id = p.id AND c.estado = 'no_asistio') AS inasistencias"
               " FROM pacientes p WHERE p.eliminado_en IS NULL AND " + condicion +
               " AND (%s = '' OR p.nombre ILIKE %s OR p.expediente ILIKE %s"
               " OR regexp_replace(upper(p.cedula), '[^0-9A-Z]', '', 'g') LIKE %s) ORDER BY p.id",
               *args, buscar.strip(), texto, texto, cedula).fetchall()

def nombre_de(cuenta_id):
    return cuentas()[cuenta_id]["nombre"] if cuenta_id in cuentas() else "sin asignar"

def todas_las_salas():
    """Las clinicas, ordenadas por sala y por su número (así salen en su lugar del plano), y si tienen una
    falla sin solucionar, qué es y quién la reportó."""
    return sql("SELECT s.*, r.id AS reporte_id, r.descripcion AS motivo, r.tipo, r.reportado_por_id AS reporto,"
               " to_char(r.creado_en AT TIME ZONE 'America/Managua', 'DD/MM/YYYY HH24:MI') AS reportada"
               " FROM salas s LEFT JOIN reportes r ON r.sala_id = s.id AND r.resuelto_en IS NULL"
               " ORDER BY s.en_sala, substring(s.nombre FROM '[0-9]+')::numeric NULLS LAST, s.id").fetchall()


@app.before_request
def revisar_origen():
    """CSRF: un formulario enviado desde otro sitio se rechaza. Los navegadores dicen de donde viene un POST (Origin,
    o al menos Referer); si no lo dicen, ya frena la cookie SameSite=Lax. El webhook de WhatsApp lo firma Meta."""
    if request.method != "POST" or request.endpoint == "whatsapp_respuestas":
        return
    origen = request.headers.get("Origin") or request.headers.get("Referer")
    if origen and urllib.parse.urlsplit(origen).netloc != request.host:
        abort(403)


@app.before_request
def exigir_sesion():
    if request.endpoint in ("entrar", "registro", "static", "whatsapp_respuestas", "privacidad"):
        return
    yo = quien()
    if yo is None:
        return redirect(url_for("entrar"))
    # A quien la Facultad le puso la contraseña la cambia por una que solo sepa el antes de seguir
    if cuentas()[yo[0]]["debe_cambiar_clave"] and request.endpoint not in ("mi_clave", "salir"):
        return redirect(url_for("mi_clave"))


@app.after_request
def encabezados_de_seguridad(respuesta):
    """Que ningun otro sitio muestre el sistema dentro de un marco (para engañar un clic en Aprobar o Firmar), que
    solo corra el JavaScript de static/ y que las direcciones (como la de un codigo QR) no salgan a otros sitios."""
    h = respuesta.headers
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "same-origin")
    # img-src https: por las fotos, que se ven con un enlace firmado del almacen; data: por los QR y la firma
    h.setdefault("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline';"
                 " img-src 'self' data: https:; frame-ancestors 'none'; form-action 'self'; base-uri 'self';"
                 " object-src 'none'")
    if app.config["SESSION_COOKIE_SECURE"]:
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    return respuesta


@app.route("/", methods=["GET", "POST"])
def entrar():
    datos = {"cif": "", "error_cif": "", "error_clave": "", "aviso": ""}
    cerrada = request.method == "GET" and request.cookies.get(HUBO_SESION) and quien() is None
    if cerrada:
        minutos = int(app.permanent_session_lifetime.total_seconds() // 60)
        datos["aviso"] = ("Su sesión se cerró porque la Facultad desactivó esta cuenta o se cambió su contraseña."
                          " Entre de nuevo o consulte con la Facultad." if session.pop("cuenta", None) else
                          f"Su sesión se cerró porque pasaron {minutos} minutos sin usar el sistema. "
                          "Así nadie más puede ver sus datos en una computadora compartida. Entre de nuevo.")
    if request.method == "POST":
        cif = request.form.get("cif", "").strip()
        clave = request.form.get("clave", "")
        datos["cif"] = cif
        if not cif:
            datos["error_cif"] = "Escriba su CIF."
        if not clave:
            datos["error_clave"] = "Escriba su contraseña."
        if cif and clave and ip_frenada(ip_del_usuario()):
            datos["aviso"] = DEMASIADOS_DESDE_LA_RED
        elif cif and clave:
            cuenta = sql("SELECT id, clave_hash, activa, sesion_version,"
                         " ceil(extract(epoch FROM bloqueada_hasta - now()) / 60) AS espera"
                         " FROM cuentas WHERE cif = %s", cif).fetchone()
            if not cuenta:
                clave_correcta(CLAVE_DE_RELLENO, clave)  # tarda lo mismo que con un CIF que existe
            if cuenta and cuenta["espera"] and cuenta["espera"] > 0:
                # Mientras esta bloqueada ni se mira la clave: asi no se puede seguir probando
                datos["aviso"] = f"Cuenta bloqueada por intentos fallidos. Intente de nuevo en {cuenta['espera']:.0f} min."
            elif cuenta and (correcta := clave_correcta(cuenta["clave_hash"], clave)) and not cuenta["activa"]:
                datos["aviso"] = "Esta cuenta está desactivada. Consulte con la Facultad."
            elif cuenta and correcta:
                sql("UPDATE cuentas SET fallos = 0 WHERE id = %s", cuenta["id"])
                session.permanent = True  # cuenta los 15 min desde la ultima pagina que se abrio
                session["cuenta"] = cuenta["id"]
                session["version"] = cuenta["sesion_version"]
                anotar_lugar_del_equipo()
                anotar("Entró al sistema")
                destino = session.pop("codigo_clase", None)  # venia de escanear el QR de una clase
                return marcar_sesion(redirect(url_for("registro", codigo=destino) if destino else url_for("menu")))
            else:
                datos["aviso"] = "CIF o contraseña incorrectos."
                ip_frenada(ip_del_usuario(), sumar=True)
                if cuenta and sql("UPDATE cuentas SET fallos = fallos + 1 WHERE id = %s RETURNING fallos",
                                  cuenta["id"]).fetchone()["fallos"] >= FALLOS_MAXIMOS:
                    sql("UPDATE cuentas SET fallos = 0, bloqueada_hasta = now() + %s * interval '1 minute' "
                        "WHERE id = %s", MINUTOS_BLOQUEO, cuenta["id"])
                    anotar(f"Cuenta bloqueada {MINUTOS_BLOQUEO} min por {FALLOS_MAXIMOS} contraseñas equivocadas",
                           cuenta["id"])
                    datos["aviso"] = (f"Demasiados intentos fallidos. La cuenta queda bloqueada "
                                      f"{MINUTOS_BLOQUEO} min.")
    respuesta = app.make_response(render_template("inicio-de-sesion.html", **datos))
    if cerrada:
        respuesta.delete_cookie(HUBO_SESION)  # el aviso sale una sola vez
    return respuesta


def citas_de(condicion, *args, orden="c.inicio"):
    """Citas (con fecha, hora y clinica a la vista) y el nombre de su paciente, de los pacientes que se ven."""
    return sql("SELECT c.*, p.nombre AS paciente, p.telefono, p.estudiante_id AS a_cargo FROM (" + CITAS + ") c"
               " JOIN pacientes p ON p.id = c.paciente_id WHERE p.eliminado_en IS NULL AND " + condicion
               + " ORDER BY " + orden, *args).fetchall()

def clases_de(cuenta_id):
    """Los grupos en que esta inscrito el estudiante, con su profesor y, si ya tiene, su subgrupo y el profesor
    del subgrupo; [] si en ninguno."""
    return sql("SELECT k.*, p.nombre AS profesor, s.nombre AS subgrupo, sp.nombre AS profesor_subgrupo"
               " , i.sala_id, sl.nombre AS unidad"
               " FROM inscripciones i JOIN clases k ON k.id = i.clase_id JOIN cuentas p ON p.id = k.profesor_id"
               " LEFT JOIN salas sl ON sl.id = i.sala_id LEFT JOIN subgrupos s ON s.id = i.subgrupo_id LEFT JOIN cuentas sp ON sp.id = s.profesor_id"
               " WHERE i.estudiante_id = %s ORDER BY k.periodo DESC, k.nombre", cuenta_id).fetchall()


@app.route("/menu")
def menu():
    yo, _, rol = quien()
    condicion, args = visibles("p")
    # Al profesor le aparecen los odontogramas, pacientes y citas que esperan su revision
    revisar = sql("SELECT p.id, p.nombre, p.estudiante_id FROM pacientes p WHERE p.odonto_revision = 'pedida'"
                  " AND p.eliminado_en IS NULL AND " + condicion + " ORDER BY p.id", *args).fetchall() if rol == "profesor" else []
    revisar_perio = sql("SELECT p.id, p.nombre, p.estudiante_id FROM pacientes p WHERE p.perio_revision = 'pedida'"
                        " AND p.eliminado_en IS NULL AND " + condicion + " ORDER BY p.id",
                        *args).fetchall() if rol == "profesor" else []
    rechazados = sql("SELECT id, nombre, rechazo, rechazado_por_id FROM pacientes WHERE estudiante_id = %s"
                     " AND rechazo <> '' AND finalizado_en IS NULL AND eliminado_en IS NULL ORDER BY id",
                     yo).fetchall() if rol == "estudiante" else []
    por_aprobar = sql("SELECT p.id, p.nombre, p.estudiante_id FROM pacientes p WHERE p.aprobado_en IS NULL AND p.rechazo = ''"
                      " AND p.finalizado_en IS NULL AND p.eliminado_en IS NULL AND " + condicion + " ORDER BY p.id",
                      *args).fetchall() if rol == "profesor" else []
    citas_por_aprobar = citas_de("c.aprobado_en IS NULL AND c.estado = 'programada' AND c.inicio > now() AND "
                                 + condicion, *args) if rol == "profesor" else []
    # RF13: la jornada de hoy segun el rol. El estudiante ve sus citas; el profesor y la Facultad, las que ven
    manana = (datetime.now(MANAGUA) + timedelta(days=1)).date().isoformat()
    citas_hoy = citas_de("c.fecha = %s AND c.estado <> 'cancelada' AND " + condicion, hoy(), *args)
    clinicas = sql("SELECT count(*) FILTER (WHERE habilitada) AS disponibles, count(*) FILTER (WHERE NOT habilitada)"
                   " AS no_disponibles FROM salas").fetchone()
    return render_template("inicio.html", **comun(), que_hace=QUE_HACE[rol], revisar=revisar, revisar_perio=revisar_perio,
                           rechazados=rechazados,
                           nombre_de=nombre_de, citas_hoy=citas_hoy, estados_cita=ESTADOS_CITA,
                           turnos=turnos_de(yo) if rol == "estudiante" else [], dias=DIAS,
                           clases=clases_de(yo) if rol == "estudiante" else [],
                           # RF12: las citas de manana que el paciente todavia no confirma, para recordarselas
                           sin_confirmar=citas_de("c.fecha = %s AND c.estado = 'programada' AND c.aprobado_en IS NOT NULL"
                                                  " AND " + condicion, manana, *args) if rol == "estudiante" else [],
                           por_aprobar=por_aprobar, citas_por_aprobar=citas_por_aprobar, clinicas=clinicas,
                           # RF12: los pacientes que pidieron por WhatsApp que el estudiante les contacte
                           contactar=sql("SELECT k.id, k.pedido_en, p.id AS paciente_id, p.nombre, p.telefono FROM"
                                         " pedidos_contacto k JOIN pacientes p ON p.id = k.paciente_id WHERE"
                                         " k.atendido_en IS NULL AND p.estudiante_id = %s AND p.eliminado_en IS NULL"
                                         " ORDER BY k.pedido_en", yo).fetchall() if rol == "estudiante" else [])


@app.route("/pacientes", methods=["GET", "POST"])
def pacientes():
    yo, _, rol = quien()
    form = {}
    if request.method == "POST":
        accion = request.form.get("accion")
        if accion == "registrar" and rol == "estudiante":
            form = {c: request.form.get(c, "").strip() for c in ("nombre", "cedula", "telefono", "expediente",
                    "nacimiento", "sexo", "direccion", "emergencia_nombre", "emergencia_telefono")}
            if error := error_de_paciente(form) or error_de_historia(form):
                flash(error, "error")
            else:
                with bd().transaction():
                    pid = sql("SELECT nextval(pg_get_serial_sequence('pacientes', 'id')) AS id").fetchone()["id"]
                    # RF03: si no trae numero de expediente fisico, se le da uno correlativo
                    sql("INSERT INTO pacientes (id, cedula, expediente, nombre, nacimiento, sexo, telefono, estudiante_id)"
                        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", pid, form["cedula"],
                        form["expediente"] or f"EXP-{pid:05d}", form["nombre"], form["nacimiento"] or None,
                        form["sexo"] or None, form["telefono"], yo)
                    sql("INSERT INTO historias (paciente_id, direccion, emergencia_nombre, emergencia_telefono,"
                        " actualizada_por_id) VALUES (%s, %s, %s, %s, %s)", pid, form["direccion"],
                        form["emergencia_nombre"], form["emergencia_telefono"], yo)
                    anotar(f"Registró al paciente {form['nombre']} ({form['cedula']})")
                # Paso siguiente: la razon por la que esta el paciente
                return redirect(url_for("razon", pid=pid))
        elif accion in ("aprobar", "rechazar") and rol == "profesor":  # solo de los estudiantes de sus clases
            p = paciente(request.form.get("id", type=int))
            observacion = request.form.get("observacion", "").strip()
            if not p:
                flash("Ese paciente no existe.", "error")
            elif accion == "rechazar" and not observacion:
                flash("Para rechazar al paciente escriba la observación para el estudiante.", "error")
            elif accion == "rechazar" and len(observacion) > MOTIVO_MAXIMO:
                flash(f"La observación puede tener hasta {MOTIVO_MAXIMO} caracteres.", "error")
            elif accion == "rechazar":
                sql("UPDATE pacientes SET aprobado_por_id = NULL, aprobado_en = NULL, rechazo = %s,"
                    " rechazado_por_id = %s, rechazado_en = now() WHERE id = %s", observacion, yo, p["id"])
                anotar(f"Rechazó a {p['nombre']}: {observacion}")
                flash(f"{p['nombre']} rechazado. El estudiante verá la observación.", "ok")
            else:
                # Aprobar o quitar la aprobación: queda quién lo decidió y cuándo (RF04)
                aprobado = request.form.get("aprobado") == "1"
                sql("UPDATE pacientes SET aprobado_por_id = %s, aprobado_en = CASE WHEN %s THEN now() END, rechazo = '',"
                    " rechazado_por_id = NULL, rechazado_en = NULL WHERE id = %s",
                    yo if aprobado else None, aprobado, p["id"])
                anotar(("Aprobó" if aprobado else "Retiró la aprobación de") + f" a {p['nombre']}")
                flash("Paciente aprobado." if aprobado else "Aprobación retirada.", "ok")
        elif accion == "restaurar" and rol == "facultad":
            r = sql("UPDATE pacientes SET eliminado_en = NULL, eliminado_por_id = NULL, eliminado_motivo = ''"
                    " WHERE id = %s AND eliminado_en IS NOT NULL RETURNING nombre", request.form.get("id", type=int)).fetchone()
            if r:
                anotar(f"Restauró al paciente {r['nombre']}")
                flash(f"{r['nombre']} restaurado con todo su expediente.", "ok")
    buscar = request.args.get("buscar", "").strip()
    eliminados = sql("SELECT id, nombre, cedula, eliminado_motivo, eliminado_por_id, to_char(eliminado_en AT TIME ZONE"
                     " 'America/Managua', 'DD/MM/YYYY') AS cuando FROM pacientes WHERE eliminado_en IS NOT NULL"
                     " ORDER BY eliminado_en DESC").fetchall() if rol == "facultad" else []
    return render_template("pacientes.html", **comun(), pacientes=mis_pacientes(buscar), buscar=buscar, form=form,
                           nombre_de=nombre_de, sexos=SEXOS, eliminados=eliminados,
                           sin_clase=rol == "estudiante" and not clases_de(yo))


def crear_cita(p, rango, sala_id, razon):
    """Agenda la cita del paciente (ya revisada con error_de_cita). Si la agenda el estudiante queda esperando la
    aprobacion de su profesor; si la agenda el profesor, la base la deja aprobada. Devuelve la cita."""
    yo = quien()[0]
    c = sql("INSERT INTO citas (paciente_id, sala_id, estudiante_id, creado_por_id, inicio, fin, razon)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id", p["id"], sala_id, p["estudiante_id"], yo,
            rango[0], rango[1], razon).fetchone()
    c = sql(CITAS + " WHERE c.id = %s", c["id"]).fetchone()
    anotar(f"Agendó cita de {p['nombre']} el {dmy(c['fecha'])} a las {c['hora']}"
           + ("" if c["aprobado_en"] else " (espera la aprobación del profesor)"))
    if c["aprobado_en"]:  # al paciente se le avisa cuando la cita ya esta aprobada
        avisar_cita(p, c["fecha"], c["hora"], c["sala"], "agendada")
    return c

def datos_de_cita(form):
    """(rango, sala_id) de lo que se escribio en el formulario de una cita."""
    minutos = form.get("minutos", type=int) or 60
    return rango_cita(form.get("fecha", "").strip(), form.get("hora", "").strip(), minutos), form.get("sala", type=int)


@app.route("/pacientes/<int:pid>/razon", methods=["GET", "POST"])
def razon(pid):
    """Paso 2 del registro: por qué está el paciente y, si ya se sabe, su primera cita."""
    p = paciente(pid)
    if not p or quien()[2] != "estudiante":
        return redirect(url_for("pacientes"))
    if request.method == "POST":
        razon = request.form.get("razon", "").strip()
        rango, sala_id = datos_de_cita(request.form)
        # La primera cita es opcional, pero si se empieza a llenar se valida igual que en Citas
        con_cita = bool(request.form.get("fecha") or request.form.get("hora"))
        error = con_cita and error_de_cita(rango, sala_id, pid, p["estudiante_id"])
        p["razon"] = razon  # si hay error, el formulario vuelve con lo que se escribio
        if not razon:
            flash("Escriba la razón por la que viene el paciente.", "error")
        elif error:
            flash(error, "error")
        else:
            sql("UPDATE pacientes SET razon = %s WHERE id = %s", razon, pid)
            anotar(f"Anotó la razón de {p['nombre']}: {razon}")
            if con_cita:
                crear_cita(p, rango, sala_id, request.form.get("razon_cita", "").strip() or razon)
                flash("Razón guardada y cita agendada; espera la aprobación del profesor.", "ok")
            else:
                flash("Razón de la consulta guardada.", "ok")
            return redirect(url_for("expediente", pid=pid))
    return render_template("razon-de-consulta.html", **comun(), p=p, hoy=hoy(), salas=todas_las_salas(), duraciones=DURACIONES,
                           apertura=APERTURA, cierre=CIERRE)


@app.route("/pacientes/<int:pid>/editar", methods=["GET", "POST"])
def editar(pid):
    """El estudiante a cargo corrige los datos del paciente si se equivocó al registrarlo."""
    p = paciente(pid)
    if not p or quien()[2] != "estudiante":
        return redirect(url_for("pacientes"))
    if request.method == "POST":
        form = {c: request.form.get(c, "").strip() for c in ("nombre", "cedula", "telefono", "expediente")}
        form["expediente"] = form["expediente"] or p["expediente"]  # el expediente nunca queda vacio
        p.update(form)  # si hay error, el formulario vuelve con lo que se escribio
        if error := error_de_paciente(form, pid):
            flash(error, "error")
        else:
            sql("UPDATE pacientes SET nombre = %s, cedula = %s, telefono = %s, expediente = %s WHERE id = %s",
                form["nombre"], form["cedula"], form["telefono"], form["expediente"], pid)
            anotar(f"Corrigió los datos de {form['nombre']} ({form['cedula']})")
            flash("Datos del paciente guardados.", "ok")
            return redirect(url_for("expediente", pid=pid))
    return render_template("editar-paciente.html", **comun(), p=p)


def trabajo_de(p):
    """Quién tuvo a cargo al paciente y desde cuándo, con el resumen que dejó al pasarlo a otro estudiante."""
    periodos, desde = [], p["creado_en"]
    for t in sql("SELECT * FROM traspasos WHERE paciente_id = %s ORDER BY id", p["id"]).fetchall():
        periodos.append({"estudiante_id": t["de_id"], "desde": desde, "hasta": t["creado_en"], "resumen": t["resumen"]})
        desde = t["creado_en"]
    periodos.append({"estudiante_id": p["estudiante_id"], "desde": desde, "hasta": None, "resumen": ""})
    return periodos


@app.route("/pacientes/<int:pid>")
def expediente(pid):
    p = paciente(pid)
    if not p:
        return redirect(url_for("pacientes"))
    p["trabajo"] = trabajo_de(p)
    citas = sql(CITAS + " WHERE c.paciente_id = %s ORDER BY c.inicio", pid).fetchall()
    h = historia_de(pid)
    return render_template("expediente-del-paciente.html", **comun(), p=p, nombre_de=nombre_de, revisiones=REVISIONES, citas=citas,
                           color_cita=COLOR_CITA, estados_cita=ESTADOS_CITA,
                           inasistencias=sum(c["estado"] == "no_asistio" for c in citas),
                           h=h, alertas=alertas_de(h), avance=avance_de(pid))


def historia_de(pid):
    """La historia clinica con la fecha de nacimiento y el sexo del paciente, lista para el formulario."""
    h = sql("SELECT h.*, p.nacimiento, p.sexo FROM pacientes p LEFT JOIN historias h ON h.paciente_id = p.id"
            " WHERE p.id = %s", pid).fetchone() or {}
    h = {c: ("" if v is None else v) for c, v in h.items()}
    h["nacimiento"] = h["nacimiento"].isoformat() if h.get("nacimiento") else ""
    h["completa"] = bool(h.get("completa"))
    return h

def presion_alta(texto):
    """'150/95' -> True. Presion alta: 140 o mas de sistolica, o 90 o mas de diastolica."""
    m = re.fullmatch(r"\s*(\d{2,3})\s*/\s*(\d{2,3})\s*", texto or "")
    return bool(m) and (int(m[1]) >= 140 or int(m[2]) >= 90)

def alertas_de(h):
    """Lo que hay que ver antes de atender al paciente (RF05)."""
    alertas = []
    if (h.get("alergias") or "").strip():
        alertas.append(f"Alergias: {h['alergias']}")
    if presion_alta(h.get("presion")):
        alertas.append(f"Presión arterial alta: {h['presion']}")
    return alertas

def error_de_historia(form):
    """Revisa los datos de la historia clinica que tienen formato; None si estan bien."""
    if form.get("nacimiento"):
        try:
            if datetime.strptime(form["nacimiento"], "%Y-%m-%d").date().isoformat() > hoy():
                return "La fecha de nacimiento no puede ser después de hoy."
        except ValueError:
            return "Elija la fecha de nacimiento en el calendario."
    if form.get("sexo", "") not in ("", *SEXOS):
        return "Elija el sexo de la lista."
    if form.get("emergencia_telefono") and telefono_nica(form["emergencia_telefono"]) is None:
        return "El teléfono de emergencia debe tener 8 dígitos."
    if form.get("emergencia_telefono"):
        form["emergencia_telefono"] = telefono_nica(form["emergencia_telefono"])
    if form.get("presion") and not re.fullmatch(r"\s*\d{2,3}\s*/\s*\d{2,3}\s*", form["presion"]):
        return "Escriba la presión como sistólica/diastólica, por ejemplo 120/80."
    return None

def avance_de(pid):
    """Cuanto del plan esta realizado (RF09): un tratamiento esta realizado si tiene la cita en que se hizo."""
    a = sql("SELECT count(cita_id) AS hechos, count(*) AS total FROM tratamientos WHERE paciente_id = %s",
            pid).fetchone()
    a["porcentaje"] = round(100 * a["hechos"] / a["total"]) if a["total"] else 0
    return a


@app.route("/pacientes/<int:pid>/historia", methods=["GET", "POST"])
def historia(pid):
    """Historia clinica digital (RF05): la llena el estudiante a cargo y se puede guardar a medias para
    seguir en la proxima cita. Quien la cambio y que campos queda en la bitacora (historial de cambios)."""
    p = paciente(pid)
    if not p:
        return redirect(url_for("pacientes"))
    yo, _, rol = quien()
    h = historia_de(pid)
    campos = {**DEL_PACIENTE, **HISTORIA}
    if request.method == "POST" and rol == "estudiante":
        form = {c: request.form.get(c, "").strip() for c in campos}
        if error := error_de_historia(form):
            flash(error, "error")
            h = {**h, **form}
        else:
            cambiados = [campos[c] for c in campos if (str(h.get(c) or "")) != form[c]]
            # Se guarda siempre, para no perder lo escrito; completa solo si se pide y no falta nada
            faltan = [campos[c] for c in HISTORIA_COMPLETA if not form[c]]
            completa = request.form.get("accion") == "completa" and not faltan
            columnas = list(HISTORIA)
            with bd().transaction():
                sql("UPDATE pacientes SET nacimiento = %s, sexo = %s WHERE id = %s",
                    form["nacimiento"] or None, form["sexo"] or None, pid)
                sql("INSERT INTO historias (paciente_id, " + ", ".join(columnas) + ", completa, actualizada_en,"
                    " actualizada_por_id) VALUES (%s, " + ", ".join(["%s"] * len(columnas)) + ", %s, now(), %s)"
                    " ON CONFLICT (paciente_id) DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in columnas)
                    + ", completa = excluded.completa, actualizada_en = now(),"
                    " actualizada_por_id = excluded.actualizada_por_id",
                    pid, *[form[c] for c in columnas], completa, yo)
            if cambiados:
                anotar(f"Actualizó la historia clínica de {p['nombre']}: " + ", ".join(cambiados).lower())
            if completa and not h.get("completa"):
                anotar(f"Marcó como completa la historia clínica de {p['nombre']}")
            elif not completa and h.get("completa"):
                anotar(f"Volvió a borrador la historia clínica de {p['nombre']}")
            if request.form.get("accion") == "completa" and faltan:
                flash("Se guardó como borrador. Para marcarla completa falta: " + ", ".join(faltan).lower()
                      + ". Si no tiene alergias o medicamentos, escriba «Ninguna».", "error")
            elif completa:
                flash("Historia clínica guardada y marcada como completa.", "ok")
            else:
                flash("Borrador guardado. Puede seguir llenándolo en la próxima cita.", "ok")
            return redirect(url_for("historia", pid=pid))
    return render_template("historia-clinica.html", **comun(), p=p, h=h, campos=campos, sexos=SEXOS, alertas=alertas_de(h),
                           hoy=hoy(), nombre_de=nombre_de, puede=rol == "estudiante" and not p["finalizado_en"],
                           obligatorios=[campos[c] for c in HISTORIA_COMPLETA])


@app.route("/pacientes/<int:pid>/traspaso", methods=["GET", "POST"])
def traspaso(pid):
    """Cambiar de estudiante: queda el resumen de lo que trabajó el anterior."""
    p = paciente(pid)
    if not p or quien()[2] != "facultad" or p["finalizado_en"]:  # un paciente con alta ya no cambia de estudiante
        return redirect(url_for("pacientes"))
    estudiantes = [(c["id"], c["nombre"]) for c in cuentas().values() if c["rol"] == "estudiante" and c["activa"]]
    if request.method == "POST":
        nuevo = request.form.get("estudiante", type=int)
        resumen = request.form.get("resumen", "").strip()
        if nuevo not in dict(estudiantes) or nuevo == p["estudiante_id"]:
            flash("Elija el estudiante que recibe al paciente.", "error")
        elif not resumen:
            flash("Escriba qué se le hizo al paciente y qué trabajó el estudiante anterior.", "error")
        else:
            with bd().transaction():
                sql("INSERT INTO traspasos (paciente_id, de_id, a_id, resumen, hecho_por_id) VALUES (%s, %s, %s, %s, %s)",
                    pid, p["estudiante_id"], nuevo, resumen, quien()[0])
                sql("UPDATE pacientes SET estudiante_id = %s WHERE id = %s", nuevo, pid)
                anotar(f"Pasó a {p['nombre']} de {nombre_de(p['estudiante_id'])} a {nombre_de(nuevo)}")
            flash(f"{p['nombre']} pasó a {nombre_de(nuevo)}. El trabajo anterior quedó archivado.", "ok")
            return redirect(url_for("expediente", pid=pid))
    return render_template("traspaso-de-paciente.html", **comun(), p=p, estudiantes=estudiantes, nombre_de=nombre_de)


@app.route("/pacientes/<int:pid>/cerrar", methods=["GET", "POST"])
def cerrar(pid):
    """Solo la Facultad: da de alta al paciente, anula el alta o elimina al paciente."""
    p = paciente(pid)
    yo, _, rol = quien()
    if not p or rol != "facultad":
        return redirect(url_for("pacientes"))
    if request.method == "POST":
        accion, texto = request.form.get("accion"), request.form.get("texto", "").strip()
        if accion == "finalizar" and not p["finalizado_en"]:
            if not texto:
                flash("Escriba cómo terminó el tratamiento del paciente.", "error")
            else:
                sql("UPDATE pacientes SET finalizado_en = now(), finalizado_por_id = %s, finalizado_resumen = %s"
                    " WHERE id = %s", yo, texto, pid)
                anotar(f"Dio de alta a {p['nombre']}: {texto}")
                flash(f"{p['nombre']} recibió el alta. Su expediente ya no se puede cambiar.", "ok")
                return redirect(url_for("expediente", pid=pid))
        elif accion == "reabrir" and p["finalizado_en"]:
            sql("UPDATE pacientes SET finalizado_en = NULL, finalizado_por_id = NULL, finalizado_resumen = ''"
                " WHERE id = %s", pid)
            anotar(f"Anuló el alta de {p['nombre']}")
            flash(f"Se anuló el alta de {p['nombre']}.", "ok")
            return redirect(url_for("expediente", pid=pid))
        elif accion == "eliminar":
            # Se pide la cedula para que no se borre a nadie por un clic equivocado
            if sin_signos(request.form.get("cedula")) != sin_signos(p["cedula"]) or not texto:
                flash("Para eliminarlo escriba la cédula del paciente y el motivo.", "error")
            elif sql("SELECT 1 FROM tratamientos WHERE paciente_id = %s AND verificado_por_id IS NOT NULL", pid).fetchone():
                flash(f"{p['nombre']} tiene tratamientos firmados por el docente: no se puede eliminar."
                      " Si terminó su tratamiento, dele de alta.", "error")
            else:
                # RNF07: no se borra nada; deja de verse y la Facultad lo puede restaurar desde Pacientes.
                # Sus citas que vienen se cancelan para que la clínica quede libre a esa hora
                with bd().transaction():
                    sql("UPDATE citas SET estado = 'cancelada', motivo_cancelacion = 'Se eliminó al paciente'"
                        " WHERE paciente_id = %s AND estado IN ('programada', 'confirmada') AND inicio > now()", pid)
                    sql("UPDATE pacientes SET eliminado_en = now(), eliminado_por_id = %s, eliminado_motivo = %s"
                        " WHERE id = %s", yo, texto, pid)
                    anotar(f"Eliminó al paciente {p['nombre']} ({p['cedula']}): {texto}")
                flash(f"{p['nombre']} fue eliminado. Su expediente se conserva y se puede restaurar.", "ok")
                return redirect(url_for("pacientes"))
        return redirect(url_for("cerrar", pid=pid))
    return render_template("dar-de-alta-o-eliminar-paciente.html", **comun(), p=p, nombre_de=nombre_de,
                           pendientes=[t for t in plan_de(pid) if not t["cita_id"]])


def firma_valida(firma):
    """True si la firma (data:image/png;base64,...) es de verdad una imagen PNG."""
    try:
        with Image.open(io.BytesIO(base64.b64decode(firma.split(",", 1)[1], validate=True))) as imagen:
            imagen.verify()
            return imagen.format == "PNG"
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


@app.route("/pacientes/<int:pid>/consentimiento", methods=["GET", "POST"])
def consentimiento(pid):
    """Consentimiento informado del paciente, que firma con el dedo o el mouse. El docente no firma."""
    p = paciente(pid)
    if not p:
        return redirect(url_for("pacientes"))
    if request.method == "POST" and quien()[2] == "estudiante":
        firma = request.form.get("firma", "")
        if not firma.startswith("data:image/png;base64,"):
            flash("Falta la firma del paciente: dibújela con el dedo o el mouse.", "error")
        elif len(firma) > FIRMA_MAXIMA or not firma_valida(firma):
            flash("La firma no se pudo leer. Bórrela y vuelva a dibujarla.", "error")
        else:
            sql("UPDATE pacientes SET firma = %s, firmado_en = now() WHERE id = %s", firma, pid)
            anotar(f"Recogió la firma del consentimiento informado de {p['nombre']}")
            flash("Consentimiento informado firmado. Ya se puede imprimir.", "ok")
        return redirect(url_for("consentimiento", pid=pid))
    return render_template("consentimiento-informado.html", **comun(), p=p, nombre_de=nombre_de)


@app.route("/citas", methods=["GET", "POST"])
def citas():
    """Las citas de los pacientes que se ven. El estudiante agenda las de sus pacientes y quedan esperando a su
    profesor; el profesor las aprueba (o las rechaza) y también puede agendarlas él, ya aprobadas. La Facultad las ve."""
    yo, _, rol = quien()
    accion = request.form.get("accion")
    if request.method == "POST" and accion in ("cancelar", "estado", "reprogramar", "aprobar", "rechazar"):
        cita = sql(CITAS + " WHERE c.id = %s", request.form.get("id", type=int)).fetchone()
        p = cita and paciente(cita["paciente_id"])
        if p and rol == "estudiante" and accion in ("cancelar", "estado", "reprogramar"):
            cambiar_cita(cita, p, accion)
        elif p and rol == "profesor" and accion in ("aprobar", "rechazar"):
            decidir_cita(cita, p, accion)
        return redirect(url_for("citas"))
    if request.method == "POST" and rol in ("estudiante", "profesor"):
        p = paciente(request.form.get("paciente_id", type=int))
        rango, sala_id = datos_de_cita(request.form)
        razon = request.form.get("razon", "").strip()
        if not (p and razon):
            flash("Elija el paciente, la fecha, la hora, la clínica y la razón de la cita.", "error")
        elif rol == "profesor" and not es_profesor_de(yo, p["estudiante_id"]):
            flash("Solo puede agendar citas de los estudiantes de sus grupos.", "error")
        elif error := error_de_cita(rango, sala_id, p["id"], p["estudiante_id"]):
            flash(error, "error")
        else:
            c = crear_cita(p, rango, sala_id, razon)
            flash("Cita agendada." if c["aprobado_en"] else "Cita agendada; espera la aprobación de su profesor.", "ok")
        return redirect(url_for("citas"))
    condicion, args = visibles("p")
    return render_template("citas.html", **comun(), hoy=hoy(), salas=todas_las_salas(), pacientes=mis_pacientes(),
                           citas=citas_de(condicion, *args, orden="c.inicio DESC"), nombre_de=nombre_de,
                           activas=ACTIVAS, color_cita=COLOR_CITA, estados_cita=ESTADOS_CITA, siguiente=SIGUIENTE,
                           duraciones=DURACIONES, apertura=APERTURA, cierre=CIERRE)


def decidir_cita(cita, p, accion):
    """El profesor aprueba la cita que agendó su estudiante (la base revisa que sea de sus clases) o la rechaza,
    que la deja cancelada con el motivo."""
    if cita["aprobado_en"] or cita["estado"] != "programada":
        flash("Esa cita ya no espera aprobación.", "error")
    elif accion == "aprobar":
        sql("UPDATE citas SET aprobado_por_id = %s WHERE id = %s", quien()[0], cita["id"])
        anotar(f"Aprobó la cita de {p['nombre']} del {dmy(cita['fecha'])} a las {cita['hora']}")
        avisar_cita(p, cita["fecha"], cita["hora"], cita["sala"], "agendada")
        flash("Cita aprobada.", "ok")
    elif not (motivo := request.form.get("motivo", "").strip()[:MOTIVO_MAXIMO]):
        flash("Escriba por qué rechaza la cita.", "error")
    else:
        sql("UPDATE citas SET estado = 'cancelada', motivo_cancelacion = %s WHERE id = %s",
            "Rechazada por el profesor: " + motivo, cita["id"])
        anotar(f"Rechazó la cita de {p['nombre']} del {dmy(cita['fecha'])}: {motivo}")
        flash("Cita rechazada; el estudiante verá el motivo.", "ok")


def cambiar_cita(cita, p, accion):
    """El estudiante a cargo confirma, marca como atendida o como no se presentó, reprograma o cancela una cita
    (RF11). Nada se borra: la cita queda en el historial del paciente con su estado."""
    cuando = f"{dmy(cita['fecha'])} a las {cita['hora']}"
    nuevo = "cancelada" if accion == "cancelar" else request.form.get("estado", "")
    if cita["estado"] not in ACTIVAS:
        flash(f"Esa cita ya está {ESTADOS_CITA[cita['estado']].lower()}: ya no se cambia.", "error")
    elif accion == "reprogramar":
        rango, sala_id = datos_de_cita(request.form)
        if cita["fecha"] < hoy():
            flash("Esa cita ya pasó: márquela como atendida o como que no se presentó.", "error")
        elif error := error_de_cita(rango, sala_id, p["id"], cita["estudiante_id"], cita["id"]):
            flash(error, "error")
        else:
            # La cita cambia de hora: vuelve a esperar la aprobación del profesor
            sql("UPDATE citas SET inicio = %s, fin = %s, sala_id = %s, estado = 'programada', recordada_en = NULL,"
                " aprobado_por_id = NULL, aprobado_en = NULL WHERE id = %s", rango[0], rango[1], sala_id, cita["id"])
            anotar(f"Reprogramó la cita de {p['nombre']} del {cuando} al {rango[0]:%d/%m/%Y} a las {rango[0]:%H:%M}")
            flash("Cita reprogramada; espera otra vez la aprobación del profesor.", "ok")
    elif nuevo not in SIGUIENTE[cita["estado"]]:
        flash("Elija qué pasó con la cita.", "error")
    elif nuevo in ("confirmada", "atendida") and not cita["aprobado_en"]:
        flash("Esa cita todavía no la aprueba el profesor: no se puede confirmar ni atender.", "error")
    elif nuevo in ("confirmada", "cancelada") and cita["fecha"] < hoy():
        # Las citas pasadas no se cancelan ni se confirman: son historial
        flash("Esa cita ya pasó: márquela como atendida o como que no se presentó.", "error")
    elif nuevo in ("atendida", "no_asistio") and cita["fecha"] > hoy():
        flash("Una cita se marca como atendida o como que no se presentó el día de la cita o después.", "error")
    elif nuevo == "cancelada" and not request.form.get("motivo", "").strip():
        flash("Escriba el motivo de la cancelación.", "error")
    elif nuevo in ("cancelada", "no_asistio") and sql("SELECT 1 FROM tratamientos WHERE cita_id = %s",
                                                      cita["id"]).fetchone():
        flash("En esa cita ya se anotaron tratamientos realizados: no se puede cancelar.", "error")
    else:
        motivo = request.form.get("motivo", "").strip()[:MOTIVO_MAXIMO] if nuevo == "cancelada" else ""
        indicaciones = request.form.get("indicaciones", "").strip()[:MOTIVO_MAXIMO] if nuevo == "atendida" else ""
        sql("UPDATE citas SET estado = %s, motivo_cancelacion = %s, indicaciones = %s WHERE id = %s",
            nuevo, motivo, indicaciones, cita["id"])
        anotar(f"Cita de {p['nombre']} del {cuando}: {ESTADOS_CITA[nuevo].lower()}" + (f" ({motivo})" if motivo else ""))
        flash(f"Cita {ESTADOS_CITA[nuevo].lower()}.", "ok")


@app.route("/salas", methods=["GET", "POST"])
def salas():
    """Plano de las clínicas, acomodadas como en las salas reales, con un check si están habilitadas o una X si no.
    El estudiante reporta las clínicas que no funcionan y la Facultad las marca como solucionadas."""
    yo, _, rol = quien()
    if request.method == "POST":
        accion = request.form.get("accion")
        r = s = None
        if rol == "estudiante" and accion == "reportar":
            s = sql("SELECT id, nombre FROM salas WHERE id = %s", request.form.get("sala", type=int)).fetchone()
            motivo, tipo = request.form.get("motivo", "").strip(), request.form.get("tipo", "equipo")
            if not s or not motivo or tipo not in TIPOS_FALLA:
                flash("Elija la clínica y escriba qué es lo que no funciona.", "error")
            elif len(motivo) > MOTIVO_MAXIMO:
                flash(f"El motivo puede tener hasta {MOTIVO_MAXIMO} caracteres.", "error")
            else:
                with bd().transaction():
                    nuevo = sql("INSERT INTO reportes (sala_id, tipo, descripcion, reportado_por_id) VALUES (%s, %s, %s, %s)"
                                " ON CONFLICT (sala_id) WHERE resuelto_en IS NULL DO NOTHING RETURNING id",
                                s["id"], tipo, motivo, yo).fetchone()
                    if nuevo:
                        sql("UPDATE salas SET habilitada = false WHERE id = %s", s["id"])
                        anotar(f"Reportó {s['nombre']} ({TIPOS_FALLA[tipo].lower()}): {motivo}")
                if nuevo:
                    flash(f"{s['nombre']} quedó como no funcional. La Facultad fue notificada.", "ok")
                else:
                    flash(f"{s['nombre']} ya tiene una falla reportada; la Facultad ya está avisada.", "error")
        elif rol == "facultad" and accion == "resolver":
            with bd().transaction():
                r = sql("UPDATE reportes SET resuelto_por_id = %s, resuelto_en = now()"
                        " WHERE id = %s AND resuelto_en IS NULL RETURNING sala_id, descripcion",
                        yo, request.form.get("reporte", type=int)).fetchone()
                if r:
                    s = sql("UPDATE salas SET habilitada = true WHERE id = %s RETURNING nombre", r["sala_id"]).fetchone()
                    anotar(f"Solucionó la falla de {s['nombre']}: {r['descripcion']}")
            if r:
                flash(f"{s['nombre']} quedó solucionada y habilitada otra vez.", "ok")
        elif rol == "facultad" and accion == "agregar":
            nombre, en_sala = request.form.get("nombre", "").strip(), request.form.get("en_sala", type=int)
            if not nombre or en_sala not in GRUPOS:
                flash("Escriba el nombre de la clínica y elija si es de pregrado o de posgrado.", "error")
            elif sql("SELECT 1 FROM salas WHERE lower(nombre) = lower(%s)", nombre).fetchone():
                flash("Ya existe una clínica con ese nombre.", "error")
            else:
                sql("INSERT INTO salas (nombre, en_sala) VALUES (%s, %s)", nombre, en_sala)
                anotar(f"Agregó {nombre} en {GRUPOS[en_sala]}")
                flash(f"{nombre} agregada.", "ok")
        elif rol == "facultad":
            s = sql("UPDATE salas SET habilitada = NOT habilitada WHERE id = %s RETURNING nombre, habilitada",
                    request.form.get("sala", type=int)).fetchone()
            if s:
                anotar(f"Marcó {s['nombre']} como " + ("habilitada" if s["habilitada"] else "no habilitada"))
        return redirect(url_for("salas"))
    historial = sql("SELECT s.nombre, r.tipo, r.descripcion AS motivo, r.reportado_por_id AS reporto,"
                    " r.resuelto_por_id AS resuelto_por,"
                    " to_char(r.creado_en AT TIME ZONE 'America/Managua', 'DD/MM/YYYY HH24:MI') AS cuando,"
                    " to_char(r.resuelto_en AT TIME ZONE 'America/Managua', 'DD/MM/YYYY HH24:MI') AS resuelto"
                    " FROM reportes r JOIN salas s ON s.id = r.sala_id WHERE r.resuelto_en IS NOT NULL"
                    " ORDER BY r.resuelto_en DESC LIMIT 100").fetchall() if rol != "estudiante" else []
    return render_template("clinicas.html", **comun(), salas=todas_las_salas(), nombre_de=nombre_de,
                           motivo_maximo=MOTIVO_MAXIMO, tipos_falla=TIPOS_FALLA, historial=historial)


@app.route("/pacientes/<int:pid>/odontograma", methods=["GET", "POST"])
def odontograma(pid):
    """Fotos del paciente y odontograma digital. El estudiante a cargo los llena y pide la revisión;
    el profesor lo aprueba o lo devuelve con lo que hay que corregir."""
    p = paciente(pid)
    if not p:
        return redirect(url_for("pacientes"))
    yo, _, rol = quien()
    if request.method == "POST":
        accion = request.form.get("accion")
        # La foto tambien se sube desde el periodontograma, y se vuelve a el
        volver = url_for("periodontograma" if request.form.get("volver") == "periodontograma" else "odontograma", pid=pid)
        if rol == "estudiante" and accion in ("diente", "foto"):
            if accion == "diente":
                d, estado = request.form.get("diente", type=int), request.form.get("estado")
                nota = request.form.get("nota", "").strip()
                caras = {c: request.form.get(f"cara_{c}", "") for c in SUPERFICIES}
                # rojo o azul: solo los estados que en el papel pueden ser necesidad o trabajo efectuado
                hecho = estado in EFECTUADOS and "hecho" in request.form
                abreviaturas = [a for a in ABREVIATURAS if a in request.form.getlist("abreviaturas")]
                if (d not in DIENTES or estado not in ESTADOS or not set(caras.values()) <= {"", *HALLAZGOS_CARA}
                        or len(abreviaturas) != len(set(request.form.getlist("abreviaturas")))):
                    flash("Elija el diente, su estado, lo que tiene cada cara y las abreviaturas de la lista.", "error")
                    return redirect(url_for("odontograma", pid=pid))
                caras = {c: h for c, h in caras.items() if h}
                que = f"el diente {d}: {resumen_del_diente(d, estado, caras, nota, hecho, abreviaturas)}"
                guardar = [("INSERT INTO dientes (paciente_id, diente, estado, nota, hecho, abreviaturas)"
                            " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (paciente_id, diente) DO UPDATE SET"
                            " estado = excluded.estado, nota = excluded.nota, hecho = excluded.hecho,"
                            " abreviaturas = excluded.abreviaturas", pid, d, estado, nota, hecho, abreviaturas),
                           ("DELETE FROM caras WHERE paciente_id = %s AND diente = %s", pid, d),
                           *(("INSERT INTO caras (paciente_id, diente, cara, hallazgo) VALUES (%s, %s, %s, %s)",
                              pid, d, c, h) for c, h in caras.items())]
            else:
                imagen = foto_jpeg(request.files.get("foto"))
                if not imagen:
                    flash("Elija una foto JPG o PNG de hasta 5 MB, o tómela con la cámara.", "error")
                    return redirect(volver)
                tipo = request.form.get("tipo", "intraoral")
                tipo = tipo if tipo in TIPOS_FOTO else "intraoral"
                que = f"una foto {TIPOS_FOTO[tipo].lower()}" if tipo != "radiografia" else "una radiografía"
                guardar = [("INSERT INTO fotos (paciente_id, tipo, url, descripcion) VALUES (%s, %s, %s, %s)", pid, tipo,
                            guardar_archivo("fotos", imagen), request.form.get("descripcion", "").strip() or None)]
            with bd().transaction():
                for consulta in guardar:
                    sql(*consulta)
                # Si ya estaba aprobado y se cambia, el profesor lo tiene que volver a revisar
                sql("UPDATE pacientes SET odonto_revision = '' WHERE id = %s AND odonto_revision = 'aprobada'", pid)
                anotar(f"Anotó en el odontograma de {p['nombre']} {que}")
            flash("Foto guardada." if accion == "foto" else "Diente guardado.", "ok")
        elif rol == "estudiante" and accion == "observaciones" and not p["finalizado_en"]:
            texto = request.form.get("observaciones", "").strip()[:OBSERVACIONES_MAXIMO]
            with bd().transaction():  # son parte del odontograma: si ya estaba aprobado, se vuelve a revisar
                sql("UPDATE pacientes SET odonto_observaciones = %s,"
                    " odonto_revision = CASE odonto_revision WHEN 'aprobada' THEN '' ELSE odonto_revision END"
                    " WHERE id = %s", texto, pid)
                anotar(f"Anotó las observaciones del odontograma de {p['nombre']}")
            flash("Observaciones guardadas.", "ok")
        elif rol == "estudiante" and accion == "pedir":  # el odontograma es digital: no pide foto
            if sql("UPDATE pacientes SET odonto_revision = 'pedida' WHERE id = %s"
                   " AND odonto_revision IN ('', 'devuelta') RETURNING id", pid).fetchone():
                anotar(f"Pidió la revisión del odontograma de {p['nombre']}")
                flash("Revisión pedida. El profesor la verá en su Inicio.", "ok")
        elif rol == "profesor" and accion in ("aprobar", "devolver"):
            nota = request.form.get("nota", "").strip()
            if accion == "devolver" and not nota:
                flash("Escriba qué tiene que corregir el estudiante.", "error")
            elif sql("UPDATE pacientes SET odonto_revision = %s, odonto_revisor_id = %s, odonto_nota = %s,"
                     # la primera aprobación deja fijo el odontograma inicial; el vigente es el de tratamiento
                     " odonto_inicial = CASE WHEN %s THEN coalesce(odonto_inicial, %s::jsonb) ELSE odonto_inicial END"
                     " WHERE id = %s AND odonto_revision = 'pedida' RETURNING id",
                     "aprobada" if accion == "aprobar" else "devuelta", yo, nota, accion == "aprobar",
                     json.dumps({"dientes": {d: {k: f[k] for k in ("estado", "nota", "hecho", "abreviaturas")}
                                             for d, f in dientes_de(pid).items()}, "caras": caras_de(pid),
                                 "fecha": hoy()}), pid).fetchone():
                anotar(("Aprobó el odontograma de " if accion == "aprobar" else "Devolvió el odontograma de ")
                       + p["nombre"] + (f": {nota}" if nota else ""))
                flash("Odontograma aprobado." if accion == "aprobar" else "Odontograma devuelto al estudiante.", "ok")
        return redirect(volver)
    elegido = request.args.get("diente", type=int)
    # El inicial (lo que había al aprobarlo por primera vez) se ve tal cual quedó; el de tratamiento es el vigente
    inicial = request.args.get("vista") == "inicial" and p["odonto_inicial"]
    if inicial:
        dientes = {int(d): f for d, f in inicial["dientes"].items()}
        caras = {int(d): c for d, c in inicial["caras"].items()}
    else:
        dientes, caras = dientes_de(pid), caras_de(pid)
    editable = rol == "estudiante" and not p["finalizado_en"] and not inicial
    return render_template(
        "odontograma.html", **comun(), p=p, nombre_de=nombre_de, arriba=ARRIBA, abajo=ABAJO,
        temporales_arriba=TEMPORALES_ARRIBA, temporales_abajo=TEMPORALES_ABAJO, estados=ESTADOS,
        hallazgos_cara=HALLAZGOS_CARA, superficies=SUPERFICIES, revisiones=REVISIONES, tipos_foto=TIPOS_FOTO,
        efectuados=EFECTUADOS, abreviaturas=ABREVIATURAS, inicial=inicial, cpo=cpo_de(dientes, caras),
        elegido=elegido if editable and elegido in DIENTES else None,
        dientes=dientes, caras=caras, editable=editable, observaciones_maximo=OBSERVACIONES_MAXIMO,
        hallazgos=[d for d in sorted(DIENTES) if d in caras or (d in dientes and (dientes[d]["estado"] != "sano"
                                                                                  or dientes[d]["abreviaturas"]))],
        hay_temporales=any(d > 50 for d in [*dientes, *caras]),
        fotos=sql("SELECT id, tipo, descripcion, to_char(creado_en AT TIME ZONE 'America/Managua', 'DD/MM/YYYY HH24:MI')"
                  " AS cuando FROM fotos WHERE paciente_id = %s ORDER BY id DESC", pid).fetchall())


@app.route("/pacientes/<int:pid>/fotos/<int:fid>.jpg")
def foto(pid, fid):
    # Solo la ve quien puede ver al paciente
    f = paciente(pid) and sql("SELECT url FROM fotos WHERE id = %s AND paciente_id = %s", fid, pid).fetchone()
    if not f:
        return redirect(url_for("pacientes"))
    return ver_archivo(f["url"])


# Periodontograma de la Facultad, igual que la hoja: numeración Universal (1 a 32), una casilla por diente en cada
# cara (facial y palatina o lingual) y los dos exámenes con su fecha en la misma hoja. En el examen inicial se anotan
# el nivel de inserción (NI), la bolsa (Bol) y el margen gingival (MG); en la reevaluación, NI y Bol. La movilidad,
# la furca, la impactación de alimentos y el contacto abierto son del diente: van en la fila del examen inicial
FURCA = {14, 24, *(d for d in PERMANENTES if d % 10 >= 6)}  # dientes con furca: molares y primeros premolares superiores
EXAMENES = {1: "Examen inicial", 2: "Reevaluación"}
CAMPOS_EXAMEN = {1: ("ni", "bol", "mg"), 2: ("ni", "bol")}
RANGOS_PERIO = {"ni": (-15, 30), "bol": (0, 15), "mg": (-15, 15)}  # milímetros
COLUMNA_PERIO = {"ni": "nivel", "bol": "bolsa", "mg": "mg"}
CARAS_PERIO = ("v", "l")  # facial y palatina o lingual: índices 0 y 1 de cada arreglo
SIMBOLO_FURCA = {1: "^", 2: "Δ", 3: "▲"}  # lesión de furca tipo I, II y III, como en la simbología de la hoja
# Hoja 2 del periodontograma de la Facultad (pacientes.perio_examen): lo que se puede marcar de cada grupo
# (lo guardado son estas opciones: si se cambia una, lo ya marcado con la anterior deja de verse)...
EXAMEN_PERIO = {
    "color": ("Color", ("Rosado pálido", "Rosa", "Púrpura")),
    "textura": ("Textura", ("Punteada", "Lisa-brillante", "Rugosa")),
    "consistencia": ("Consistencia", ("Firme", "Edematosa", "Fibroedematosa")),
    "papila": ("Papila", ("Agrandada", "Triangulares", "Socavadas")),
    "contorno": ("Control marginal", ("Regular", "Irregular", "Recesión")),
    "exudado": ("Exudado", ("Seroso", "Hemorrágico", "Purulento")),
    "vestibular": ("Área vestibular", ("Frenillo anormal", "Vestíbulo corto", "Insuficiente encía adherida")),
    "calculo": ("Cálculo", ("Subgingival", "Supragingival")),
    "radiograficos": ("Hallazgos radiográficos", ("Pérdida ósea horizontal", "Pérdida ósea vertical",
                                                  "Pérdida de lámina dura", "Presencia de terceras molares",
                                                  "Ligamento periodontal ensanchado", "Áreas radiculares"))}
# ... y lo que se escribe
TEXTOS_PERIO = {"local": "Local", "sistemico": "Sistémico", "otros": "Otros", "diagnostico": "Diagnóstico",
                "pronostico": "Pronóstico"}

def universal(d):
    """El número del diente permanente en el sistema Universal (1 a 32), el del periodontograma en papel:
    18 -> 1, 21 -> 9, 38 -> 17, 48 -> 32."""
    cuadrante, n = divmod(d, 10)
    return {1: 9 - n, 2: 8 + n, 3: 25 - n, 4: 24 + n}[cuadrante]

app.jinja_env.globals["universal"] = universal

def leer_examen_perio(form):
    """La hoja 2 tal como se marcó y escribió; None si trae una opción que no es de la lista."""
    datos = {}
    for clave, (_, opciones) in EXAMEN_PERIO.items():
        elegidas = form.getlist(clave)
        if not set(elegidas) <= set(opciones):
            return None
        if elegidas:
            datos[clave] = [o for o in opciones if o in elegidas]
    for clave in TEXTOS_PERIO:
        if texto := form.get(clave, "").strip()[:OBSERVACIONES_MAXIMO]:
            datos[clave] = texto
    return datos

def periodontograma_de(pid, examen=1):
    """{diente: fila} de un examen del periodontograma, y sus índices: cuántas caras se sondearon, % que sangran,
    bolsa y NI promedio y cuántas caras tienen bolsas de 4 y de 6 mm o más. Sin caras sondeadas, 0."""
    filas = {f["diente"]: f for f in sql("SELECT * FROM periodonto WHERE paciente_id = %s AND examen = %s", pid, examen)}
    medidos = [(f["bolsa"][c], f["nivel"][c] if f["nivel"] else None, bool(f["sangra"] and f["sangra"][c]))
               for f in filas.values() for c in (0, 1) if f["bolsa"] and f["bolsa"][c] is not None]
    n = len(medidos)
    niveles = [m[1] for m in medidos if m[1] is not None]
    return filas, n and {"sitios": n, "sangrado": round(100 * sum(m[2] for m in medidos) / n),
                         "sondaje": round(sum(m[0] for m in medidos) / n, 1),
                         "nic": round(sum(niveles) / len(niveles), 1) if niveles else "—",
                         "bolsas4": sum(m[0] >= 4 for m in medidos), "bolsas6": sum(m[0] >= 6 for m in medidos)}

def leer_periodontograma(form, ausentes):
    """Las filas escritas en la hoja, por (diente, examen), y los dientes con algún valor fuera de rango."""
    def numero(nombre, minimo, maximo):
        texto = form.get(nombre, "").strip()
        if not texto:
            return None
        if not re.fullmatch(r"-?\d{1,2}", texto) or not minimo <= int(texto) <= maximo:
            raise ValueError(nombre)
        return int(texto)
    filas, malos = {}, []
    for d in sorted(PERMANENTES - ausentes):
        try:
            for e, campos in CAMPOS_EXAMEN.items():
                f = {COLUMNA_PERIO[c]: [numero(f"{c}{e}{cara}_{d}", *RANGOS_PERIO[c]) if c in campos else None
                                        for cara in CARAS_PERIO] for c in COLUMNA_PERIO}
                f["sangra"] = [f"sg{e}{cara}_{d}" in form for cara in CARAS_PERIO]
                del_diente = e == 1  # lo del diente va con el examen inicial
                f.update(movilidad=numero(f"mov{d}", 0, 3) if del_diente else None,
                         furca=(numero(f"fur{d}", 0, 3) or None) if del_diente and d in FURCA else None,
                         impactacion=del_diente and f"imp{d}" in form, contacto_abierto=del_diente and f"con{d}" in form)
                filas[d, e] = f
        except ValueError:
            malos.append(d)
    return filas, malos

def fila_vacia(f):
    return (all(x is None for x in f["nivel"] + f["bolsa"] + f["mg"]) and not any(f["sangra"])
            and f["movilidad"] is None and not f["furca"] and not f["impactacion"] and not f["contacto_abierto"])

def valores_de(por_examen):
    """Lo guardado de los dos exámenes ({examen: {diente: fila}}), con los nombres de los campos de la hoja."""
    v = {}
    for e, filas in por_examen.items():
        for d, f in filas.items():
            for c, columna in COLUMNA_PERIO.items():
                for i, cara in enumerate(CARAS_PERIO):
                    if f[columna] and f[columna][i] is not None:
                        v[f"{c}{e}{cara}_{d}"] = str(f[columna][i])
            for i, cara in enumerate(CARAS_PERIO):
                if f["sangra"] and f["sangra"][i]:
                    v[f"sg{e}{cara}_{d}"] = "1"
            if e == 1:
                for campo in ("movilidad", "furca"):
                    if f[campo] is not None:
                        v[f"{campo[:3]}{d}"] = str(f[campo])
                for campo in ("impactacion", "contacto_abierto"):
                    if f[campo]:
                        v[f"{campo[:3]}{d}"] = "1"
    return v


@app.route("/pacientes/<int:pid>/periodontograma", methods=["GET", "POST"])
def periodontograma(pid):
    """Periodontograma con el formato de la Facultad (hoja 1: NI, Bol y MG por cara, movilidad, furca, impactación
    y contacto abierto, en dos exámenes con fecha; hoja 2: examen periodontal). Lo llena el estudiante a cargo y pide
    la revisión con al menos una foto del paciente; el profesor lo aprueba o lo devuelve."""
    p = paciente(pid)
    if not p:
        return redirect(url_for("pacientes"))
    yo, _, rol = quien()
    editable = rol == "estudiante" and not p["finalizado_en"]
    ausentes = {f["diente"] for f in sql("SELECT diente FROM dientes WHERE paciente_id = %s AND estado = 'ausente'", pid)}
    aqui = url_for("periodontograma", pid=pid)
    escrito = None
    accion = request.form.get("accion", "guardar")
    if request.method == "POST" and editable and accion == "pedir":
        if not sql("SELECT 1 FROM fotos WHERE paciente_id = %s AND tipo <> 'radiografia'", pid).fetchone():
            flash("Antes de pedir la revisión suba una foto del paciente (intraoral o extraoral).", "error")
        elif not periodontograma_de(pid, 1)[1]:
            flash("Antes de pedir la revisión anote las bolsas del examen inicial.", "error")
        elif sql("UPDATE pacientes SET perio_revision = 'pedida' WHERE id = %s"
                 " AND perio_revision IN ('', 'devuelta') RETURNING id", pid).fetchone():
            anotar(f"Pidió la revisión del periodontograma de {p['nombre']}")
            flash("Revisión pedida. El profesor la verá en su Inicio.", "ok")
        return redirect(aqui)
    if request.method == "POST" and rol == "profesor" and accion in ("aprobar", "devolver") and not p["finalizado_en"]:
        nota = request.form.get("nota", "").strip()
        if accion == "devolver" and not nota:
            flash("Escriba qué tiene que corregir el estudiante.", "error")
        elif sql("UPDATE pacientes SET perio_revision = %s, perio_revisor_id = %s, perio_nota = %s"
                 " WHERE id = %s AND perio_revision = 'pedida' RETURNING id",
                 "aprobada" if accion == "aprobar" else "devuelta", yo, nota, pid).fetchone():
            anotar(("Aprobó el periodontograma de " if accion == "aprobar" else "Devolvió el periodontograma de ")
                   + p["nombre"] + (f": {nota}" if nota else ""))
            flash("Periodontograma aprobado." if accion == "aprobar" else "Periodontograma devuelto al estudiante.", "ok")
        return redirect(aqui)
    if request.method == "POST" and editable and accion == "hoja2":
        datos = leer_examen_perio(request.form)
        if datos is None:
            flash("Marque solo las opciones de la lista.", "error")
        else:
            with bd().transaction():  # es parte del periodontograma: si ya estaba aprobado, se vuelve a revisar
                sql("UPDATE pacientes SET perio_examen = %s::jsonb,"
                    " perio_revision = CASE perio_revision WHEN 'aprobada' THEN '' ELSE perio_revision END"
                    " WHERE id = %s", json.dumps(datos), pid)
                anotar(f"Actualizó el examen periodontal (hoja 2) de {p['nombre']}")
            flash("Examen periodontal guardado.", "ok")
        return redirect(aqui + "#hoja2")
    if request.method == "POST" and editable and accion == "guardar":
        nuevas, malos = leer_periodontograma(request.form, ausentes)
        fechas = {e: request.form.get(f"fecha{e}", "") for e in EXAMENES}
        if any(f and not fecha_o_nada(f) for f in fechas.values()):
            flash("Elija la fecha de cada examen en el calendario.", "error")
            escrito = request.form  # se vuelve a mostrar lo escrito, para no perderlo
        elif malos:
            flash("Revise " + ("el diente " if len(malos) == 1 else "los dientes ")
                  + ", ".join(str(universal(d)) for d in malos)
                  + ": NI de -15 a 30 mm, bolsa de 0 a 15 mm, MG de -15 a 15 mm, movilidad y furca de 0 a 3.", "error")
            escrito = request.form
        else:
            with bd().transaction():
                sql("DELETE FROM periodonto WHERE paciente_id = %s", pid)
                for (d, e), f in nuevas.items():
                    if not fila_vacia(f):
                        sql("INSERT INTO periodonto (paciente_id, diente, examen, movilidad, furca, impactacion,"
                            " contacto_abierto, nivel, bolsa, mg, sangra) VALUES (%s, %s, %s, %s, %s, %s, %s,"
                            " %s::smallint[], %s::smallint[], %s::smallint[], %s::boolean[])",
                            pid, d, e, f["movilidad"], f["furca"], f["impactacion"], f["contacto_abierto"],
                            f["nivel"], f["bolsa"], f["mg"], f["sangra"])
                sql("UPDATE pacientes SET perio_fecha_1 = %s, perio_fecha_2 = %s WHERE id = %s",
                    fechas[1] or None, fechas[2] or None, pid)
                # Si ya estaba aprobado y se cambia, el profesor lo tiene que volver a revisar
                sql("UPDATE pacientes SET perio_revision = '' WHERE id = %s AND perio_revision = 'aprobada'", pid)
                anotar(f"Actualizó el periodontograma de {p['nombre']}")
            flash("Periodontograma guardado.", "ok")
            return redirect(aqui)
    examenes = {e: periodontograma_de(pid, e) for e in EXAMENES}
    # Como en la hoja: arriba del 1 al 16 (18 a 28) con la cara facial arriba y la palatina abajo; abajo del 32 al
    # 17 (48 a 38) con la lingual arriba y la facial abajo
    arcadas = [{"superior": superior, "arriba": arriba, "abajo": abajo,
                "dientes": [{"d": d, "u": universal(d), "ausente": d in ausentes, "furca": d in FURCA,
                             "tipo": tipo_de_diente(d)} for d in lista]}
               for lista, superior, arriba, abajo in ((ARRIBA, True, ("v", "Facial"), ("l", "Palatino")),
                                                      (ABAJO, False, ("l", "Lingual"), ("v", "Facial")))]
    return render_template("periodontograma.html", **comun(), p=p, nombre_de=nombre_de, revisiones=REVISIONES,
                           editable=editable, arcadas=arcadas, examenes=EXAMENES, examen_perio=EXAMEN_PERIO,
                           textos_perio=TEXTOS_PERIO, simbolo_furca=SIMBOLO_FURCA, hoja2=p["perio_examen"] or {},
                           indices={e: i for e, (_, i) in examenes.items()},
                           tipos_foto=TIPOS_FOTO, fotos=sql("SELECT tipo FROM fotos WHERE paciente_id = %s", pid).fetchall(),
                           v=escrito if escrito is not None else valores_de({e: f for e, (f, _) in examenes.items()}))


def plan_de(pid):
    """El plan de tratamiento por fases. Un tratamiento esta realizado si tiene la cita en que se hizo: de ella
    salen quién lo hizo y cuándo."""
    return sql("SELECT t.*, a.nombre, a.codigo, c.estudiante_id AS realizado_por,"
               " to_char(c.inicio AT TIME ZONE 'America/Managua', 'YYYY-MM-DD') AS realizado"
               " FROM tratamientos t JOIN tarifario a ON a.id = t.tarifario_id LEFT JOIN citas c ON c.id = t.cita_id"
               " WHERE t.paciente_id = %s ORDER BY array_position(%s::text[], t.fase), t.id", pid, list(FASES)).fetchall()

def cuenta_de(pid):
    """Lo que cuesta el plan y lo realizado. Lo realizado se carga a la cuenta del estudiante que lo hizo (su
    estado de cuenta); el paciente no lleva saldo en el sistema."""
    return sql("SELECT coalesce(sum(precio - descuento_monto), 0) AS plan,"
               " coalesce(sum(precio - descuento_monto) FILTER (WHERE cita_id IS NOT NULL), 0) AS realizado"
               " FROM tratamientos WHERE paciente_id = %s", pid).fetchone()


@app.route("/pacientes/<int:pid>/tratamientos", methods=["GET", "POST"])
def tratamientos(pid):
    """Plan de tratamiento con los precios del tarifario. El estudiante a cargo anota y marca lo realizado (en qué
    cita); el profesor lo aprueba. Cada tratamiento realizado tiene su comprobante de práctica y se carga a la
    cuenta del estudiante que lo realizó."""
    p = paciente(pid)
    if not p:
        return redirect(url_for("pacientes"))
    yo, _, rol = quien()
    if request.method == "POST":
        accion = request.form.get("accion")
        if rol == "estudiante" and accion == "anotar":
            proc = sql("SELECT * FROM tarifario WHERE id = %s AND activo",
                       request.form.get("procedimiento", type=int)).fetchone()
            diente = request.form.get("diente", type=int)  # opcional: hay procedimientos de toda la boca
            superficie = request.form.get("superficie", "") or None
            fase = request.form.get("fase", "basica")
            if not proc or (diente is not None and diente not in DIENTES) or fase not in FASES:
                flash("Elija el procedimiento del tarifario y la fase.", "error")
            elif superficie and (superficie not in SUPERFICIES or diente is None):
                flash("La cara del diente se elige junto con el diente.", "error")
            else:
                with bd().transaction():
                    if diente is not None:  # el tratamiento apunta al diente del odontograma: si no esta, esta sano
                        sql("INSERT INTO dientes (paciente_id, diente, estado) VALUES (%s, %s, 'sano')"
                            " ON CONFLICT DO NOTHING", pid, diente)
                    sql("INSERT INTO tratamientos (paciente_id, tarifario_id, diente, superficie, precio, fase)"
                        " VALUES (%s, %s, %s, %s, %s, %s)", pid, proc["id"], diente, superficie, proc["precio"], fase)
                    anotar(f"Anotó en el plan de {p['nombre']}: {proc['nombre']}" + (f" del {diente}" if diente else ""))
                flash("Tratamiento anotado en el plan.", "ok")
        elif rol == "estudiante" and accion in ("realizado", "quitar"):
            t = sql("SELECT t.id, a.nombre FROM tratamientos t JOIN tarifario a ON a.id = t.tarifario_id"
                    " WHERE t.id = %s AND t.paciente_id = %s AND t.cita_id IS NULL",
                    request.form.get("id", type=int), pid).fetchone()
            cita = accion == "realizado" and sql(
                CITAS + " WHERE c.id = %s AND c.paciente_id = %s AND c.estado IN ('confirmada', 'atendida')"
                " AND c.inicio <= now()", request.form.get("cita", type=int), pid).fetchone()
            if t and accion == "realizado" and not p["firma"]:
                flash("Falta la firma del consentimiento informado: sin ella no se realiza ningún tratamiento.", "error")
            elif t and accion == "realizado" and not cita:
                flash("Elija la cita (confirmada o atendida, que ya pasó) en que se realizó.", "error")
            elif t and accion == "realizado":
                # la cita dice quién lo hizo y cuándo: a la cuenta de ese estudiante va el cargo
                sql("UPDATE tratamientos SET cita_id = %s WHERE id = %s", cita["id"], t["id"])
                anotar(f"Realizó a {p['nombre']}: {t['nombre']} (cita del {dmy(cita['fecha'])})")
                flash(f"{t['nombre']} quedó como realizado; ya está en el estado de cuenta.", "ok")
            elif t:  # lo pendiente se puede quitar; lo realizado ya es historial
                sql("DELETE FROM tratamientos WHERE id = %s", t["id"])
                anotar(f"Quitó del plan de {p['nombre']}: {t['nombre']}")
                flash(f"{t['nombre']} quitado del plan.", "ok")
        elif rol == "profesor" and accion == "aprobar_tratamiento":
            t = sql("UPDATE tratamientos t SET aprobado_por_id = %s FROM tarifario a WHERE t.id = %s AND t.paciente_id = %s"
                    " AND t.aprobado_por_id IS NULL AND a.id = t.tarifario_id RETURNING a.nombre",
                    yo, request.form.get("id", type=int), pid).fetchone()
            if t:
                anotar(f"Aprobó el tratamiento {t['nombre']} de {p['nombre']}")
                flash(f"{t['nombre']} aprobado.", "ok")
        return redirect(url_for("tratamientos", pid=pid))
    return render_template(
        "tratamientos-del-paciente.html", **comun(), p=p, nombre_de=nombre_de, plan=plan_de(pid), cuenta=cuenta_de(pid),
        fases=FASES, superficies=SUPERFICIES, avance=avance_de(pid),
        dientes=ARRIBA + ABAJO + TEMPORALES_ARRIBA + TEMPORALES_ABAJO,
        citas_hechas=sql(CITAS + " WHERE c.paciente_id = %s AND c.estado IN ('confirmada', 'atendida')"
                         " AND c.inicio <= now() ORDER BY c.inicio DESC", pid).fetchall(),
        tarifario=sql("SELECT * FROM tarifario WHERE activo ORDER BY nombre").fetchall())


def documento(tid):
    """Nº del comprobante de práctica de un tratamiento, como los de caja: C0000123."""
    return f"C{tid:07d}"

app.jinja_env.filters["documento"] = documento

def periodo_de(estudiante_id, fecha):
    """'Período 2 Año 2026' del comprobante, del grupo más reciente del estudiante (periodo 2026-II); sin grupo,
    solo el año."""
    k = sql("SELECT k.periodo FROM inscripciones i JOIN clases k ON k.id = i.clase_id WHERE i.estudiante_id = %s"
            " ORDER BY k.periodo DESC LIMIT 1", estudiante_id).fetchone()
    if not k:
        return f"Año {fecha:%Y}"
    anio, romano = k["periodo"].split("-")
    return f"Período {('I', 'II', 'III').index(romano) + 1} Año {anio}"


@app.route("/comprobantes/<int:tid>")
def comprobante(tid):
    """Comprobante de práctica odontológica de un tratamiento realizado, como el que imprime caja. Va a la cuenta
    del estudiante que lo realizó; lo ven ese estudiante, sus profesores, la Facultad y quien ve al paciente."""
    yo, _, rol = quien()
    t = sql("SELECT t.*, a.nombre, a.codigo, c.estudiante_id, c.inicio, p.nombre AS paciente, p.expediente"
            " FROM tratamientos t JOIN tarifario a ON a.id = t.tarifario_id JOIN citas c ON c.id = t.cita_id"
            " JOIN pacientes p ON p.id = t.paciente_id WHERE t.id = %s", tid).fetchone()
    if not t or not (rol == "facultad" or t["estudiante_id"] == yo or paciente(t["paciente_id"])
                     or (rol == "profesor" and es_profesor_de(yo, t["estudiante_id"]))):
        return redirect(url_for("menu"))
    return render_template(
        "comprobante.html", **comun(), t=t, estudiante=cuentas()[t["estudiante_id"]],
        concepto=f"Clínicas {periodo_de(t['estudiante_id'], t['inicio'].astimezone(MANAGUA))}",
        creado=t["inicio"].astimezone(MANAGUA).strftime("%d/%m/%Y %H:%M"),
        impreso=datetime.now(MANAGUA).strftime("%d/%m/%Y %H:%M"),
        pendientes=sql("SELECT a.nombre, t.diente, t.precio - t.descuento_monto AS monto FROM tratamientos t"
                       " JOIN tarifario a ON a.id = t.tarifario_id WHERE t.paciente_id = %s AND t.cita_id IS NULL"
                       " ORDER BY t.id", t["paciente_id"]).fetchall())


def estudiantes_visibles():
    """(id, nombre) de los estudiantes que el usuario puede revisar: el profesor, los de sus grupos; la Facultad,
    todos."""
    yo, _, rol = quien()
    return [(e["id"], e["nombre"]) for e in sql(
        "SELECT id, nombre FROM cuentas WHERE rol = 'estudiante' AND (%s OR es_profesor_de(%s, id)) ORDER BY nombre",
        rol == "facultad", yo).fetchall()]

def fecha_o_nada(texto):
    """'2026-10-28' si es una fecha; None si no."""
    try:
        return datetime.strptime(texto or "", "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None

def registrar_abono(estudiante_id):
    """La Facultad registra un pago en caja (ROC) a la cuenta del estudiante, con la foto del recibo si la hay.
    El pago puede dejar saldo a favor, como en el estado de cuenta de Cartera."""
    numero = request.form.get("numero", "").strip()
    metodo = request.form.get("metodo", "efectivo")
    referencia = request.form.get("referencia", "").strip() or None
    m = monto(request.form.get("monto"))
    archivo = request.files.get("foto")
    imagen = foto_jpeg(archivo) if archivo and archivo.filename else None
    if m is None or m <= 0:
        flash("Escriba el monto del pago.", "error")
    elif not numero or len(numero) > RECIBO_MAXIMO:
        flash(f"Escriba el número del recibo oficial de caja (hasta {RECIBO_MAXIMO} caracteres).", "error")
    elif metodo not in METODOS_PAGO or (metodo != "efectivo" and not referencia):
        flash("Elija cómo pagó y, si no fue en efectivo, el número de la transferencia o del voucher.", "error")
    elif archivo and archivo.filename and not imagen:
        flash("La foto del recibo tiene que ser JPG o PNG de hasta 5 MB.", "error")
    elif sql("SELECT 1 FROM abonos WHERE numero = %s", numero).fetchone():
        flash("Ya hay un pago con ese número de recibo.", "error")
    else:
        sql("INSERT INTO abonos (estudiante_id, numero, monto, metodo_pago, referencia, url, registrado_por_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)", estudiante_id, numero, m, metodo, referencia,
            guardar_archivo("recibos", imagen) if imagen else None, quien()[0])
        anotar(f"Registró el pago {numero} de {cordobas(m)} a la cuenta de {nombre_de(estudiante_id)}")
        flash(f"Pago de {cordobas(m)} registrado.", "ok")


@app.route("/estado-de-cuenta", methods=["GET", "POST"])
def estado_de_cuenta():
    """Estado de cuenta del estudiante, como el de Cartera y Cobro: una nota de débito por cada práctica realizada
    y cada material entregado, los pagos en caja (ROC) y el saldo después de cada movimiento. El estudiante ve el
    suyo; el profesor, el de sus estudiantes; la Facultad, el de todos, y registra y anula los pagos."""
    yo, _, rol = quien()
    estudiantes = [] if rol == "estudiante" else estudiantes_visibles()
    elegido = yo if rol == "estudiante" else request.args.get("estudiante", type=int)
    if rol != "estudiante" and elegido not in dict(estudiantes):
        elegido = None
    desde, hasta = fecha_o_nada(request.args.get("desde")), fecha_o_nada(request.args.get("hasta"))
    filtro = {k: v for k, v in (("estudiante", elegido if rol != "estudiante" else None), ("desde", desde),
                                ("hasta", hasta)) if v}
    if request.method == "POST" and rol == "facultad" and elegido:
        if request.form.get("accion") == "anular":
            a = sql("UPDATE abonos SET anulado_en = now() WHERE id = %s AND estudiante_id = %s AND anulado_en IS NULL"
                    " RETURNING numero, monto", request.form.get("id", type=int), elegido).fetchone()
            if a:
                anotar(f"Anuló el pago {a['numero']} de {cordobas(a['monto'])} de la cuenta de {nombre_de(elegido)}")
                flash(f"Pago {a['numero']} anulado.", "ok")
        else:
            registrar_abono(elegido)
        return redirect(url_for("estado_de_cuenta", **filtro))
    movimientos, inicio = [], Decimal(0)
    if elegido:
        if desde:
            inicio = sql("SELECT coalesce(sum(debito - credito), 0) AS s FROM movimientos_de_cuenta WHERE estudiante_id = %s"
                         " AND (fecha AT TIME ZONE 'America/Managua')::date < %s::date", elegido, desde).fetchone()["s"]
        movimientos = sql(
            "SELECT * FROM (SELECT *, to_char(fecha AT TIME ZONE 'America/Managua', 'YYYY-MM-DD') AS dia,"
            " sum(debito - credito) OVER (ORDER BY fecha, documento ROWS UNBOUNDED PRECEDING) AS saldo"
            " FROM movimientos_de_cuenta WHERE estudiante_id = %s) m"
            " WHERE (%s::date IS NULL OR dia::date >= %s::date) AND (%s::date IS NULL OR dia::date <= %s::date)"
            " ORDER BY fecha, documento", elegido, desde, desde, hasta, hasta).fetchall()
    return render_template(
        "estado-de-cuenta.html", **comun(), estudiantes=estudiantes, elegido=elegido, desde=desde, hasta=hasta,
        filtro=filtro, movimientos=movimientos, inicio=inicio, metodos=METODOS_PAGO, recibo_maximo=RECIBO_MAXIMO,
        estudiante=cuentas().get(elegido), hoy=hoy(),
        debitos=sum(m["debito"] for m in movimientos), creditos=sum(m["credito"] for m in movimientos),
        saldo=movimientos[-1]["saldo"] if movimientos else inicio,
        fotos={a["id"] for a in sql("SELECT id FROM abonos WHERE estudiante_id = %s AND url IS NOT NULL",
                                    elegido).fetchall()} if elegido else set())


@app.route("/estado-de-cuenta/recibos/<int:aid>.jpg")
def abono_foto(aid):
    # El estudiante ve solo los suyos; el profesor, los de sus estudiantes; la Facultad, todos
    yo, _, rol = quien()
    a = sql("SELECT url FROM abonos WHERE id = %s AND url IS NOT NULL AND CASE %s WHEN 'estudiante' THEN"
            " estudiante_id = %s WHEN 'profesor' THEN es_profesor_de(%s, estudiante_id) ELSE true END",
            aid, rol, yo, yo).fetchone()
    if not a:
        return redirect(url_for("estado_de_cuenta"))
    return ver_archivo(a["url"])


@app.route("/tarifario", methods=["GET", "POST"])
def tarifario():
    """Los procedimientos y su precio. Lo lleva la Facultad; un procedimiento desactivado ya no se anota.
    Cada cambio de precio guarda el anterior con el periodo en que estuvo vigente."""
    if quien()[2] != "facultad":
        return redirect(url_for("menu"))
    if request.method == "POST":
        accion, precio = request.form.get("accion"), monto(request.form.get("precio"))
        if accion == "agregar":
            nombre = request.form.get("nombre", "").strip()
            codigo = request.form.get("codigo", "").strip().upper()
            area = request.form.get("area", "")
            if not nombre or not codigo or precio is None or precio <= 0:
                flash("Escriba el código, el procedimiento y su precio, que tiene que ser mayor que cero.", "error")
            elif area not in ("", *AREAS):
                flash("Elija el área clínica de la lista.", "error")
            elif sql("SELECT 1 FROM tarifario WHERE lower(nombre) = lower(%s)", nombre).fetchone():
                flash("Ese procedimiento ya está en el tarifario.", "error")
            elif sql("SELECT 1 FROM tarifario WHERE codigo = %s", codigo).fetchone():
                flash("Ese código ya es de otro procedimiento.", "error")
            else:
                sql("INSERT INTO tarifario (codigo, nombre, precio, area) VALUES (%s, %s, %s, %s)",
                    codigo, nombre, precio, area)
                anotar(f"Agregó al tarifario {codigo} {nombre} a {cordobas(precio)}")
                flash(f"{nombre} agregado al tarifario.", "ok")
        elif accion == "precio":
            tid = request.form.get("id", type=int)
            antes = sql("SELECT precio FROM tarifario WHERE id = %s", tid).fetchone()
            fila = None
            if precio is not None and precio > 0 and antes and antes["precio"] != precio:
                with bd().transaction():  # el precio anterior queda en el historial, desde el cambio anterior
                    sql("INSERT INTO precios_anteriores (tarifario_id, precio, vigente_desde, vigente_hasta)"
                        " SELECT %s, %s, coalesce(max(vigente_hasta), '-infinity'), now() FROM precios_anteriores"
                        " WHERE tarifario_id = %s", tid, antes["precio"], tid)
                    fila = sql("UPDATE tarifario SET precio = %s WHERE id = %s RETURNING nombre", precio, tid).fetchone()
            if fila:
                anotar(f"Cambió el precio de {fila['nombre']} a {cordobas(precio)}")
                flash(f"Precio de {fila['nombre']} cambiado. Lo ya anotado conserva su precio.", "ok")
            else:
                flash("Escriba el precio nuevo, mayor que cero y distinto del actual.", "error")
        elif accion == "activo":
            fila = sql("UPDATE tarifario SET activo = NOT activo WHERE id = %s RETURNING nombre, activo",
                       request.form.get("id", type=int)).fetchone()
            if fila:
                anotar(("Activó" if fila["activo"] else "Desactivó") + f" en el tarifario {fila['nombre']}")
        return redirect(url_for("tarifario"))
    anteriores = {}
    for a in sql("SELECT tarifario_id, precio, CASE WHEN vigente_desde = '-infinity' THEN NULL ELSE"
                 " to_char(vigente_desde AT TIME ZONE 'America/Managua', 'DD/MM/YYYY') END AS desde,"
                 " to_char(vigente_hasta AT TIME ZONE 'America/Managua', 'DD/MM/YYYY') AS hasta"
                 " FROM precios_anteriores ORDER BY vigente_hasta DESC").fetchall():
        anteriores.setdefault(a["tarifario_id"], []).append(a)
    return render_template("tarifario.html", **comun(), areas=AREAS, anteriores=anteriores, nombre_de=nombre_de,
                           procedimientos=sql("SELECT * FROM tarifario ORDER BY area, nombre").fetchall())


ESTADO_SOLICITUD = {"pendiente": "Pendiente", "aprobada": "Entregada", "rechazada": "Rechazada"}
TIPOS_MOVIMIENTO = {"entrada": "Entrada", "salida": "Salida", "ajuste": "Ajuste"}

def existencias():
    """Los materiales con la cantidad en bodega, que la base calcula de los movimientos (vista existencias)."""
    return sql("SELECT e.*, m.activo, m.precio, e.reponer AS bajo FROM existencias e JOIN materiales m ON m.id = e.id"
               " ORDER BY e.reponer DESC, e.nombre").fetchall()

def hay_de(material_id):
    fila = sql("SELECT cantidad FROM existencias WHERE id = %s", material_id).fetchone()
    return fila["cantidad"] if fila else None


@app.route("/inventario", methods=["GET", "POST"])
def inventario():
    """Materiales de la clínica. La Facultad anota lo que entra, lo que sale y los ajustes; la cantidad en bodega
    sale de esos movimientos, que no se editan ni se borran."""
    yo, _, rol = quien()
    if rol != "facultad":
        return redirect(url_for("menu"))
    if request.method == "POST":
        accion = request.form.get("accion")
        cantidad = request.form.get("cantidad", type=int)
        if accion == "agregar":
            nombre, unidad = (request.form.get(c, "").strip() for c in ("nombre", "unidad"))
            minimo = request.form.get("minimo", type=int)
            precio = monto(request.form.get("precio") or "0")
            if not nombre or cantidad is None or minimo is None or cantidad < 0 or minimo < 0:
                flash("Escriba el material, cuántos hay y el mínimo para avisar.", "error")
            elif precio is None:
                flash("Escriba el precio de venta al estudiante (0 si no se cobra).", "error")
            elif sql("SELECT 1 FROM materiales WHERE lower(nombre) = lower(%s)", nombre).fetchone():
                flash("Ese material ya está en el inventario.", "error")
            else:
                with bd().transaction():
                    mid = sql("INSERT INTO materiales (nombre, unidad, minimo, precio) VALUES (%s, %s, %s, %s)"
                              " RETURNING id", nombre, unidad or "unidad", minimo, precio).fetchone()["id"]
                    if cantidad:  # lo que ya hay entra como el primer movimiento
                        sql("INSERT INTO movimientos_inventario (material_id, tipo, cantidad, responsable_id)"
                            " VALUES (%s, 'entrada', %s, %s)", mid, cantidad, yo)
                    anotar(f"Agregó al inventario {nombre}: {cantidad} {unidad}".rstrip())
                flash(f"{nombre} agregado al inventario.", "ok")
        elif accion in TIPOS_MOVIMIENTO:
            mid = request.form.get("id", type=int)
            hay = hay_de(mid)
            if hay is None or not cantidad or (accion != "ajuste" and cantidad < 1):
                flash("Escriba cuántas unidades entran o salen (en un ajuste, negativo si faltan).", "error")
            elif (accion == "salida" and cantidad > hay) or (accion == "ajuste" and hay + cantidad < 0):
                flash(f"No hay tantas unidades en el inventario (hay {hay}).", "error")
            else:
                m = sql("SELECT nombre, unidad FROM materiales WHERE id = %s", mid).fetchone()
                sql("INSERT INTO movimientos_inventario (material_id, tipo, cantidad, responsable_id)"
                    " VALUES (%s, %s, %s, %s)", mid, accion, cantidad, yo)
                quedan = hay_de(mid)
                anotar(f"{TIPOS_MOVIMIENTO[accion]} de {cantidad} {m['unidad']} de {m['nombre']}; quedan {quedan}")
                flash(f"{m['nombre']}: quedan {quedan} {m['unidad']}.", "ok")
        elif accion == "precio":  # lo ya entregado conserva el precio de ese día
            precio = monto(request.form.get("precio"))
            m = precio is not None and sql("UPDATE materiales SET precio = %s WHERE id = %s RETURNING nombre",
                                           precio, request.form.get("id", type=int)).fetchone()
            if m:
                anotar(f"Puso el precio de {m['nombre']} en {cordobas(precio)}")
                flash(f"{m['nombre']}: {cordobas(precio)} por unidad.", "ok")
            else:
                flash("Escriba el precio (0 si no se cobra).", "error")
        elif accion in ("entregar", "rechazar"):
            atender_solicitud(request.form.get("id", type=int), accion)
        return redirect(url_for("inventario"))
    return render_template("inventario.html", **comun(), nombre_de=nombre_de, solicitudes=solicitudes_de(),
                           materiales=existencias(), estado_solicitud=ESTADO_SOLICITUD, tipos=TIPOS_MOVIMIENTO,
                           movimientos=sql("SELECT v.*, m.nombre, m.unidad, to_char(v.creado_en AT TIME ZONE"
                                           " 'America/Managua', 'DD/MM/YYYY HH24:MI') AS cuando FROM movimientos_inventario v"
                                           " JOIN materiales m ON m.id = v.material_id ORDER BY v.id DESC LIMIT 50").fetchall())


def solicitudes_de(estudiante_id=None):
    return sql("SELECT s.*, m.nombre AS material, m.unidad, e.cantidad AS hay,"
               " to_char(s.creado_en AT TIME ZONE 'America/Managua', 'DD/MM/YYYY HH24:MI') AS pedida FROM solicitudes s"
               " JOIN materiales m ON m.id = s.material_id JOIN existencias e ON e.id = s.material_id"
               " WHERE (%s::int IS NULL OR s.estudiante_id = %s)"
               " ORDER BY s.estado <> 'pendiente', s.id DESC LIMIT 200", estudiante_id, estudiante_id).fetchall()

def atender_solicitud(sid, accion):
    """La Facultad entrega lo pedido (se aprueba y sale de la bodega en un movimiento) o lo rechaza con una nota."""
    yo = quien()[0]
    s = sql("SELECT s.*, m.nombre, m.unidad FROM solicitudes s JOIN materiales m ON m.id = s.material_id"
            " WHERE s.id = %s AND s.estado = 'pendiente'", sid).fetchone()
    if not s:
        return
    if accion == "rechazar":
        nota = request.form.get("nota", "").strip()[:MOTIVO_MAXIMO]
        if not nota:
            flash("Escriba por qué se rechaza la solicitud.", "error")
            return
        sql("UPDATE solicitudes SET estado = 'rechazada', atendida_por_id = %s, nota = %s WHERE id = %s", yo, nota, sid)
        anotar(f"Rechazó la solicitud de {s['cantidad']} {s['unidad']} de {s['nombre']} de"
               f" {nombre_de(s['estudiante_id'])}: {nota}")
        flash("Solicitud rechazada.", "ok")
        return
    if s["cantidad"] > hay_de(s["material_id"]):
        flash(f"No hay suficiente {s['nombre']} para entregar lo pedido.", "error")
        return
    with bd().transaction():
        # Se entrega al precio de hoy y se carga a la cuenta del estudiante (estado de cuenta)
        sql("UPDATE solicitudes s SET estado = 'aprobada', atendida_por_id = %s, precio = m.precio FROM materiales m"
            " WHERE s.id = %s AND m.id = s.material_id", yo, sid)
        sql("INSERT INTO movimientos_inventario (material_id, solicitud_id, tipo, cantidad, responsable_id)"
            " VALUES (%s, %s, 'salida', %s, %s)", s["material_id"], sid, s["cantidad"], yo)
        quedan = hay_de(s["material_id"])
        anotar(f"Entregó {s['cantidad']} {s['unidad']} de {s['nombre']} a {nombre_de(s['estudiante_id'])};"
               f" quedan {quedan}")
    flash(f"Entregado. Quedan {quedan} {s['unidad']} de {s['nombre']}.", "ok")


@app.route("/materiales", methods=["GET", "POST"])
def materiales():
    """El estudiante ve que materiales hay y pide lo que necesita para su cita (RF17)."""
    yo, _, rol = quien()
    if rol != "estudiante":
        return redirect(url_for("inventario" if rol == "facultad" else "menu"))
    if request.method == "POST":
        m = sql("SELECT id, nombre, unidad FROM materiales WHERE id = %s AND activo",
                request.form.get("material", type=int)).fetchone()
        cantidad, para = request.form.get("cantidad", type=int), request.form.get("para", "").strip()
        try:
            para_ok = datetime.strptime(para, "%Y-%m-%d").date().isoformat() >= hoy()
        except ValueError:
            para_ok = False
        if not m or not cantidad or cantidad < 1:
            flash("Elija el material y cuántos necesita.", "error")
        elif not para_ok:
            flash("Elija en el calendario la fecha de la cita para la que lo necesita (hoy o después).", "error")
        else:
            sql("INSERT INTO solicitudes (material_id, cantidad, estudiante_id, para) VALUES (%s, %s, %s, %s)",
                m["id"], cantidad, yo, para)
            anotar(f"Pidió {cantidad} {m['unidad']} de {m['nombre']} para el {dmy(para)}")
            flash("Solicitud enviada a proveeduría.", "ok")
        return redirect(url_for("materiales"))
    return render_template("materiales.html", **comun(), hoy=hoy(), solicitudes=solicitudes_de(yo), nombre_de=nombre_de,
                           estado_solicitud=ESTADO_SOLICITUD,
                           materiales=[m for m in existencias() if m["activo"]])


def error_de_cuenta(f, anio, cid=None):
    """Por qué no se puede guardar la cuenta; None si se puede. El modelo pide correo único y, al estudiante, su
    año de la carrera."""
    if not f["nombre"] or len(f["nombre"]) > NOMBRE_MAXIMO or f["rol"] not in ROLES:
        return "Escriba el nombre y elija el rol."
    if not CORREO.fullmatch(f["correo"]) or len(f["correo"]) > 120:
        return "Escriba un correo válido."
    if sql("SELECT 1 FROM cuentas WHERE lower(correo) = lower(%s) AND id <> %s", f["correo"], cid or 0).fetchone():
        return "Ese correo ya es de otra cuenta."
    if f["rol"] == "estudiante" and anio not in ANIOS:
        return "Elija el año de la carrera del estudiante."
    return None


@app.route("/cuentas", methods=["GET", "POST"])
def administrar_cuentas():
    """La Facultad crea las cuentas, les pone contraseña y las desactiva. La contraseña se guarda cifrada."""
    yo, _, rol = quien()
    if rol != "facultad":
        return redirect(url_for("menu"))
    if request.method == "POST":
        accion, cif, clave = (request.form.get("accion"), request.form.get("cif", "").strip(),
                              request.form.get("clave", ""))
        c = por_cif(cif)
        if accion == "crear":
            f = {k: request.form.get(k, "").strip() for k in ("nombre", "rol", "correo")}
            anio = request.form.get("anio", type=int)
            if not cif.isalnum() or len(cif) > CIF_MAXIMO:
                flash("Escriba el CIF (solo números y letras).", "error")
            elif error := error_de_cuenta(f, anio):
                flash(error, "error")
            elif len(clave) < CLAVE_MINIMA:
                flash(f"La contraseña debe tener al menos {CLAVE_MINIMA} caracteres.", "error")
            elif c:
                flash("Ya existe una cuenta con ese CIF.", "error")
            else:
                # La contraseña la puso la Facultad: al entrar, la persona la cambia por una que solo sepa ella
                sql("INSERT INTO cuentas (cif, nombre, correo, anio, rol, clave_hash, debe_cambiar_clave)"
                    " VALUES (%s, %s, %s, %s, %s, %s, true)",
                    cif, f["nombre"], f["correo"], anio if f["rol"] == "estudiante" else None, f["rol"], cifrar(clave))
                anotar(f"Creó la cuenta de {f['nombre']} ({cif}, {ROLES[f['rol']]})")
                flash(f"Cuenta de {f['nombre']} creada. Dele la contraseña en privado.", "ok")
        elif accion == "clave" and c:
            if len(clave) < CLAVE_MINIMA:
                flash(f"La contraseña debe tener al menos {CLAVE_MINIMA} caracteres.", "error")
            else:
                # Cierra las sesiones que tenia abiertas y le pide cambiarla al entrar
                sql("UPDATE cuentas SET clave_hash = %s, fallos = 0, bloqueada_hasta = NULL, debe_cambiar_clave = true,"
                    " sesion_version = sesion_version + 1 WHERE id = %s", cifrar(clave), c["id"])
                anotar(f"Le puso una contraseña nueva a {c['nombre']} ({cif})")
                flash(f"Contraseña de {c['nombre']} cambiada; si estaba bloqueada, ya puede entrar.", "ok")
        elif accion == "activa" and c:
            if c["id"] == yo:
                flash("No puede desactivar su propia cuenta.", "error")
            else:
                fila = sql("UPDATE cuentas SET activa = NOT activa WHERE id = %s RETURNING nombre, activa", c["id"]).fetchone()
                anotar(("Activó" if fila["activa"] else "Desactivó") + f" la cuenta de {fila['nombre']} ({cif})")
                flash(f"Cuenta de {fila['nombre']} " + ("activada." if fila["activa"] else "desactivada."), "ok")
        # Solo los filtros de la lista: url_for tambien entiende _external, _scheme y _anchor
        return redirect(url_for("administrar_cuentas", **{k: request.args[k] for k in ("rol", "estado")
                                                          if request.args.get(k)}))
    filtro = {"rol": request.args.get("rol", ""), "estado": request.args.get("estado", "")}
    return render_template("cuentas.html", **comun(), roles=ROLES, clave_minima=CLAVE_MINIMA, filtro=filtro,
                           anios=ANIOS, nombre_de=nombre_de, correo_pendiente=CORREO_PENDIENTE, lista=sql(
        "SELECT c.id, c.cif, c.nombre, c.rol, c.activa, c.correo, c.anio, (SELECT string_agg(k.nombre, ', '"
        " ORDER BY k.nombre) FROM inscripciones i JOIN clases k ON k.id = i.clase_id WHERE i.estudiante_id = c.id) AS clase,"
        " CASE WHEN c.bloqueada_hasta > now() THEN"
        " to_char(c.bloqueada_hasta AT TIME ZONE 'America/Managua', 'HH24:MI') END AS bloqueada"
        " FROM cuentas c WHERE (%s = '' OR c.rol = %s)"
        " AND (%s = '' OR c.activa = (%s = 'activas')) ORDER BY c.activa DESC, c.rol, c.nombre",
        filtro["rol"], filtro["rol"], filtro["estado"], filtro["estado"]).fetchall())


CLASES = ("SELECT k.*, p.nombre AS profesor, (SELECT count(*) FROM inscripciones i WHERE i.clase_id = k.id) AS estudiantes,"
          " (SELECT count(*) FROM subgrupos s WHERE s.clase_id = k.id) AS subgrupos"
          " FROM clases k JOIN cuentas p ON p.id = k.profesor_id")
# El grupo es del profesor si es su titular o si tiene uno de sus subgrupos
DEL_PROFESOR = "(k.profesor_id = %s OR EXISTS (SELECT 1 FROM subgrupos s WHERE s.clase_id = k.id AND s.profesor_id = %s))"


@app.route("/cuentas/<cif>", methods=["GET", "POST"])
def cuenta(cif):
    """Ficha de una cuenta para la Facultad: nombre, rol, correo y año (RF02); la clase del estudiante (RF06) y
    sus turnos clínicos (RF10)."""
    yo, _, rol = quien()
    if rol != "facultad":
        return redirect(url_for("menu"))
    c = sql("SELECT * FROM cuentas WHERE cif = %s", cif).fetchone()
    if not c:
        return redirect(url_for("administrar_cuentas"))
    clases = sql(CLASES + " ORDER BY k.periodo DESC, k.nombre").fetchall()
    if request.method == "POST":
        accion = request.form.get("accion")
        if accion == "datos":
            f = {k: request.form.get(k, "").strip() for k in ("nombre", "rol", "correo")}
            anio = request.form.get("anio", type=int)
            elegidas = set(request.form.getlist("clases", type=int))
            if error := error_de_cuenta(f, anio, c["id"]):
                flash(error, "error")
            elif c["id"] == yo and f["rol"] != rol:
                flash("No puede cambiar el rol de su propia cuenta.", "error")
            elif not elegidas <= {k["id"] for k in clases}:
                flash("Elija los grupos de la lista.", "error")
            else:
                estudiante = f["rol"] == "estudiante"
                with bd().transaction():
                    sql("UPDATE cuentas SET nombre = %s, rol = %s, correo = %s, anio = %s WHERE id = %s",
                        f["nombre"], f["rol"], f["correo"], anio if estudiante else None, c["id"])
                    if not estudiante:
                        elegidas = set()
                        sql("DELETE FROM turnos WHERE estudiante_id = %s", c["id"])
                    # Inscripciones: se quitan las clases desmarcadas y se agregan las nuevas (las demas no cambian)
                    sql("DELETE FROM inscripciones WHERE estudiante_id = %s AND NOT clase_id = ANY(%s)",
                        c["id"], list(elegidas))
                    for kid in elegidas:
                        sql("INSERT INTO inscripciones (estudiante_id, clase_id) SELECT %s, %s WHERE NOT EXISTS"
                            " (SELECT 1 FROM inscripciones WHERE estudiante_id = %s AND clase_id = %s)", c["id"], kid, c["id"], kid)
                    nombres = [f"{k['nombre']} ({k['profesor']})" for k in clases if k["id"] in elegidas]
                    anotar(f"Corrigió la cuenta {cif}: {f['nombre']}, {ROLES[f['rol']]}"
                           + (", grupos " + ", ".join(nombres) if nombres else ""))
                flash(f"Cuenta de {f['nombre']} guardada.", "ok")
        elif accion == "turno" and c["rol"] == "estudiante":
            dia = request.form.get("dia", type=int)
            desde, hasta = request.form.get("desde", ""), request.form.get("hasta", "")
            horas = all(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", h) for h in (desde, hasta))
            if dia not in DIAS or not horas or desde >= hasta:
                flash("Elija el día y las horas del turno; la hora de inicio va antes de la de fin.", "error")
            elif desde < APERTURA or hasta > CIERRE:
                flash(f"El turno tiene que estar dentro del horario de la clínica, de {APERTURA} a {CIERRE}.", "error")
            elif sql("SELECT 1 FROM turnos WHERE estudiante_id = %s AND dia = %s AND desde < %s AND %s < hasta",
                     c["id"], dia, hasta, desde).fetchone():
                flash("Ese turno se cruza con otro que ya tiene ese día.", "error")
            else:
                sql("INSERT INTO turnos (estudiante_id, dia, desde, hasta) VALUES (%s, %s, %s, %s)", c["id"], dia, desde, hasta)
                anotar(f"Asignó a {c['nombre']} el turno del {DIAS[dia].lower()} de {desde} a {hasta}")
                flash("Turno agregado.", "ok")
        elif accion == "quitar_turno":
            t = sql("DELETE FROM turnos WHERE id = %s AND estudiante_id = %s RETURNING dia, desde, hasta",
                    request.form.get("id", type=int), c["id"]).fetchone()
            if t:
                anotar(f"Quitó a {c['nombre']} el turno del {DIAS[t['dia']].lower()} de {t['desde']:%H:%M} a {t['hasta']:%H:%M}")
                flash("Turno quitado.", "ok")
        return redirect(url_for("cuenta", cif=cif))
    return render_template("editar-cuenta.html", **comun(), c=c, roles=ROLES, anios=ANIOS, dias=DIAS, clases=clases,
                           turnos=turnos_de(c["id"]), nombre_maximo=NOMBRE_MAXIMO, apertura=APERTURA, cierre=CIERRE,
                           correo_pendiente=CORREO_PENDIENTE,
                           sus_clases=[k for k in clases if k["profesor_id"] == c["id"]],
                           inscritas={k["id"] for k in clases_de(c["id"])})


def qr(direccion):
    """El código QR de una dirección, como SVG listo para el src de un <img>."""
    dibujo = Drawing(120, 120)
    dibujo.add(QrCodeWidget(direccion, barWidth=120, barHeight=120, barLevel="M"))
    return "data:image/svg+xml;base64," + base64.b64encode(renderSVG.drawToString(dibujo).encode()).decode()


@app.route("/grupos", methods=["GET", "POST"])
def clases():
    """Los grupos. Solo la Facultad los crea (nombre, periodo y profesor) y los ve todos; el profesor ve los suyos."""
    yo, _, rol = quien()
    if rol == "estudiante":
        return redirect(url_for("menu"))
    profesores = sql("SELECT id, nombre FROM cuentas WHERE rol = 'profesor' AND activa ORDER BY nombre").fetchall()
    if request.method == "POST" and rol == "facultad":
        nombre, periodo = request.form.get("nombre", "").strip(), request.form.get("periodo", "").strip().upper()
        profesor = request.form.get("profesor", type=int)
        if not nombre or len(nombre) > NOMBRE_MAXIMO or not PERIODO.fullmatch(periodo):
            flash("Escriba el nombre del grupo y su periodo, por ejemplo 2026-II.", "error")
        elif profesor not in {f["id"] for f in profesores}:
            flash("Elija el profesor del grupo de la lista.", "error")
        elif sql("SELECT 1 FROM clases WHERE nombre = %s AND periodo = %s AND profesor_id = %s",
                 nombre, periodo, profesor).fetchone():
            flash("Ese profesor ya tiene un grupo con ese nombre en ese periodo.", "error")
        else:
            kid = sql("INSERT INTO clases (nombre, periodo, profesor_id) VALUES (%s, %s, %s) RETURNING id",
                      nombre, periodo, profesor).fetchone()["id"]
            anotar(f"Creó el grupo {nombre} ({periodo}) de {nombre_de(profesor)}")
            return redirect(url_for("clase", kid=kid))
        return redirect(url_for("clases"))
    ahora = datetime.now(MANAGUA)
    periodo = f"{ahora.year}-{'I' if ahora.month <= 6 else 'II'}"
    return render_template("clases.html", **comun(), periodo=periodo, nombre_maximo=NOMBRE_MAXIMO, profesores=profesores,
                           clases=sql(CLASES + " WHERE %s OR " + DEL_PROFESOR + " ORDER BY k.periodo DESC, k.nombre",
                                      rol == "facultad", yo, yo).fetchall())


# Cada codigo QR de una clase con su estado: se usa una sola vez y vence
INVITACIONES = ("SELECT i.*, to_char(i.vence_en AT TIME ZONE 'America/Managua', 'DD/MM/YYYY HH24:MI') AS hasta,"
                " CASE WHEN i.usada_en IS NOT NULL THEN 'Usado' WHEN i.vence_en <= now() THEN 'Vencido'"
                " ELSE 'Disponible' END AS estado FROM invitaciones i")


@app.route("/grupos/<int:kid>", methods=["GET", "POST"])
def clase(kid):
    """Un grupo: sus estudiantes, sus subgrupos y sus códigos QR. El profesor titular genera códigos (cada uno sirve
    una sola vez) y los imprime o proyecta para que sus estudiantes entren al grupo. La Facultad lo divide en
    subgrupos, cada uno con su profesor, y reparte en ellos a los estudiantes."""
    yo, _, rol = quien()
    k = rol != "estudiante" and sql(CLASES + " WHERE k.id = %s AND (%s OR " + DEL_PROFESOR + ")",
                                    kid, rol == "facultad", yo, yo).fetchone()
    if not k:
        return redirect(url_for("menu"))
    subgrupos = sql("SELECT s.*, p.nombre AS profesor, (SELECT count(*) FROM inscripciones i WHERE i.subgrupo_id = s.id)"
                    " AS estudiantes FROM subgrupos s JOIN cuentas p ON p.id = s.profesor_id WHERE s.clase_id = %s"
                    " ORDER BY s.nombre", kid).fetchall()
    estudiantes = sql("SELECT e.id, e.cif, e.nombre, e.correo, e.anio, e.activa, i.subgrupo_id, i.sala_id FROM inscripciones i"
                      " JOIN cuentas e ON e.id = i.estudiante_id WHERE i.clase_id = %s ORDER BY e.nombre", kid).fetchall()
    salas = sql("SELECT id, nombre FROM salas ORDER BY id").fetchall()
    accion = request.form.get("accion")
    if request.method == "POST" and rol == "facultad" and accion in ("subgrupo", "quitar_subgrupo", "repartir", "area"):
        if accion == "area":  # la asignatura clínica: qué tratamientos van en su formato de requisitos
            area = request.form.get("area", "")
            if area in ("", *AREAS):
                sql("UPDATE clases SET area = %s WHERE id = %s", area, kid)
                anotar(f"Puso el área clínica del grupo {k['nombre']} ({k['periodo']}): {area or 'todas'}")
                flash("Área clínica guardada.", "ok")
        elif accion == "subgrupo":
            nombre, profesor = request.form.get("nombre", "").strip(), request.form.get("profesor", type=int)
            if not nombre or len(nombre) > NOMBRE_MAXIMO or not sql(
                    "SELECT 1 FROM cuentas WHERE id = %s AND rol = 'profesor' AND activa", profesor).fetchone():
                flash("Escriba el nombre del subgrupo y elija su profesor.", "error")
            elif any(s["nombre"].lower() == nombre.lower() for s in subgrupos):
                flash("Ese grupo ya tiene un subgrupo con ese nombre.", "error")
            else:
                sql("INSERT INTO subgrupos (clase_id, nombre, profesor_id) VALUES (%s, %s, %s)", kid, nombre, profesor)
                anotar(f"Creó el subgrupo {nombre} del grupo {k['nombre']} ({k['periodo']}), a cargo de {nombre_de(profesor)}")
                flash(f"Subgrupo {nombre} creado. Ahora reparta a los estudiantes.", "ok")
        elif accion == "quitar_subgrupo":
            s = sql("DELETE FROM subgrupos WHERE id = %s AND clase_id = %s RETURNING nombre",
                    request.form.get("id", type=int), kid).fetchone()
            if s:  # sus estudiantes quedan en el grupo, sin subgrupo
                anotar(f"Quitó el subgrupo {s['nombre']} del grupo {k['nombre']} ({k['periodo']})")
                flash(f"Subgrupo {s['nombre']} quitado; sus estudiantes quedan sin subgrupo.", "ok")
        else:
            validos = {s["id"]: s["nombre"] for s in subgrupos}
            # Solo los estudiantes que vienen en el formulario; vacio = sin subgrupo
            cambios = [(e, request.form.get(f"sub_{e['id']}", type=int)) for e in estudiantes if f"sub_{e['id']}" in request.form]
            cambios = [(e, nuevo) for e, nuevo in cambios if nuevo != e["subgrupo_id"] and (nuevo is None or nuevo in validos)]
            # y la unidad dental de cada uno en este grupo (va en su formato de requisitos)
            unidades = {s["id"]: s["nombre"] for s in salas}
            salas_nuevas = [(e, request.form.get(f"sala_{e['id']}", type=int)) for e in estudiantes
                            if f"sala_{e['id']}" in request.form]
            salas_nuevas = [(e, n) for e, n in salas_nuevas if n != e["sala_id"] and (n is None or n in unidades)]
            with bd().transaction():
                for e, nuevo in cambios:
                    sql("UPDATE inscripciones SET subgrupo_id = %s WHERE estudiante_id = %s AND clase_id = %s",
                        nuevo, e["id"], kid)
                if cambios:
                    anotar(f"Repartió en subgrupos a los estudiantes del grupo {k['nombre']} ({k['periodo']}): "
                           + ", ".join(f"{e['nombre']} en {validos[n] if n else 'ninguno'}" for e, n in cambios))
                for e, nueva in salas_nuevas:
                    sql("UPDATE inscripciones SET sala_id = %s WHERE estudiante_id = %s AND clase_id = %s",
                        nueva, e["id"], kid)
                if salas_nuevas:
                    anotar(f"Asignó unidades dentales en el grupo {k['nombre']} ({k['periodo']}): "
                           + ", ".join(f"{e['nombre']} en {unidades[n] if n else 'ninguna'}" for e, n in salas_nuevas))
            n = len(cambios) + len(salas_nuevas)
            flash(f"Estudiantes guardados ({n} {'cambio' if n == 1 else 'cambios'}).", "ok")
        return redirect(url_for("clase", kid=kid))
    if request.method == "POST" and k["profesor_id"] == yo:
        cuantos, dias = request.form.get("cantidad", type=int), request.form.get("dias", type=int)
        if not cuantos or not dias or not 1 <= cuantos <= CODIGOS_MAXIMO or not 1 <= dias <= DIAS_MAXIMO:
            flash(f"Escriba cuántos códigos (hasta {CODIGOS_MAXIMO}) y cuántos días sirven (hasta {DIAS_MAXIMO}).",
                  "error")
        else:
            with bd().transaction():
                for _ in range(cuantos):
                    sql("INSERT INTO invitaciones (codigo, clase_id, vence_en) VALUES (%s, %s, now() + %s * interval '1 day')",
                        secrets.token_urlsafe(9), kid, dias)
                anotar(f"Generó {cuantos} códigos QR del grupo {k['nombre']} ({k['periodo']}), por {dias} días")
            flash(f"{cuantos} códigos generados. Cada uno sirve para un estudiante.", "ok")
        return redirect(url_for("clase", kid=kid))
    codigos = sql(INVITACIONES + " WHERE i.clase_id = %s ORDER BY i.usada_en NULLS FIRST, i.id", kid).fetchall()
    for c in codigos:
        if c["estado"] == "Disponible":
            c["direccion"] = SITIO + url_for("registro", codigo=c["codigo"])
            c["qr"] = qr(c["direccion"])
    return render_template("detalle-de-clase.html", **comun(), k=k, codigos=codigos, codigos_maximo=CODIGOS_MAXIMO,
                           dias_maximo=DIAS_MAXIMO, es_suya=k["profesor_id"] == yo, estudiantes=estudiantes,
                           subgrupos=subgrupos, nombre_maximo=NOMBRE_MAXIMO, salas=salas, areas=AREAS, profesores=sql(
                               "SELECT id, nombre FROM cuentas WHERE rol = 'profesor' AND activa ORDER BY nombre").fetchall())


CORTES = {1: "Primer corte", 2: "Segundo corte", 3: "Tercer corte"}


@app.route("/grupos/<int:kid>/evaluacion/<int:eid>", methods=["GET", "POST"])
def evaluacion(kid, eid):
    """Evaluación académica del estudiante en el grupo (la bitácora de evaluación académica en papel): en cada uno
    de los 3 cortes, el requisito o entregable, la fecha en que lo cumplió, la nota y la firma del docente, más las
    observaciones. La llena y firma el profesor del grupo o del subgrupo; el estudiante y la Facultad la ven."""
    yo, _, rol = quien()
    k = sql(CLASES + " WHERE k.id = %s", kid).fetchone()
    i = k and sql("SELECT i.*, s.nombre AS subgrupo, sp.nombre AS profesor_subgrupo FROM inscripciones i"
                  " LEFT JOIN subgrupos s ON s.id = i.subgrupo_id LEFT JOIN cuentas sp ON sp.id = s.profesor_id"
                  " WHERE i.clase_id = %s AND i.estudiante_id = %s", kid, eid).fetchone()
    es_suyo = bool(i) and rol == "profesor" and bool(sql("SELECT 1 FROM clases k WHERE k.id = %s AND " + DEL_PROFESOR,
                                                        kid, yo, yo).fetchone())
    if not i or not (es_suyo or rol == "facultad" or eid == yo):
        return redirect(url_for("menu"))
    aqui = url_for("evaluacion", kid=kid, eid=eid)
    if request.method == "POST" and es_suyo:
        accion, n = request.form.get("accion"), request.form.get("corte", type=int)
        quien_es = f"{nombre_de(eid)} en {k['nombre']} ({k['periodo']})"
        if accion == "observaciones":
            texto = request.form.get("observaciones", "").strip()[:OBSERVACIONES_MAXIMO]
            sql("UPDATE inscripciones SET observaciones = %s WHERE clase_id = %s AND estudiante_id = %s", texto, kid, eid)
            anotar(f"Anotó las observaciones de la evaluación de {quien_es}")
            flash("Observaciones guardadas.", "ok")
        elif n not in CORTES:
            flash("Elija el corte.", "error")
        elif accion == "corte":
            requisito = request.form.get("requisito", "").strip()[:OBSERVACIONES_MAXIMO]
            texto_nota, fecha = request.form.get("nota", "").strip(), request.form.get("cumplido_en", "")
            nota = monto(texto_nota) if texto_nota else None
            if (texto_nota and (nota is None or nota > 100)) or (fecha and not fecha_o_nada(fecha)):
                flash("La nota va de 0 a 100 y la fecha se elige en el calendario.", "error")
            # lo firmado ya no se cambia: primero se quita la firma
            elif sql("INSERT INTO cortes (estudiante_id, clase_id, corte, requisito, cumplido_en, nota)"
                     " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (estudiante_id, clase_id, corte) DO UPDATE SET"
                     " requisito = excluded.requisito, cumplido_en = excluded.cumplido_en, nota = excluded.nota"
                     " WHERE cortes.firmado_por_id IS NULL RETURNING corte",
                     eid, kid, n, requisito, fecha or None, nota).fetchone():
                anotar(f"Anotó el {CORTES[n].lower()} de {quien_es}" + (f": nota {nota}" if nota is not None else ""))
                flash(f"{CORTES[n]} guardado.", "ok")
            else:
                flash(f"El {CORTES[n].lower()} ya está firmado: quite la firma para cambiarlo.", "error")
        elif accion == "firmar":  # se firma lo cumplido: con su fecha y su nota
            if sql("UPDATE cortes SET firmado_por_id = %s, firmado_en = now() WHERE estudiante_id = %s AND clase_id = %s"
                   " AND corte = %s AND firmado_por_id IS NULL AND cumplido_en IS NOT NULL AND nota IS NOT NULL"
                   " RETURNING corte", yo, eid, kid, n).fetchone():
                anotar(f"Firmó el {CORTES[n].lower()} de {quien_es}")
                flash(f"{CORTES[n]} firmado.", "ok")
            else:
                flash("Para firmar el corte anote primero la fecha de cumplimiento y la nota.", "error")
        elif accion == "quitar_firma":  # solo el profesor que firmó
            if sql("UPDATE cortes SET firmado_por_id = NULL, firmado_en = NULL WHERE estudiante_id = %s AND clase_id = %s"
                   " AND corte = %s AND firmado_por_id = %s RETURNING corte", eid, kid, n, yo).fetchone():
                anotar(f"Quitó su firma del {CORTES[n].lower()} de {quien_es}")
                flash(f"{CORTES[n]} sin firma otra vez.", "ok")
        return redirect(aqui)
    cortes = {c["corte"]: c for c in sql("SELECT * FROM cortes WHERE estudiante_id = %s AND clase_id = %s", eid, kid)}
    return render_template("evaluacion-academica.html", **comun(), k=k, i=i, alumno=cuentas()[eid], cortes=cortes,
                           nombres_cortes=CORTES, editable=es_suyo, nombre_de=nombre_de,
                           observaciones_maximo=OBSERVACIONES_MAXIMO)


def error_de_la_base(e):
    """El mensaje de un RAISE de la base. La base ya desplegada todavia dice "clase": en pantalla es "grupo"."""
    return str(e.diag.message_primary or e).replace("clases", "grupos").replace("esa clase", "ese grupo")


def usar_codigo(codigo, cuenta_id):
    """Inscribe al estudiante en la clase del código (la base lo hace en una sola operación y lo anota en la bitácora).
    Devuelve el error para mostrar, o None si entró."""
    try:
        with bd().transaction():
            sql("SELECT usar_invitacion(%s, %s)", codigo, cuenta_id)
    except psycopg.errors.RaiseException as e:
        return error_de_la_base(e)
    return None


@app.route("/registro/<codigo>", methods=["GET", "POST"])
def registro(codigo):
    """Página a la que lleva el QR de una clase. Un estudiante nuevo crea su cuenta (CIF, nombre, correo, año y
    contraseña) y entra a la clase; uno que ya tiene cuenta entra con su contraseña y queda inscrito también
    en esta clase (sin salir de las otras).
    Cada código sirve una sola vez y vence; solo crea cuentas de estudiante."""
    invitacion = sql(INVITACIONES + " WHERE i.codigo = %s", codigo).fetchone()
    k = invitacion and sql(CLASES + " WHERE k.id = %s", invitacion["clase_id"]).fetchone()
    datos = {"cif": "", "nombre": "", "correo": "", "anio": None, "errores": {}}
    yo = quien()
    if request.method == "POST" and ip_frenada(ip_del_usuario()):
        flash(DEMASIADOS_DESDE_LA_RED, "error")
    elif request.method == "POST" and invitacion and invitacion["estado"] == "Disponible":
        if request.form.get("accion") == "entrar":  # ya tiene cuenta: inicia sesion y vuelve aqui
            session["codigo_clase"] = codigo
            return redirect(url_for("entrar"))
        if request.form.get("accion") == "unirse" and yo and yo[2] == "estudiante":
            if error := usar_codigo(codigo, yo[0]):
                flash(error, "error")
                return redirect(url_for("registro", codigo=codigo))
            flash(f"Quedó inscrito en el grupo {k['nombre']} de {k['profesor']}.", "ok")
            return redirect(url_for("menu"))
        cif, nombre, correo = (request.form.get(c, "").strip() for c in ("cif", "nombre", "correo"))
        anio = request.form.get("anio", type=int)
        clave, errores = request.form.get("clave", ""), datos["errores"]
        datos.update(cif=cif, nombre=nombre, correo=correo, anio=anio)
        ya_existe = "Ya existe una cuenta con ese CIF. Si es suya, entre con su contraseña; si no, avise a la Facultad."
        if not cif.isalnum() or len(cif) > CIF_MAXIMO:
            errores["cif"] = "Escriba su CIF, solo con números y letras."
        elif por_cif(cif):
            errores["cif"] = ya_existe
        if not nombre or len(nombre) > NOMBRE_MAXIMO:
            errores["nombre"] = "Escriba su nombre completo."
        if not CORREO.fullmatch(correo) or len(correo) > 120:
            errores["correo"] = "Escriba su correo, por ejemplo nombre@uamv.edu.ni."
        elif sql("SELECT 1 FROM cuentas WHERE lower(correo) = lower(%s)", correo).fetchone():
            errores["correo"] = "Ese correo ya es de otra cuenta."
        if anio not in ANIOS:
            errores["anio"] = "Elija el año de la carrera que cursa."
        if len(clave) < CLAVE_MINIMA:
            errores["clave"] = f"La contraseña debe tener al menos {CLAVE_MINIMA} caracteres."
        elif clave != request.form.get("clave2", ""):
            errores["clave2"] = "Las dos contraseñas no son iguales."
        if errores:  # cuenta como intento fallido: "ese CIF ya existe" serviria para averiguar CIF
            ip_frenada(ip_del_usuario(), sumar=True)
        else:
            cifrada = cifrar(clave)
            try:
                with bd().transaction():  # la cuenta y su entrada a la clase, juntas o ninguna
                    cid = sql("INSERT INTO cuentas (cif, nombre, correo, anio, rol, clave_hash)"
                              " VALUES (%s, %s, %s, %s, 'estudiante', %s) RETURNING id",
                              cif, nombre, correo, anio, cifrada).fetchone()["id"]
                    sql("SELECT usar_invitacion(%s, %s)", codigo, cid)
            except psycopg.errors.UniqueViolation:  # otro la creó con ese CIF o correo en el mismo instante
                errores["cif"] = ya_existe
            except psycopg.errors.RaiseException as e:  # el código se usó o venció mientras llenaba el formulario
                flash(error_de_la_base(e), "error")
            else:
                g.pop("cuentas", None)  # para que la sesión ya encuentre la cuenta nueva
                session.clear()
                session.permanent = True
                session["cuenta"] = cid
                anotar_lugar_del_equipo()
                anotar(f"Creó su cuenta con un código del grupo {k['nombre']}")
                flash("Cuenta creada. La próxima vez entre con su CIF y la contraseña que acaba de crear.", "ok")
                return marcar_sesion(redirect(url_for("menu")))
    return render_template("registro-de-estudiante.html", **datos, invitacion=invitacion, k=k, yo=yo, clave_minima=CLAVE_MINIMA,
                           anios=ANIOS, cif_maximo=CIF_MAXIMO, nombre_maximo=NOMBRE_MAXIMO)


REQUISITOS = ("SELECT t.id, t.verificado_por_id, a.nombre || coalesce(' del ' || t.diente, '') AS tratamiento,"
              " p.id AS pid, p.nombre AS paciente, p.expediente, c.estudiante_id,"
              " to_char(c.inicio AT TIME ZONE 'America/Managua', 'YYYY-MM-DD') AS fecha"
              " FROM tratamientos t JOIN citas c ON c.id = t.cita_id JOIN tarifario a ON a.id = t.tarifario_id"
              " JOIN pacientes p ON p.id = t.paciente_id WHERE p.eliminado_en IS NULL")


@app.route("/control", methods=["GET", "POST"])
def control():
    """Formato de entrega y control de requisitos: lo que realizó el estudiante en la asignatura clínica del grupo,
    con el paciente, su nº de expediente, el comprobante de pago, la fecha y la firma del docente. El profesor
    firma cada tratamiento; el estudiante lo imprime al final del curso."""
    yo, _, rol = quien()
    estudiantes = [] if rol == "estudiante" else estudiantes_visibles()
    elegido = yo if rol == "estudiante" else request.args.get("estudiante", type=int)
    if rol != "estudiante" and elegido not in dict(estudiantes):
        elegido = None
    grupos = clases_de(elegido) if elegido else []
    grupo = next((k for k in grupos if k["id"] == request.args.get("grupo", type=int)), grupos[0] if grupos else None)
    filtro = {k: v for k, v in (("estudiante", elegido if rol != "estudiante" else None),
                                ("grupo", grupo and grupo["id"])) if v}
    if request.method == "POST" and rol == "profesor":
        accion, tid, t = request.form.get("accion"), request.form.get("id", type=int), None
        if accion == "firmar":  # solo lo que realizaron los estudiantes de sus grupos
            t = sql("UPDATE tratamientos t SET verificado_por_id = %s FROM citas c WHERE t.id = %s AND c.id = t.cita_id"
                    " AND t.verificado_por_id IS NULL AND es_profesor_de(%s, c.estudiante_id)"
                    " RETURNING t.id, c.estudiante_id", yo, tid, yo).fetchone()
        elif accion == "quitar_firma":  # solo el profesor que firmó puede quitar su firma
            t = sql("UPDATE tratamientos t SET verificado_por_id = NULL FROM citas c WHERE t.id = %s AND c.id = t.cita_id"
                    " AND t.verificado_por_id = %s RETURNING t.id, c.estudiante_id", tid, yo).fetchone()
        if t:
            anotar(("Firmó" if accion == "firmar" else "Quitó su firma de")
                   + f" el requisito {documento(t['id'])} de {nombre_de(t['estudiante_id'])}")
            flash(f"Requisito {documento(t['id'])} " + ("firmado." if accion == "firmar" else "sin firma otra vez."), "ok")
        return redirect(url_for("control", **filtro))
    # La asignatura clínica del grupo es un área del tarifario: entran los tratamientos de esa área
    area = grupo["area"] if grupo else ""
    filas = sql(REQUISITOS + " AND (%s::int IS NULL OR c.estudiante_id = %s) AND (%s = '' OR a.area = %s)"
                " ORDER BY c.inicio, t.id", elegido, elegido, area, area).fetchall()
    if rol == "profesor" and not elegido:  # sin elegir estudiante, los de todos los de sus grupos
        filas = [f for f in filas if f["estudiante_id"] in dict(estudiantes)]
    return render_template("hoja-de-control.html", **comun(), filas=filas, elegido=elegido, estudiantes=estudiantes,
                           grupos=grupos, grupo=grupo, hoy=hoy(), nombre_de=nombre_de, dias=DIAS,
                           alumno=cuentas().get(elegido), turnos=turnos_de(elegido) if elegido else [])


TIPOS_COMENTARIO = {"falla": "Algo falló", "sugerencia": "Sugerencia", "duda": "Duda"}
COMENTARIO_MAXIMO = 2000  # caracteres de un comentario o de la respuesta


@app.route("/comentarios", methods=["GET", "POST"])
def comentarios():
    """Comentarios para mejorar el sistema. El estudiante y el profesor cuentan qué falló, qué sugieren o qué no
    entienden, en qué pantalla, con una captura opcional, y ven la respuesta. La Facultad los lee, los filtra, los
    responde y los marca atendidos."""
    yo, _, rol = quien()
    filtro = {k: request.args.get(k, "") for k in ("tipo", "estado")}
    if request.method == "POST" and rol != "facultad":
        tipo, pantalla = request.form.get("tipo"), request.form.get("pantalla", "")
        texto = request.form.get("texto", "").strip()
        calificacion = request.form.get("calificacion", type=int)
        archivo = request.files.get("captura")
        imagen = foto_jpeg(archivo) if archivo and archivo.filename else None
        if tipo not in TIPOS_COMENTARIO or not texto or len(texto) > COMENTARIO_MAXIMO:
            flash(f"Elija el tipo y cuente qué pasó (hasta {COMENTARIO_MAXIMO} caracteres).", "error")
        elif pantalla not in ("", *(t for t, _ in MENUS[rol]), "Otra"):
            flash("Elija la pantalla de la lista.", "error")
        elif calificacion is not None and not 1 <= calificacion <= 5:
            flash("La calificación va de 1 a 5 estrellas.", "error")
        elif archivo and archivo.filename and not imagen:
            flash("La captura tiene que ser JPG o PNG de hasta 5 MB.", "error")
        else:
            sql("INSERT INTO comentarios (cuenta_id, tipo, pantalla, texto, calificacion, url) VALUES (%s, %s, %s, %s, %s, %s)",
                yo, tipo, pantalla, texto, calificacion, guardar_archivo("comentarios", imagen) if imagen else None)
            anotar(f"Envió un comentario ({TIPOS_COMENTARIO[tipo].lower()}" + (f", en {pantalla}" if pantalla else "") + ")")
            flash("¡Gracias! La Facultad lo revisa y le responde aquí mismo.", "ok")
        return redirect(url_for("comentarios"))
    if request.method == "POST":  # la Facultad responde y lo marca atendido, o lo vuelve a abrir
        cid, accion = request.form.get("id", type=int), request.form.get("accion")
        respuesta = request.form.get("respuesta", "").strip()[:COMENTARIO_MAXIMO]
        if accion == "atender":
            c = sql("UPDATE comentarios SET respuesta = %s, atendido_por_id = %s, atendido_en = now() WHERE id = %s"
                    " AND atendido_en IS NULL RETURNING id", respuesta, yo, cid).fetchone()
            if c:
                anotar(f"Atendió el comentario Nº {cid}" + (f": {respuesta}" if respuesta else ""))
                flash(f"Comentario Nº {cid} atendido.", "ok")
        elif accion == "reabrir":
            if sql("UPDATE comentarios SET atendido_por_id = NULL, atendido_en = NULL WHERE id = %s"
                   " AND atendido_en IS NOT NULL RETURNING id", cid).fetchone():
                anotar(f"Volvió a abrir el comentario Nº {cid}")
                flash(f"Comentario Nº {cid} abierto otra vez.", "ok")
        return redirect(url_for("comentarios", **{k: v for k, v in filtro.items() if v}))
    lista = sql("SELECT c.*, k.nombre, k.rol, to_char(c.creado_en AT TIME ZONE 'America/Managua', 'DD/MM/YYYY HH24:MI')"
                " AS cuando FROM comentarios c JOIN cuentas k ON k.id = c.cuenta_id"
                " WHERE (%s OR c.cuenta_id = %s) AND (%s = '' OR c.tipo = %s)"
                " AND (%s = '' OR (c.atendido_en IS NULL) = (%s = 'pendientes'))"
                " ORDER BY c.atendido_en IS NOT NULL, c.id DESC LIMIT 300",
                rol == "facultad", yo, filtro["tipo"], filtro["tipo"], filtro["estado"], filtro["estado"]).fetchall()
    promedio = sql("SELECT round(avg(calificacion), 1) AS p, count(calificacion) AS n FROM comentarios").fetchone()
    return render_template("comentarios.html", **comun(), lista=lista, tipos=TIPOS_COMENTARIO, filtro=filtro,
                           pantallas=[t for t, _ in MENUS[rol]] + ["Otra"], maximo=COMENTARIO_MAXIMO,
                           promedio=promedio, nombre_de=nombre_de, roles=ROLES)


@app.route("/comentarios/<int:cid>.jpg")
def captura_comentario(cid):
    # La ven quien envió el comentario y la Facultad
    yo, _, rol = quien()
    c = sql("SELECT url FROM comentarios WHERE id = %s AND url IS NOT NULL AND (%s OR cuenta_id = %s)",
            cid, rol == "facultad", yo).fetchone()
    if not c:
        return redirect(url_for("comentarios"))
    return ver_archivo(c["url"])


@app.route("/bitacora")
def bitacora():
    """Quién hizo qué y a qué hora. La revisan el profesor (lo de sus estudiantes) y la Facultad (todo)."""
    if quien()[2] == "estudiante":
        return redirect(url_for("menu"))
    f = filtros_de_bitacora()
    return render_template("bitacora.html", **comun(), lineas=movimientos(f, 500), f=f, filtrado=any(f.values()),
                           roles=ROLES)


def celda_csv(valor):
    """El valor para una celda del CSV. Lo que empieza con = + - @ Excel lo ejecuta como formula, y la bitacora
    trae texto que escriben los usuarios (el nombre de un paciente, un motivo): se le antepone un apostrofo."""
    texto = str(valor or "")
    return "'" + texto if texto[:1] in ("=", "+", "-", "@", "\t", "\r") else texto


@app.route("/bitacora.csv")
def bitacora_csv():
    """Lo filtrado de la bitacora, completo (sin el tope de 500), para abrirlo en Excel. La descarga se anota."""
    if quien()[2] == "estudiante":
        return redirect(url_for("menu"))
    f = filtros_de_bitacora()
    salida = io.StringIO()
    hoja = csv.writer(salida)
    hoja.writerow(["Fecha y hora", "Usuario", "CIF", "Rol", "Acción", "Detalle", "Ubicación"])
    for l in movimientos(f):
        hoja.writerow([celda_csv(v) for v in (l["cuando"], l["nombre"], l["cif"], ROLES.get(l["rol"], "Sistema"),
                                              l["accion"], l["detalle"], l["lugar"])])
    usados = ", ".join(f"{c} {v}" for c, v in f.items() if v)
    anotar("Descargó la bitácora" + (f" ({usados})" if usados else ""))
    return Response(salida.getvalue().encode("utf-8-sig"), mimetype="text/csv", headers={
        "Content-Disposition": f"attachment; filename=bitacora-{hoy()}.csv"})


def filtros_de_bitacora():
    """RF18: fechas (las que no son fechas se ignoran), usuario (nombre o CIF) y lo que se hizo."""
    f = {c: request.args.get(c, "").strip() for c in ("desde", "hasta", "usuario", "accion")}
    for c in ("desde", "hasta"):
        try:
            datetime.strptime(f[c], "%Y-%m-%d")
        except ValueError:
            f[c] = ""
    return f

def sin_tildes(texto):
    """En minusculas y sin tildes, igual que SIN_TILDES en la base: asi «rechazo» encuentra «Rechazó»."""
    return "".join(c for c in unicodedata.normalize("NFD", texto.lower()) if not unicodedata.combining(c))

SIN_TILDES = "translate(lower({}), 'áàäâéèëêíìïîóòöôúùüûñ', 'aaaaeeeeiiiioooouuuun')"

def movimientos(f, limite=None):
    """Los movimientos de la bitacora con esos filtros, del mas nuevo al mas viejo. Usuario y accion se buscan
    sin importar tildes ni mayusculas; cada palabra de la accion tiene que aparecer, en cualquier orden, en la
    accion o en su detalle. La Facultad ve todo; el profesor, solo lo suyo y lo de los estudiantes que supervisa
    (RNF06: la bitacora nombra pacientes y cedulas, y los de otros grupos no son suyos)."""
    como = lambda t: "%" + re.sub(r"([\\%_])", r"\\\1", sin_tildes(t)) + "%"  # noqa: E731
    dia = "(b.creado_en AT TIME ZONE 'America/Managua')::date"
    condiciones, args = ["true"], []
    yo, _, rol = quien()
    if rol == "profesor":
        condiciones.append("(b.cuenta_id = %s OR es_profesor_de(%s, b.cuenta_id))")
        args += [yo, yo]
    if f["desde"]:
        condiciones.append(f"{dia} >= %s::date")
        args.append(f["desde"])
    if f["hasta"]:
        condiciones.append(f"{dia} <= %s::date")
        args.append(f["hasta"])
    if f["usuario"]:
        nombre, cif = SIN_TILDES.format("coalesce(c.nombre, 'Sistema')"), SIN_TILDES.format("b.cif_registrado")
        condiciones.append(f"({nombre} LIKE %s OR {cif} LIKE %s)")
        args += [como(f["usuario"])] * 2
    for palabra in f["accion"].split():
        condiciones.append(SIN_TILDES.format("b.accion || ' ' || coalesce(b.detalle, '')") + " LIKE %s")
        args.append(como(palabra))
    return sql("SELECT to_char(b.creado_en AT TIME ZONE 'America/Managua', 'DD/MM/YYYY HH24:MI') AS cuando,"
               " b.cif_registrado AS cif, coalesce(c.nombre, 'Sistema') AS nombre, c.rol, b.accion, b.detalle, b.lugar"
               " FROM bitacora b LEFT JOIN cuentas c ON c.id = b.cuenta_id WHERE " + " AND ".join(condiciones)
               + " ORDER BY b.id DESC" + (f" LIMIT {int(limite)}" if limite else ""), *args).fetchall()


def firma_png(p):
    """La firma dibujada, lista para ponerla en el PDF; None si no hay."""
    if not p.get("firma", "").startswith("data:image/png;base64,"):
        return None
    try:
        return ImageReader(io.BytesIO(base64.b64decode(p["firma"].split(",", 1)[1])))
    except ValueError:  # firma recortada o mal formada
        return None


@app.route("/pacientes/<int:pid>/expediente.pdf")
def expediente_pdf(pid):
    # El estudiante a cargo, el profesor que revisa y la Facultad bajan el expediente en PDF
    p = paciente(pid)
    if not p:
        return redirect(url_for("pacientes"))
    p["trabajo"] = trabajo_de(p)
    archivo = io.BytesIO()
    hoja = canvas.Canvas(archivo, pagesize=letter)
    _, alto = letter
    y = alto - 60

    def linea(texto, fuente="Helvetica", tamano=11, salto=16):
        nonlocal y
        if y < 90:  # ya cabe poco: pasa a la hoja siguiente
            hoja.showPage()
            y = alto - 60
        hoja.setFont(fuente, tamano)
        hoja.drawString(50, y, texto)
        y -= salto

    linea("Expediente clínico", "Helvetica-Bold", 16, 20)
    linea(f"Clínicas Odontológicas · Facultad de Odontología UAM · {dmy(hoy())}", "Helvetica", 9, 28)
    for etiqueta, valor in (("Nº de paciente", p["id"]), ("Nº de expediente", p["expediente"] or "—"),
                            ("Nombre", p["nombre"]), ("Cédula", p["cedula"]), ("Teléfono", p["telefono"] or "—"),
                            ("Razón de la consulta", p["razon"] or "—"),
                            ("Estudiante a cargo", nombre_de(p["estudiante_id"])),
                            ("Estado", "Aprobado" if p["aprobado"] else f"Rechazado: {p['rechazo']}" if p["rechazo"]
                             else "Pendiente de aprobación")):
        linea(f"{etiqueta}: {valor}")
    if p["finalizado_en"]:
        linea(f"Recibió el alta el {p['finalizado_en'].astimezone(MANAGUA):%d/%m/%Y} por {nombre_de(p['finalizado_por_id'])}: "
              f"{p['finalizado_resumen']}")

    y -= 10
    h = historia_de(pid)
    linea("Historia clínica" + ("" if h.get("completa") else " (BORRADOR, sin completar)"), "Helvetica-Bold", 12)
    for c, etiqueta in {**DEL_PACIENTE, **HISTORIA}.items():
        if c == "sexo" and h.get(c):
            linea(f"{etiqueta}: {SEXOS.get(h[c], h[c])}", "Helvetica", 10)
        elif h.get(c):
            linea(f"{etiqueta}: {dmy(h[c]) if c == 'nacimiento' else h[c]}"[:110], "Helvetica", 10)
    for a in alertas_de(h):
        linea(f"ALERTA - {a}"[:110], "Helvetica-Bold", 10)

    y -= 10
    linea("Trabajo por estudiante", "Helvetica-Bold", 12)
    for t in p["trabajo"]:
        hasta = t["hasta"].astimezone(MANAGUA).strftime(FORMATO) if t["hasta"] else "hoy"
        linea(f"- {nombre_de(t['estudiante_id'])}: {t['desde'].astimezone(MANAGUA):%d/%m/%Y} a {hasta}."
              f" {t['resumen'] or ''}", "Helvetica", 10)

    agenda = sql(CITAS + " WHERE c.paciente_id = %s ORDER BY c.inicio", pid).fetchall()
    if agenda:
        y -= 10
        linea("Citas", "Helvetica-Bold", 12)
        for c in agenda:
            linea(f"- {dmy(c['fecha'])} {c['hora']}-{c['hora_fin']} · {c['razon']} · {c['sala']} · {ESTADOS_CITA[c['estado']]}"
                  + (f" ({c['motivo_cancelacion']})" if c["motivo_cancelacion"] else ""), "Helvetica", 10)

    y -= 10
    linea("Odontograma", "Helvetica-Bold", 12)
    linea(f"Revisión del profesor: {REVISIONES[p['odonto_revision']]}"
          + (f" ({nombre_de(p['odonto_revisor_id'])})" if p["odonto_revision"] in ("aprobada", "devuelta") else ""),
          "Helvetica", 10)
    dientes, caras = dientes_de(pid), caras_de(pid)
    cpo = cpo_de(dientes, caras)
    linea(f"Índice CPO-D: C = {cpo['c']} · P = {cpo['p']} · O = {cpo['o']} · CPO = {cpo['cpo']}", "Helvetica", 10)
    hallazgos = [d for d in sorted(DIENTES) if d in caras or (d in dientes and (dientes[d]["estado"] != "sano"
                                                                              or dientes[d]["abreviaturas"]))]
    for d in hallazgos:
        f = dientes.get(d) or {"estado": "sano", "nota": "", "hecho": False, "abreviaturas": []}
        linea(f"- Diente {d}: {resumen_del_diente(d, f['estado'], caras.get(d, {}), f['nota'], f['hecho'], f['abreviaturas'])}"
              [:110], "Helvetica", 10)
    if not hallazgos:
        linea("Sin hallazgos anotados: todos los dientes sanos.", "Helvetica", 10)
    if p["odonto_observaciones"]:
        linea(f"Observaciones: {p['odonto_observaciones']}"[:110], "Helvetica", 10)

    y -= 10
    linea("Periodontograma", "Helvetica-Bold", 12)
    linea(f"Revisión del profesor: {REVISIONES[p['perio_revision']]}"
          + (f" ({nombre_de(p['perio_revisor_id'])})" if p["perio_revision"] in ("aprobada", "devuelta") else ""),
          "Helvetica", 10)
    for examen, nombre_examen in EXAMENES.items():  # el examen inicial y, si se hizo, la reevaluación
        perio, indices = periodontograma_de(pid, examen)
        if not indices and examen == 2:
            continue
        fecha = p[f"perio_fecha_{examen}"]
        linea(nombre_examen + (f" del {fecha:%d/%m/%Y}" if fecha else ""), "Helvetica-Bold", 10)
        if indices:
            linea(f"{indices['sitios']} caras sondeadas · sangrado al sondeo {indices['sangrado']} % · bolsa"
                  f" promedio {indices['sondaje']} mm · NI promedio {indices['nic']} mm", "Helvetica", 10)
            # los dientes con la numeración de la hoja (Universal, 1 a 32)
            bolsas = [f"{universal(d)} ({max(s for s in f['bolsa'] if s is not None)} mm)"
                      for d, f in sorted(perio.items(), key=lambda df: universal(df[0]))
                      if f["bolsa"] and any(s is not None and s >= 4 for s in f["bolsa"])]
            linea(f"Caras con bolsa de 4 mm o más: {indices['bolsas4']}; de 6 mm o más: {indices['bolsas6']}.",
                  "Helvetica", 10)
            for i in range(0, len(bolsas), 10):  # la hoja no corta las lineas largas: 10 dientes por linea
                linea(("Dientes con bolsa: " if i == 0 else "") + ", ".join(bolsas[i:i + 10]), "Helvetica", 10)
        else:
            linea("Sin sondaje anotado.", "Helvetica", 10)
    hoja2 = p["perio_examen"] or {}
    for clave, (nombre, _) in EXAMEN_PERIO.items():  # la hoja 2: examen periodontal
        if hoja2.get(clave):
            linea(f"{nombre}: {', '.join(hoja2[clave])}"[:110], "Helvetica", 10)
    for clave, nombre in TEXTOS_PERIO.items():
        if hoja2.get(clave):
            linea(f"{nombre}: {hoja2[clave]}"[:110], "Helvetica", 10)

    y -= 10
    linea("Tratamientos", "Helvetica-Bold", 12)
    for t in plan_de(pid):
        linea(f"- {FASES[t['fase']]}: {t['nombre']}" + (f" del {t['diente']}" if t["diente"] else "") + f" · {cordobas(t['precio'] - t['descuento_monto'])} · "
              + (f"realizado el {dmy(t['realizado'])} · comprobante {documento(t['id'])}"
                 + (f" · firmado por {nombre_de(t['verificado_por_id'])}" if t["verificado_por_id"] else "")
                 if t["realizado"] else "pendiente"), "Helvetica", 10)
    c = cuenta_de(pid)
    linea(f"Plan: {cordobas(c['plan'])} · Realizado: {cordobas(c['realizado'])}", "Helvetica", 10)

    y -= 14
    linea("Consentimiento informado", "Helvetica-Bold", 12)
    firma = firma_png(p)
    if y < 170 and firma:
        hoja.showPage()
        y = alto - 60
    try:
        if not firma:
            raise OSError
        hoja.drawImage(firma, 50, y - 70, width=200, height=70, mask="auto",
                       preserveAspectRatio=True, anchor="sw")
    except OSError:  # sin firma o con una imagen que no se puede leer
        linea("Sin firmar.", "Helvetica", 10)
    else:
        y -= 76
        hoja.line(50, y, 250, y)
        y -= 14
        linea(f"Firma del paciente · {p['firmado_en'].astimezone(MANAGUA):%d/%m/%Y}", "Helvetica", 9)

    hoja.showPage()
    hoja.save()
    return Response(archivo.getvalue(), mimetype="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename=expediente_{p['cedula']}.pdf"})


@app.route("/privacidad")
def privacidad():
    """Politica de privacidad publica (Ley 787). Meta la pide para publicar la app de WhatsApp."""
    return render_template("politica-de-privacidad.html")


@app.route("/mi-clave", methods=["GET", "POST"])
def mi_clave():
    """Cada quien cambia su contraseña. Es obligatorio la primera vez que entra con una que le puso la Facultad.
    Al cambiarla se cierran sus otras sesiones abiertas."""
    yo = quien()[0]
    debe = cuentas()[yo]["debe_cambiar_clave"]
    if request.method == "POST":
        actual, nueva = request.form.get("actual", ""), request.form.get("nueva", "")
        if ip_frenada(ip_del_usuario()):  # con una sesion robada no se puede adivinar la contraseña actual
            flash(DEMASIADOS_DESDE_LA_RED, "error")
        elif not clave_correcta(sql("SELECT clave_hash FROM cuentas WHERE id = %s", yo).fetchone()["clave_hash"], actual):
            flash("La contraseña actual no es correcta.", "error")
            ip_frenada(ip_del_usuario(), sumar=True)
        elif len(nueva) < CLAVE_MINIMA:
            flash(f"La contraseña nueva debe tener al menos {CLAVE_MINIMA} caracteres.", "error")
        elif nueva != request.form.get("nueva2", ""):
            flash("Las dos contraseñas nuevas no son iguales.", "error")
        elif nueva == actual:
            flash("La contraseña nueva tiene que ser distinta de la actual.", "error")
        else:
            session["version"] = sql("UPDATE cuentas SET clave_hash = %s, debe_cambiar_clave = false,"
                                     " sesion_version = sesion_version + 1 WHERE id = %s RETURNING sesion_version",
                                     cifrar(nueva), yo).fetchone()["sesion_version"]
            g.pop("cuentas", None)  # ya con la version nueva
            anotar("Cambió su contraseña")
            flash("Contraseña cambiada.", "ok")
            return redirect(url_for("menu"))
    return render_template("mi-clave.html", **comun(), debe=debe, clave_minima=CLAVE_MINIMA)


@app.route("/salir", methods=["POST"])
def salir():
    session.clear()
    respuesta = redirect(url_for("entrar"))
    respuesta.delete_cookie(HUBO_SESION)  # salió por su cuenta: no hay nada que avisar
    return respuesta


if __name__ == "__main__":
    crear_tablas()
    print("\n  Clínicas Odontológicas:  http://localhost:5001\n")
    app.run(port=5001)
