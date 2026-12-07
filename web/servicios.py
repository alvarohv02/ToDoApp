"""Estado de los servicios del servidor (otras webs, el correo…) para el panel de inicio del administrador.

Se configuran en el .env, separados por ';':

    SERVICIOS=🌐 Mi web=http://192.168.1.10:8080/; 📧 Correo=tcp://192.168.1.10:993

Cada uno es «nombre=dirección a comprobar», y opcionalmente «|dirección para abrirlo» si la que se abre desde
el navegador es otra (p. ej. la de Tailscale). Si el nombre empieza por un emoji, es su icono.

- http(s)://…: está funcionando si contesta algo que no sea un error del servidor (5xx) ni un 404, y en
  https con un certificado válido para ese nombre. Un 401 o una redirección al inicio de sesión también
  cuentan como funcionando.
- tcp://host:puerto: está funcionando si se puede abrir la conexión (para lo que no es web, como el correo).

Se comprueban todos a la vez desde el contenedor, y el resultado se guarda SERVICIOS_CACHE segundos para
no preguntar en cada visita.
"""
from concurrent.futures import ThreadPoolExecutor
import os
import socket
import threading
import time
from urllib.parse import urlsplit

import requests
from flask import Blueprint, g, jsonify

servicios_bp = Blueprint('servicios', __name__)

ESPERA = 4  # segundos máximos por servicio
_cache = {'momento': 0, 'clave': None, 'datos': []}
_lock = threading.Lock()


def configurados():
    """[{'icono', 'nombre', 'comprobar', 'abrir'}] a partir de SERVICIOS."""
    lista = []
    for trozo in os.getenv('SERVICIOS', '').split(';'):
        nombre, igual, direcciones = trozo.partition('=')
        nombre, direcciones = nombre.strip(), direcciones.strip()
        if not igual or not nombre or not direcciones:
            continue
        comprobar, _, abrir = (d.strip() for d in direcciones.partition('|'))
        icono = ''
        primera, _, resto = nombre.partition(' ')
        if resto and not any(c.isalnum() for c in primera):
            icono, nombre = primera, resto.strip()
        if not abrir and comprobar.startswith(('http://', 'https://')):
            partes = urlsplit(comprobar)
            abrir = f'{partes.scheme}://{partes.netloc}/'
        lista.append({'icono': icono or '🖥️', 'nombre': nombre, 'comprobar': comprobar, 'abrir': abrir})
    return lista


def _comprobar(servicio):
    inicio = time.monotonic()
    direccion = servicio['comprobar']
    try:
        if direccion.startswith('tcp://'):
            partes = urlsplit(direccion)
            with socket.create_connection((partes.hostname, partes.port), timeout=ESPERA):
                pass
            estado, detalle = 'ok', 'Funcionando'
        else:
            respuesta = requests.get(direccion, timeout=ESPERA, allow_redirects=False,
                                     headers={'User-Agent': 'comprobador-de-servicios'})
            if respuesta.status_code >= 500:
                estado, detalle = 'error', f'Error {respuesta.status_code}'
            elif respuesta.status_code == 404:
                # Contesta otra cosa en esa dirección (p. ej. nginx con otra web porque el servicio ya no está)
                estado, detalle = 'error', 'No encontrado'
            else:
                estado, detalle = 'ok', 'Funcionando'
    except requests.exceptions.SSLError:
        # Suele ser que en esa dirección ya no está el servicio y contesta otra web con otro certificado
        estado, detalle = 'error', 'Certificado no válido'
    except requests.Timeout:
        estado, detalle = 'error', 'No contesta'
    except (requests.ConnectionError, OSError):
        estado, detalle = 'error', 'Apagado'
    except (requests.RequestException, ValueError) as error:
        estado, detalle = 'error', f'Error: {type(error).__name__}'
    milisegundos = round((time.monotonic() - inicio) * 1000)
    return {'icono': servicio['icono'], 'nombre': servicio['nombre'], 'abrir': servicio['abrir'],
            'estado': estado, 'detalle': detalle, 'ms': milisegundos if estado == 'ok' else None}


def estado(forzar=False):
    lista = configurados()
    if not lista:
        return []
    try:
        cache = max(0, int(os.getenv('SERVICIOS_CACHE', '60')))
    except ValueError:
        cache = 60
    clave = os.getenv('SERVICIOS', '')
    with _lock:
        if not forzar and _cache['clave'] == clave and time.time() - _cache['momento'] < cache:
            return _cache['datos']
        with ThreadPoolExecutor(max_workers=min(16, len(lista))) as hilos:
            datos = list(hilos.map(_comprobar, lista))
        _cache.update(momento=time.time(), clave=clave, datos=datos)
        return datos


@servicios_bp.route('/api/servicios')
def servicios_api():
    """Solo para el administrador: los demás usuarios no tienen por qué ver qué hay en el servidor."""
    if not g.get('usuario') or not g.usuario['es_admin']:
        return jsonify({'error': 'Solo para el administrador'}), 403
    return jsonify({'servicios': estado(), 'comprobado': _cache['momento']})
