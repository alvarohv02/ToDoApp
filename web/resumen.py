"""Resumen de buenos días: lo que hay ese día, enviado solo a una hora fija.

Cada usuario elige en Recordatorios si lo quiere y a qué hora (una para lunes a viernes y otra para el fin
de semana). Por defecto, a las 8:00 entre semana y a las 10:00 los fines de semana (RESUMEN_HORA_LABORABLE
y RESUMEN_HORA_FINDE del .env). Llega por WhatsApp si se puede (has escrito al bot en las últimas 24 h) y si
no por Telegram.
Si el servidor estaba apagado a esa hora, se envía al arrancar (hasta MARGEN después).
"""
from datetime import datetime, timedelta
import json
import logging
import os
import re
import threading
import time

import asistente
import avisos
import db
import telegram_bot
import usuarios
import whatsapp

log = logging.getLogger(__name__)

INTERVALO = 30  # segundos entre comprobaciones
MARGEN = timedelta(hours=3)  # pasado este tiempo ya no tiene sentido mandarlo
AJUSTE = 'resumen_enviado'


def _por_defecto(finde):
    valor = os.getenv('RESUMEN_HORA_FINDE', '10:00') if finde else os.getenv('RESUMEN_HORA_LABORABLE', '08:00')
    valor = valor.strip()
    return valor if re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', valor) else ('10:00' if finde else '08:00')


def preferencias(usuario_id):
    """{'activo': bool, 'laborable': 'HH:MM', 'finde': 'HH:MM'} del resumen de ese usuario."""
    try:
        guardadas = json.loads(db.leer_ajuste(f'resumen:{usuario_id}') or '{}')
    except ValueError:
        guardadas = {}
    return {'activo': bool(guardadas.get('activo', True)),
            'laborable': guardadas.get('laborable') or _por_defecto(False),
            'finde': guardadas.get('finde') or _por_defecto(True)}


def guardar_preferencias(usuario_id, datos):
    """Guarda si quiere el resumen y a qué horas. Lanza DatosNoValidos si una hora no vale."""
    nuevas = preferencias(usuario_id)
    if 'activo' in datos:
        nuevas['activo'] = bool(datos['activo'])
    for campo, nombre in (('laborable', 'de lunes a viernes'), ('finde', 'del fin de semana')):
        if campo in datos:
            valor = str(datos[campo] or '').strip()[:5]
            if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', valor):
                raise db.DatosNoValidos(f'La hora {nombre} no es válida (usa HH:MM)')
            nuevas[campo] = valor
    db.guardar_ajuste(f'resumen:{usuario_id}', json.dumps(nuevas))
    return nuevas


def _hora(dia):
    """Hora del resumen ese día: RESUMEN_HORA_LABORABLE (lunes a viernes) o RESUMEN_HORA_FINDE."""
    valor = os.getenv('RESUMEN_HORA_FINDE', '10:00') if dia.weekday() >= 5 else os.getenv('RESUMEN_HORA_LABORABLE', '08:00')
    try:
        return datetime.strptime(valor.strip(), '%H:%M').time()
    except ValueError:
        log.warning('Hora de resumen no válida: %r (usa HH:MM)', valor)
        return datetime.strptime('10:00' if dia.weekday() >= 5 else '08:00', '%H:%M').time()


def destinos():
    """A quién se envía: una lista de personas, cada una con sus chats por orden de preferencia.

    RESUMEN_DESTINOS usa el formato de CUENTAS_VINCULADAS: personas separadas por ';' y chats por ','
    ("34600111222,tg:123456789"). Si está vacío: cada usuario, en su WhatsApp y, si no se puede, en su
    Telegram. Sin usuarios creados: el primero de WHATSAPP_ALLOWED_NUMBERS y el primer id numérico de
    TELEGRAM_ALLOWED_USERS.
    """
    configurados = [[c.strip() for c in grupo.split(',') if c.strip()]
                    for grupo in os.getenv('RESUMEN_DESTINOS', '').split(';')]
    configurados = [grupo for grupo in configurados if grupo]
    if configurados:
        return configurados
    # Con usuarios: cada uno recibe el suyo en su WhatsApp y, si no se puede, en su Telegram
    if db.hay_usuarios():
        personas = []
        for usuario in db.listar_usuarios():
            chats = usuarios.chats_de(usuario)
            whatsapp = [c for c in chats if not c.startswith('tg:')][:1]
            telegram = [c for c in chats if c.startswith('tg:')][:1]
            if whatsapp + telegram:
                personas.append(whatsapp + telegram)
        return personas
    chats =[n.strip() for n in os.getenv('WHATSAPP_ALLOWED_NUMBERS', '').split(',') if n.strip()][:1]
    chats += [f'tg:{u.strip()}' for u in os.getenv('TELEGRAM_ALLOWED_USERS', '').split(',') if u.strip().isdigit()][:1]
    return [chats] if chats else []


def _enviar(destino, texto):
    if destino.startswith('tg:'):
        telegram_bot.enviar_mensaje(int(destino[3:]), texto)
        return True
    # WhatsApp solo deja escribir primero si has hablado con el bot en las últimas 24 h
    if avisos._dentro_de_ventana(destino):
        return whatsapp.enviar_mensaje(destino, texto)
    log.info('Resumen no enviado por WhatsApp a %s: más de 24 h sin escribir al bot', destino)
    return False


def _enviar_a_alguno(chats, texto):
    """Prueba los chats en orden (WhatsApp antes que Telegram) y para en el primero que funciona."""
    for chat in chats:
        try:
            if _enviar(chat, texto):
                return chat
        except Exception:
            log.exception('Error enviando el resumen a %s', chat)
    return None


def _chats_resumen(usuario):
    """Su WhatsApp y, si no se puede, su Telegram."""
    chats = usuarios.chats_de(usuario)
    return [c for c in chats if not c.startswith('tg:')][:1] + [c for c in chats if c.startswith('tg:')][:1]


def comprobar(ahora=None):
    """Envía el resumen de hoy a quien ya le toque y aún no lo tenga. Devuelve a quién se ha enviado."""
    if os.getenv('RESUMEN_DIARIO', 'true').lower() == 'false':
        return []
    ahora = ahora or datetime.now()
    if db.hay_usuarios() and not os.getenv('RESUMEN_DESTINOS', '').strip():
        return _comprobar_usuarios(ahora)
    hoy = ahora.date()
    momento = datetime.combine(hoy, _hora(hoy))
    if not momento <= ahora < momento + MARGEN or db.leer_ajuste(AJUSTE) == hoy.isoformat():
        return []

    # Se apunta antes de enviar: si un envío falla no se reintenta cada 30 segundos durante horas
    db.guardar_ajuste(AJUSTE, hoy.isoformat())
    enviados = []
    for chats in destinos():
        enviado = _enviar_a_alguno(chats, asistente.resumen_del_dia(chats[0], hoy))
        if enviado:
            enviados.append(enviado)
        else:
            log.warning('No se pudo enviar el resumen por ninguno de: %s', ', '.join(chats))
    log.info('Resumen del día enviado a: %s', ', '.join(enviados) or 'nadie')
    return enviados


def _comprobar_usuarios(ahora):
    """Cada usuario, a la hora que ha elegido (si lo quiere)."""
    hoy = ahora.date()
    enviados = []
    for usuario in db.listar_usuarios():
        if usuario.get('estado', 'activo') != 'activo':
            continue
        preferencia = preferencias(usuario['id'])
        if not preferencia['activo']:
            continue
        hora = datetime.strptime(preferencia['finde' if hoy.weekday() >= 5 else 'laborable'], '%H:%M').time()
        momento = datetime.combine(hoy, hora)
        clave = f'resumen_enviado:{usuario["id"]}'
        # (AJUSTE: el de cuando había una sola hora para todos, para no repetirlo el día que se cambia)
        if not momento <= ahora < momento + MARGEN or hoy.isoformat() in (db.leer_ajuste(clave), db.leer_ajuste(AJUSTE)):
            continue
        chats = _chats_resumen(usuario)
        if not chats:
            continue
        # Se apunta antes de enviar: si un envío falla no se reintenta cada 30 segundos durante horas
        db.guardar_ajuste(clave, hoy.isoformat())
        enviado = _enviar_a_alguno(chats, asistente.resumen_del_dia(chats[0], hoy))
        if enviado:
            enviados.append(enviado)
        else:
            log.warning('No se pudo enviar el resumen por ninguno de: %s', ', '.join(chats))
    if enviados:
        log.info('Resumen del día enviado a: %s', ', '.join(enviados))
    return enviados


def _bucle():
    while True:
        try:
            comprobar()
        except Exception:
            log.exception('Error con el resumen del día')
        time.sleep(INTERVALO)


def arrancar_en_segundo_plano():
    threading.Thread(target=_bucle, name='resumen', daemon=True).start()
