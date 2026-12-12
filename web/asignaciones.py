"""Aviso al encargado de una tarea o de un evento de grupo.

Al crear o cambiar algo de un grupo, en «Persona encargada» se puede mencionar con @ a otro miembro.
Entonces:
- siempre le llega una notificación en la web (la campana);
- si es urgente (tarea de importancia alta, o con fecha límite / que empieza en menos de 48 h), además
  el bot se lo dice por WhatsApp si puede (las 24 h de Meta) o, si no, por Telegram.

El encargado se reconoce por su usuario («@lucia», también dentro de «Lucía (@lucia)»), por el nombre
con el que se registró (sin mirar mayúsculas ni tildes) o solo por el nombre de pila si no hay dos
miembros que se llamen igual.
"""
from datetime import date, datetime, timedelta
import logging
import os
import re
import threading

import db
from fechas import formatear, normalizar

log = logging.getLogger(__name__)

EMOJI_IMPORTANCIA = {'Alta': '🔴', 'Media': '🟡', 'Baja': '🟢'}
URGENTE = timedelta(hours=48)
MENCION = re.compile(r'@([A-Za-z0-9._-]{2,40})')


def _igual(a, b):
    return normalizar(a or '').strip() == normalizar(b or '').strip()


def encargado_del_grupo(elemento):
    """El miembro del grupo de la tarea o el evento que es su encargado, o None."""
    if not elemento or not elemento.get('grupo_id') or not (elemento.get('persona') or '').strip():
        return None
    miembros = db.miembros_de(elemento['grupo_id'])
    persona = elemento['persona'].strip()
    mencion = MENCION.search(persona)
    if mencion:
        return next((m for m in miembros if m['usuario'].lower() == mencion.group(1).lower()), None)
    exactos = [m for m in miembros if _igual(persona, m['nombre']) or _igual(persona, m['usuario'])]
    if len(exactos) == 1:
        return exactos[0]
    if exactos:
        return None  # dos miembros con ese nombre: mejor no avisar a quien no es
    de_pila = [m for m in miembros if (normalizar(m['nombre']).split() or [''])[0] == normalizar(persona)]
    return de_pila[0] if len(de_pila) == 1 else None


# --- ¿Le toca? (para saber quién ve una tarea de grupo) ----------------------------------------------

_VARIOS = re.compile(r'\s*[,;/&+]\s*|\s+(?:y|e)\s+', re.IGNORECASE)


def le_toca(persona, usuario, miembros):
    """True si «persona» (lo escrito en «Persona encargada») es ese usuario del grupo.

    Vale con que sea uno de los encargados («Lucía y Pablo»). Si hay dos miembros con ese nombre, la ven los dos.
    """
    persona = (persona or '').strip()
    menciones = [m.lower() for m in MENCION.findall(persona)]
    if menciones:
        return usuario['usuario'].lower() in menciones
    for parte in {persona, *_VARIOS.split(persona)}:
        exactos = [m['id'] for m in miembros if _igual(parte, m['nombre']) or _igual(parte, m['usuario'])]
        if exactos:
            if usuario['id'] in exactos:
                return True
        elif (normalizar(usuario['nombre']).split() or [''])[0] == normalizar(parte).strip():
            return True
    return False


# --- ¿Es urgente? -------------------------------------------------------------------------------

def _momento(fecha, hora, por_defecto):
    return datetime.combine(date.fromisoformat(fecha), datetime.strptime(hora or por_defecto, '%H:%M').time())


def es_urgente(tipo, elemento, ahora=None):
    """Tarea de importancia alta o con la fecha límite en menos de 48 h (o ya pasada); evento que empieza
    (alguna de sus repeticiones) en las próximas 48 h o que está en curso."""
    ahora = ahora or datetime.now()
    if tipo == 'tarea':
        if elemento.get('importancia') == 'Alta':
            return True
        if not elemento.get('fecha_limite'):
            return False
        return _momento(elemento['fecha_limite'], elemento.get('hora_limite'), '23:59') - ahora < URGENTE
    import eventos
    for ocurrencia in eventos.en_rango(ahora.date() - timedelta(days=1), (ahora + URGENTE).date()):
        if ocurrencia['id'] != elemento['id']:
            continue
        inicio = _momento(ocurrencia['fecha'], ocurrencia.get('hora_inicio'), '00:00')
        fin = _momento(ocurrencia.get('fecha_fin') or ocurrencia['fecha'], ocurrencia.get('hora_fin'), '23:59')
        if fin >= ahora and inicio - ahora < URGENTE:
            return True
    return False


# --- Textos -----------------------------------------------------------------------------------

def _carpeta_del_grupo(tarea):
    """Nombre de la carpeta de la tarea solo si es del grupo (las personales no le dicen nada al otro)."""
    if not tarea.get('carpeta_id'):
        return ''
    with db.get_db_connection() as connection:
        fila = connection.execute('SELECT nombre, grupo_id FROM carpetas WHERE id = ?', (tarea['carpeta_id'],)).fetchone()
    return fila['nombre'] if fila and fila['grupo_id'] == tarea['grupo_id'] else ''


def _detalles(tipo, elemento, hoy):
    partes = []
    if tipo == 'tarea':
        if elemento.get('fecha_limite'):
            cuando = formatear(elemento['fecha_limite'], hoy)
            partes.append(f'para {cuando}' + (f' a las {elemento["hora_limite"]}' if elemento.get('hora_limite') else ''))
        partes.append(f'{EMOJI_IMPORTANCIA.get(elemento["importancia"], "")} importancia {elemento["importancia"].lower()}'.strip())
        carpeta = _carpeta_del_grupo(elemento)
        if carpeta:
            partes.append(f'📁 {carpeta}')
    else:
        import eventos
        cuando = formatear(elemento['fecha'], hoy)
        partes.append(f'{cuando}, {eventos.horario(elemento)}' if elemento.get('hora_inicio') else f'{cuando}, todo el día')
    return partes


def _titulo(tipo, elemento):
    return elemento['nombre'] if tipo == 'tarea' else elemento['titulo']


def textos_aviso(elemento, autor, grupo, hoy=None, tipo='tarea'):
    """(mensaje completo para el bot, versión de una línea para la plantilla de WhatsApp)."""
    hoy = hoy or date.today()
    detalles = _detalles(tipo, elemento, hoy)
    titulo = _titulo(tipo, elemento)
    que = 'una tarea' if tipo == 'tarea' else 'un evento'
    completo = (f'👋 *{autor}* te ha puesto como encargado de {que} del grupo *{grupo}*:\n'
                f'{"📝" if tipo == "tarea" else "📅"} *{titulo}*\n{" · ".join(detalles)}')
    if tipo == 'tarea':
        completo += f'\n\nCuando la acabes, dímelo: «he terminado {titulo[:1].lower() + titulo[1:]}».'
    # Meta no deja saltos de línea en los parámetros de una plantilla
    fecha = f', {detalles[0]}' if tipo == 'evento' or elemento.get('fecha_limite') else ''
    linea = f'{autor} te ha puesto como encargado de «{titulo}» (grupo {grupo}){fecha}'
    return completo, linea


# --- Por dónde avisar ---------------------------------------------------------------------------

def _plantilla():
    """(nombre, idioma) de la plantilla de WhatsApp para estos avisos, o None. Sin una propia, la de recordatorios."""
    if os.getenv('WHATSAPP_TAREA_TEMPLATE'):
        return os.getenv('WHATSAPP_TAREA_TEMPLATE'), os.getenv('WHATSAPP_TAREA_TEMPLATE_LANG') or 'es'
    if os.getenv('WHATSAPP_REMINDER_TEMPLATE'):
        return os.getenv('WHATSAPP_REMINDER_TEMPLATE'), os.getenv('WHATSAPP_REMINDER_TEMPLATE_LANG') or 'es'
    return None


def canal(usuario):
    """Por dónde se le puede escribir ahora: ('whatsapp', chat), ('telegram', chat), ('plantilla', chat) o None.

    WhatsApp si esa persona habló al bot en las últimas 24 h (si no, Meta no deja escribirle libremente);
    si no, Telegram; si no, WhatsApp con una plantilla aprobada.
    """
    import avisos
    import usuarios

    chats = usuarios.chats_de(usuario)
    de_whatsapp = [c for c in chats if not c.startswith('tg:')]
    for chat in de_whatsapp:
        if avisos._dentro_de_ventana(chat):
            return 'whatsapp', chat
    for chat in chats:
        if chat.startswith('tg:'):
            return 'telegram', chat
    if de_whatsapp and _plantilla():
        return 'plantilla', de_whatsapp[0]
    return None


NOMBRE_CANAL = {'whatsapp': 'WhatsApp', 'plantilla': 'WhatsApp', 'telegram': 'Telegram'}


def _enviar(usuario, por_donde, completo, linea):
    import telegram_bot
    import whatsapp

    tipo, chat = por_donde
    try:
        if tipo == 'whatsapp':
            whatsapp.enviar_mensaje(chat, completo)
        elif tipo == 'telegram':
            telegram_bot.enviar_mensaje(int(chat[3:]), completo)
        else:
            nombre, idioma = _plantilla()
            whatsapp.enviar_plantilla(chat, nombre, idioma, [linea])
    except Exception as error:  # noqa: BLE001 - el aviso es opcional: nunca debe impedir guardar
        log.warning('No se pudo avisar a %s de algo asignado: %s', usuario['usuario'], error)


def motivo_sin_canal(usuario):
    """Por qué no se le puede avisar por el bot, para decírselo a quien asigna."""
    import usuarios
    if not usuarios.chats_de(usuario):
        return f'{usuario["nombre"]} no tiene WhatsApp ni Telegram en su cuenta'
    return (f'{usuario["nombre"]} no ha hablado con el bot en las últimas 24 h y WhatsApp no deja escribirle '
            'hasta que lo haga')


# Se puede cambiar en las pruebas para enviar sin hilos
enviar_en_segundo_plano = True


def _ya_acabado(tipo, elemento):
    return tipo == 'tarea' and elemento.get('status') == 'Terminado'


def al_guardar(antes, despues, tipo='tarea'):
    """Como _al_guardar, con 'frase': lo que se le enseña a quien ha guardado."""
    aviso = _al_guardar(antes, despues, tipo)
    if aviso:
        aviso['frase'] = frase_aviso(aviso)
    return aviso


def _al_guardar(antes, despues, tipo='tarea'):
    """Tras crear (antes=None) o cambiar una tarea o un evento: avisa a su encargado si es otro miembro del
    grupo y acaba de serlo (nuevo, encargado nuevo o que pasa a ese grupo).

    Devuelve None si no hay a quién avisar o, para decírselo a quien lo ha guardado,
    {'nombre', 'urgente', 'avisado', 'canal'} (y 'motivo' si era urgente y el bot no ha podido escribirle).
    """
    if not despues or _ya_acabado(tipo, despues):
        return None
    if antes and _igual(antes.get('persona'), despues.get('persona')) and antes.get('grupo_id') == despues.get('grupo_id'):
        return None
    miembro = encargado_del_grupo(despues)
    autor = db.usuario_actual()
    if miembro is None or (autor and miembro['id'] == autor['id']):
        return None
    usuario = db.obtener_usuario(miembro['id'])
    grupo = db.obtener_grupo(despues['grupo_id'])
    if usuario is None or grupo is None or usuario['estado'] != 'activo':
        return None

    nombre_autor = autor['nombre'] if autor else 'Alguien'
    titulo = _titulo(tipo, despues)
    detalles = _detalles(tipo, despues, date.today())
    db.crear_notificacion(
        usuario['id'], 'asignacion',
        f'{nombre_autor} te ha asignado {"una tarea" if tipo == "tarea" else "un evento"}',
        f'{titulo} · {" · ".join(detalles)} · grupo {grupo["nombre"]}',
        enlace='/tareas' if tipo == 'tarea' else '/calendar')

    resultado = {'nombre': usuario['nombre'], 'urgente': es_urgente(tipo, despues), 'avisado': False, 'canal': ''}
    if not resultado['urgente']:
        return resultado
    por_donde = canal(usuario)
    if por_donde is None:
        log.info('Sin forma de avisar por el bot a %s de algo urgente asignado', usuario['usuario'])
        return {**resultado, 'motivo': motivo_sin_canal(usuario)}
    completo, linea = textos_aviso(despues, nombre_autor, grupo['nombre'], tipo=tipo)
    if enviar_en_segundo_plano:
        threading.Thread(target=_enviar, args=(usuario, por_donde, completo, linea), daemon=True).start()
    else:
        _enviar(usuario, por_donde, completo, linea)
    return {**resultado, 'avisado': True, 'canal': NOMBRE_CANAL[por_donde[0]]}


def frase_aviso(aviso):
    """'👋 Se lo he notificado a Lucía…' para enseñar a quien ha guardado (web y bot)."""
    if not aviso:
        return ''
    if aviso.get('avisado'):
        return f'👋 Se lo he notificado a {aviso["nombre"]} y, como es urgente, también por {aviso["canal"]}.'
    if aviso.get('motivo'):
        return (f'👋 Se lo he notificado a {aviso["nombre"]} en la web, pero no he podido avisarle por el bot: '
                f'{aviso["motivo"]}.')
    return f'👋 Se lo he notificado a {aviso["nombre"]} en la web.'
