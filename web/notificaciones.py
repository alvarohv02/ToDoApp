"""Notificaciones dentro de la web: la campana de la barra lateral (y del inicio en el móvil).

Por ahora solo hay una: cada vez que alguien inicia sesión en tu cuenta, con el navegador, el
sistema, la IP y la hora. Al dispositivo que acaba de entrar no se le cuenta como nueva (ya sabe
que ha sido él); en los demás sale con el número rojo hasta que se abre la campana.
"""
import ipaddress
import re

from flask import Blueprint, g, jsonify, session

import db

notificaciones_bp = Blueprint('notificaciones', __name__)

# Del más concreto al más general: Edge, Opera y Samsung también dicen "Chrome", y Chrome dice "Safari"
NAVEGADORES = [
    (r'Edg(?:e|A|iOS)?/', 'Edge'),
    (r'OPR/|Opera', 'Opera'),
    (r'SamsungBrowser/', 'Samsung Internet'),
    (r'Firefox/|FxiOS/', 'Firefox'),
    (r'Chrome/|CriOS/', 'Chrome'),
    (r'Safari/', 'Safari'),
]
SISTEMAS = [
    (r'iPhone', 'iPhone'),
    (r'iPad', 'iPad'),
    (r'Android', 'Android'),
    (r'Windows', 'Windows'),
    (r'Mac OS X|Macintosh', 'Mac'),
    (r'CrOS', 'ChromeOS'),
    (r'Linux', 'Linux'),
]
RED_TAILSCALE = ipaddress.ip_network('100.64.0.0/10')


def describir_dispositivo(agente):
    """'Mozilla/5.0 (Windows NT 10.0; ...) Chrome/131...' -> 'Chrome en Windows'."""
    agente = agente or ''
    navegador = next((nombre for patron, nombre in NAVEGADORES if re.search(patron, agente)), '')
    sistema = next((nombre for patron, nombre in SISTEMAS if re.search(patron, agente)), '')
    if navegador and sistema:
        return f'{navegador} en {sistema}'
    return navegador or sistema or 'Un dispositivo desconocido'


def describir_ip(ip):
    """'1.2.3.4' -> 'IP 1.2.3.4'; las de Tailscale y las de casa se dicen como tales."""
    try:
        direccion = ipaddress.ip_address(ip or '')
    except ValueError:
        return ''
    if direccion in RED_TAILSCALE:
        return f'por Tailscale ({ip})'
    if direccion.is_loopback:
        return 'desde el propio servidor'
    if direccion.is_private:
        return f'desde la red de casa ({ip})'
    return f'IP {ip}'


def avisar_inicio_sesion(usuario, agente, ip, sesion):
    """Deja la notificación de que se ha iniciado sesión en la cuenta de ese usuario."""
    donde = describir_ip(ip)
    db.crear_notificacion(
        usuario['id'], 'inicio_sesion', 'Nuevo inicio de sesión',
        describir_dispositivo(agente) + (f' · {donde}' if donde else ''),
        enlace='/cuenta', sesion=sesion)


def sin_leer(usuario):
    """Cuántas notificaciones nuevas tiene el usuario en este dispositivo."""
    return db.contar_notificaciones(usuario['id'], session.get('sid', '')) if usuario else 0


# --- API ---------------------------------------------------------------------------------

@notificaciones_bp.route('/api/notificaciones')
def listar():
    propia = session.get('sid', '')
    notificaciones = db.listar_notificaciones(g.usuario['id'])
    for n in notificaciones:
        n['esta_sesion'] = bool(propia) and n.pop('sesion') == propia
        n.pop('sesion', None)
        if n['esta_sesion']:
            n['leida'] = True  # la de este mismo dispositivo nunca sale como nueva
    return jsonify({'notificaciones': notificaciones, 'sin_leer': sin_leer(g.usuario)})


@notificaciones_bp.route('/api/notificaciones/contar')
def contar():
    return jsonify({'sin_leer': sin_leer(g.usuario)})


@notificaciones_bp.route('/api/notificaciones/leidas', methods=['POST'])
def marcar_leidas():
    db.marcar_notificaciones_leidas(g.usuario['id'])
    return jsonify({'sin_leer': 0})


@notificaciones_bp.route('/api/notificaciones', methods=['DELETE'])
def borrar():
    db.borrar_notificaciones(g.usuario['id'])
    return jsonify({'sin_leer': 0})
