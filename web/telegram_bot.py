"""Bot de Telegram conectado al mismo asistente que WhatsApp.

Usa long polling: el servidor pregunta a Telegram por mensajes nuevos, así que no hace falta
abrir puertos, dominio ni HTTPS. Se arranca en un hilo desde app.py si hay TELEGRAM_TOKEN.
"""
import logging
import os
import re
import threading
import time

import requests

import asistente
import usuarios

log = logging.getLogger(__name__)

LIMITE_TELEGRAM = 4096

# Comandos del menú de Telegram, traducidos a frases que entiende el motor de reglas
COMANDOS = {
    '/start': ('ayuda', 'Cómo usar el bot'),
    '/ayuda': ('ayuda', 'Ayuda por temas'),
    '/hoy': ('qué tengo hoy', 'Tareas para hoy y atrasadas'),
    '/semana': ('qué tengo esta semana', 'Tareas de esta semana'),
    '/tareas': ('tareas', 'Todas las pendientes'),
    '/sinfecha': ('tareas sin fecha', 'Tareas sin fecha límite'),
    '/atrasadas': ('tareas atrasadas', 'Tareas con la fecha pasada'),
    '/recordatorios': ('mis recordatorios', 'Recordatorios pendientes'),
    '/correos': ('correos', 'Correos sin leer'),
    '/deshacer': ('deshaz', 'Deshacer lo último que hice'),
}


def _api(metodo, espera_http=15, **datos):
    url = f'https://api.telegram.org/bot{os.getenv("TELEGRAM_TOKEN")}/{metodo}'
    respuesta = requests.post(url, json=datos, timeout=espera_http)
    cuerpo = respuesta.json()
    if not cuerpo.get('ok'):
        raise RuntimeError(f'Telegram {metodo}: {cuerpo.get("description")}')
    return cuerpo['result']


_bot = {}


def nombre_del_bot():
    """El @nombre del bot (para el enlace t.me/...), o '' si no hay bot o Telegram no contesta."""
    if not os.getenv('TELEGRAM_TOKEN'):
        return ''
    if not _bot.get('nombre'):
        try:
            _bot['nombre'] = _api('getMe', espera_http=8).get('username', '')
        except (requests.RequestException, RuntimeError, ValueError) as error:
            log.warning('No se pudo saber el nombre del bot de Telegram: %s', error)
            return ''
    return _bot['nombre']


# "/start CÓDIGO": el botón «Conectar con Telegram» de la web abre el bot con el código de esa cuenta
CONECTAR = re.compile(r'/start(?:@\w+)?\s+([A-Za-z0-9]{8})')


def _usuarios_permitidos():
    valor = os.getenv('TELEGRAM_ALLOWED_USERS', '')
    return {u.strip().lstrip('@').lower() for u in valor.split(',') if u.strip()}


def _autorizado(usuario):
    permitidos = _usuarios_permitidos()
    if f'tg:{usuario.get("id")}' in usuarios.chats_del_bot():
        return True  # usuario aprobado en la web
    return str(usuario.get('id')) in permitidos or (usuario.get('username') or '').lower() in permitidos


def _teclado(respuesta):
    """Botones bajo el mensaje si la respuesta los trae (la ayuda), o None: los de elegir, de dos en dos,
    y debajo los de volver atrás."""
    botones = getattr(respuesta, 'botones', None) or []
    atras = getattr(respuesta, 'atras', None) or []
    if not (botones or atras):
        return None
    filas = [[{'text': titulo, 'callback_data': id_} for id_, titulo, _ in botones[i:i + 2]]
             for i in range(0, len(botones), 2)]
    if atras:
        filas.append([{'text': titulo, 'callback_data': id_} for id_, titulo in atras])
    return {'inline_keyboard': filas}


def enviar_mensaje(chat_id, texto):
    teclado = _teclado(texto)
    trozos = [texto[inicio:inicio + LIMITE_TELEGRAM] for inicio in range(0, len(texto), LIMITE_TELEGRAM)]
    for numero, trozo in enumerate(trozos, 1):
        extra = {'reply_markup': teclado} if teclado and numero == len(trozos) else {}
        try:
            # Las respuestas usan *negrita* al estilo WhatsApp, que coincide con el Markdown de Telegram
            _api('sendMessage', chat_id=chat_id, text=trozo, parse_mode='Markdown', **extra)
        except RuntimeError:
            # Un "_" o "*" suelto en el nombre de una tarea rompe el Markdown: se reenvía en texto plano
            _api('sendMessage', chat_id=chat_id, text=trozo, **extra)


def _boton_ayuda(pulsacion):
    """Un botón del menú de ayuda: cambia ese mismo mensaje por el tema elegido (o vuelve al menú)."""
    _api('answerCallbackQuery', callback_query_id=pulsacion['id'])
    mensaje = pulsacion.get('message') or {}
    chat_id = (mensaje.get('chat') or {}).get('id')
    if chat_id is None or not _autorizado(pulsacion.get('from', {})):
        return
    tema = pulsacion['data'].split(':', 1)[1]
    respuesta = asistente.responder(f'tg:{chat_id}', 'ayuda' if tema == 'menu' else f'ayuda {tema}')
    datos = {'chat_id': chat_id, 'message_id': mensaje.get('message_id'), 'text': respuesta[:LIMITE_TELEGRAM]}
    teclado = _teclado(respuesta)
    if teclado:
        datos['reply_markup'] = teclado
    try:
        _api('editMessageText', parse_mode='Markdown', **datos)
    except RuntimeError as error:
        if 'not modified' in str(error):  # dos pulsaciones seguidas en el mismo botón
            return
        try:
            _api('editMessageText', **datos)
        except RuntimeError:  # mensaje demasiado antiguo para editarlo: se manda uno nuevo
            enviar_mensaje(chat_id, respuesta)


def _texto_de(mensaje):
    texto = (mensaje.get('text') or '').strip()
    comando = texto.split()[0].split('@')[0].lower() if texto.startswith('/') else ''
    if comando in COMANDOS:
        return COMANDOS[comando][0]
    return texto


MAX_AUDIO_BYTES = 20 * 1024 * 1024  # límite de descarga de la Bot API


def _responder_audio(chat_id, nota):
    if (nota.get('file_size') or 0) > MAX_AUDIO_BYTES:
        return 'Ese audio es demasiado largo 🙉 Mándamelo en trozos más cortos.'
    _api('sendChatAction', chat_id=chat_id, action='typing')  # "escribiendo..." mientras se transcribe
    archivo = _api('getFile', file_id=nota['file_id'])
    url = f'https://api.telegram.org/file/bot{os.getenv("TELEGRAM_TOKEN")}/{archivo["file_path"]}'
    descarga = requests.get(url, timeout=60)
    descarga.raise_for_status()
    return asistente.responder_audio(f'tg:{chat_id}', descarga.content)


# Botones de los mensajes (inline): otros módulos registran aquí qué hacer con los que empiezan por su prefijo
_botones = {}


def registrar_botones(prefijo, funcion):
    """funcion(pulsacion) atenderá los botones cuyo callback_data empiece por «prefijo:»."""
    _botones[prefijo] = funcion


registrar_botones('ayuda', _boton_ayuda)


# Mensajes de texto que atienden otros módulos antes que el asistente
_lectores = []


def registrar_mensajes(funcion):
    """funcion(chat_id, texto) devuelve la respuesta si el mensaje es suyo, o None para dejarlo al asistente."""
    _lectores.append(funcion)


def _de_otro_modulo(chat_id, texto):
    for funcion in _lectores:
        try:
            respuesta = funcion(chat_id, texto)
        except Exception:
            log.exception('Error en un módulo que atiende mensajes de Telegram')
            return 'Ha habido un error procesando tu mensaje. Inténtalo de nuevo en un momento.'
        if respuesta:
            return respuesta
    return None


def _procesar(update):
    if update.get('callback_query'):
        pulsacion = update['callback_query']
        funcion = _botones.get((pulsacion.get('data') or '').split(':')[0])
        if funcion:
            funcion(pulsacion)
        else:
            _api('answerCallbackQuery', callback_query_id=pulsacion['id'])
        return

    mensaje = update.get('message') or update.get('edited_message')
    if not mensaje:
        return

    chat_id = mensaje['chat']['id']
    usuario = mensaje.get('from', {})

    conectar = CONECTAR.fullmatch((mensaje.get('text') or '').strip())
    if conectar and mensaje['chat'].get('type') == 'private' and usuario.get('id'):
        import conexiones  # aquí para evitar una importación circular al arrancar
        enviar_mensaje(chat_id, conexiones.vincular_telegram(usuario['id'], conectar.group(1)))
        return

    if not _autorizado(usuario):
        log.warning('Mensaje de Telegram de un usuario no autorizado: %s', usuario)
        # Cómo conectarse: con el botón de la web (o, si se registra, poniendo su id)
        enviar_mensaje(chat_id, 'Todavía no puedes usar este bot. Para conectarlo, entra en la web, ve a '
                                '*Conexiones* → *Telegram* y pulsa *Conectar con Telegram*.\n\n'
                                f'(Si te lo piden, tu id de Telegram es {usuario.get("id")}.)')
        return

    texto = _texto_de(mensaje)
    nota_de_voz = mensaje.get('voice') or mensaje.get('audio')
    if not texto and not nota_de_voz:
        enviar_mensaje(chat_id, 'Entiendo mensajes de texto y notas de voz ✍️🎙️')
        return

    if texto and not nota_de_voz:
        respuesta = _de_otro_modulo(chat_id, texto)
        if respuesta:
            enviar_mensaje(chat_id, respuesta)
            return

    try:
        if nota_de_voz:
            respuesta = _responder_audio(chat_id, nota_de_voz)
        else:
            respuesta = asistente.responder(f'tg:{chat_id}', texto)
    except Exception:
        log.exception('Error generando la respuesta')
        respuesta = 'Ha habido un error procesando tu mensaje. Inténtalo de nuevo en un momento.'
    enviar_mensaje(chat_id, respuesta)


def escuchar():
    """Bucle de long polling. No termina nunca; los errores de red se reintentan."""
    try:
        _api('setMyCommands', commands=[{'command': c[1:], 'description': d} for c, (_, d) in COMANDOS.items()])
    except (requests.RequestException, RuntimeError) as error:
        log.warning('No se pudo registrar el menú de comandos: %s', error)

    log.info('Bot de Telegram escuchando')
    siguiente = None
    espera = 1
    while True:
        try:
            # Telegram mantiene la petición abierta hasta 50 s si no hay mensajes nuevos
            updates = _api('getUpdates', espera_http=60, offset=siguiente, timeout=50,
                           allowed_updates=['message', 'edited_message', 'callback_query'])
            espera = 1
        except (requests.RequestException, RuntimeError, ValueError) as error:
            log.warning('Error consultando Telegram (reintento en %ss): %s', espera, error)
            time.sleep(espera)
            espera = min(espera * 2, 60)
            continue

        for update in updates:
            siguiente = update['update_id'] + 1
            try:
                _procesar(update)
            except Exception:
                log.exception('Error procesando un mensaje de Telegram')


def arrancar_en_segundo_plano():
    if not os.getenv('TELEGRAM_TOKEN'):
        log.info('Sin TELEGRAM_TOKEN: el bot de Telegram no se arranca')
        return
    threading.Thread(target=escuchar, name='telegram', daemon=True).start()
