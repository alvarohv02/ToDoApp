"""Sincronización en los dos sentidos con un calendario "Mi Notion" de Google Calendar.

- Los eventos de la web/bot y las tareas con fecha límite se copian a Google.
- Lo que se cree, cambie o borre en Google (p. ej. desde el iPhone) en ese calendario vuelve a la web.

El permiso pedido a Google (calendar.app.created) solo da acceso a los calendarios que crea esta app,
nunca al resto del Google Calendar del usuario.

Cada elemento sincronizado tiene un vínculo (tipo, id local, id de Google) con:
  - firma: el contenido local tal y como se sincronizó por última vez -> detecta cambios locales;
  - google_updated: la marca 'updated' de Google -> detecta cambios en Google y descarta los ecos propios.
Si algo cambia en los dos sitios entre dos sincronizaciones, gana la versión de la web.

Cada usuario conecta su propia cuenta de Google desde la web (página Conexiones) y se sincroniza
lo que él ve (lo suyo y lo de sus grupos). Para eso el administrador pega una vez, también en la web,
el ID y el secreto de una app de Google de tipo "Aplicación web". El permiso que tenía el administrador
en el .env (GOOGLE_CLIENT_ID, _SECRET y _REFRESH_TOKEN) sigue valiendo para él.
"""
import base64
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
import os
import re
import threading
import time
from urllib.parse import quote, urlencode

import requests

import cifrado
import db
import eventos

log = logging.getLogger(__name__)

API = 'https://www.googleapis.com/calendar/v3'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
REVOKE_URL = 'https://oauth2.googleapis.com/revoke'
SCOPE = 'https://www.googleapis.com/auth/calendar.app.created'
# Para ver (solo leer) los demás calendarios de la cuenta: cumpleaños de los contactos, el principal, compartidos…
SCOPE_LECTURA = 'https://www.googleapis.com/auth/calendar.readonly'
ZONA = 'Europe/Madrid'
# El iPhone colorea cada evento con el color de su calendario (no admite colores por evento),
# así que hay un calendario por categoría, con el mismo color que en la web.
CALENDARIOS = {
    'Clase': ('Mi Notion · Clases', '#3e7ff0'),
    'Cumpleaños': ('Mi Notion · Cumpleaños', '#d6409f'),
    'Reunión': ('Mi Notion · Reuniones', '#11998e'),
    'Examen': ('Mi Notion · Exámenes', '#e5484d'),
    'Otro': ('Mi Notion · Otros', '#8a90a6'),
    'tarea': ('Mi Notion · Tareas', '#e2930f'),
}
INTERVALO = int(os.getenv('GOOGLE_SYNC_SEGUNDOS', '120'))

# Colores de evento de Google (solo se ven en Google, no en el iPhone): 2 salvia, 5 plátano, 6 mandarina, 8 grafito
COLOR_IMPORTANCIA = {'Alta': '6', 'Media': '5', 'Baja': '2'}
PREFIJO_TAREA, PREFIJO_HECHA = '☑ ', '✅ '

_cerrojo = threading.Lock()
_tokens = {}   # usuario -> {'valor': access token, 'caduca': instante}
_estados = {}  # usuario -> {'ultima', 'error', 'omitidos'}


class GoogleError(Exception):
    def __init__(self, codigo, mensaje):
        super().__init__(f'{codigo}: {mensaje}')
        self.codigo = codigo
        self.mensaje = mensaje


# --- Credenciales: la app de Google (del administrador) y el permiso de cada usuario ----------

def app_web():
    """(client_id, client_secret) de la app de Google para conectar desde la web, o None.

    Es la que el administrador guarda en la página Conexiones (tipo "Aplicación web"). La del .env no
    vale para esto: se creó como app de escritorio (deploy/autorizar_google.py) y Google no la deja
    volver a una web.
    """
    client_id = db.leer_ajuste('google_app_client_id')
    if client_id:
        return client_id, cifrado.descifrar(db.leer_ajuste('google_app_secret', ''))
    return None


def guardar_app_web(client_id, client_secret):
    client_id, client_secret = (client_id or '').strip(), (client_secret or '').strip()
    # Sin expresiones que puedan tardar con textos larguísimos: primero la longitud, luego el final y el resto
    sufijo = '.apps.googleusercontent.com'
    if (len(client_id) > 200 or not client_id.endswith(sufijo)
            or not re.fullmatch(r'[\w.-]+', client_id[:-len(sufijo)])):
        raise db.DatosNoValidos('El ID de cliente acaba en .apps.googleusercontent.com: cópialo entero')
    if len(client_secret) > 100 or not re.fullmatch(r'[\w-]{10,100}', client_secret):
        raise db.DatosNoValidos('El secreto de cliente no parece correcto (suele empezar por GOCSPX-)')
    db.guardar_ajuste('google_app_client_id', client_id)
    db.guardar_ajuste('google_app_secret', cifrado.cifrar(client_secret))


def _secreto_de(client_id):
    app = app_web()
    if app and app[0] == client_id:
        return app[1]
    if client_id == os.getenv('GOOGLE_CLIENT_ID'):
        return os.getenv('GOOGLE_CLIENT_SECRET', '')
    return ''


def _credenciales(usuario_id):
    """(client_id, client_secret, refresh_token) del usuario, o None si no ha conectado Google."""
    fila = db.google_de(usuario_id) if usuario_id else None
    if fila:
        return fila['client_id'], _secreto_de(fila['client_id']), cifrado.descifrar(fila['token_cifrado'])
    # El permiso del .env es del administrador principal (o de quien sea, si aún no hay usuarios)
    del_env = [os.getenv(v) for v in ('GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET', 'GOOGLE_REFRESH_TOKEN')]
    if all(del_env) and (not usuario_id or usuario_id == db.id_admin_principal()):
        return tuple(del_env)
    return None


def configurado(usuario_id=None):
    """Si el usuario actual (o usuario_id) tiene Google Calendar conectado."""
    return _credenciales(usuario_id or db.dueno_google()) is not None


def desde_el_env(usuario_id):
    """Si su permiso es el del .env (no se puede quitar desde la web)."""
    return db.google_de(usuario_id) is None and configurado(usuario_id)


def estado_de(usuario_id=None):
    usuario_id = usuario_id or db.dueno_google()
    return {'ultima': None, 'error': None, 'omitidos': 0, **_estados.get(usuario_id, {}),
            'configurado': configurado(usuario_id)}


def _estado():
    return _estados.setdefault(db.dueno_google(), {'ultima': None, 'error': None, 'omitidos': 0})


# --- Conectar desde la web (OAuth con PKCE) -------------------------------------------------

def url_para_conectar(redirect_uri, estado_oauth, verificador):
    client_id, _ = app_web()
    reto = base64.urlsafe_b64encode(hashlib.sha256(verificador.encode()).digest()).rstrip(b'=').decode()
    return AUTH_URL + '?' + urlencode({
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': f'{SCOPE} {SCOPE_LECTURA}',
        'access_type': 'offline',  # para tener un permiso permanente (refresh token)
        'prompt': 'consent',
        'include_granted_scopes': 'true',
        'code_challenge': reto,
        'code_challenge_method': 'S256',
        'state': estado_oauth,
    })


def terminar_conexion(usuario_id, codigo, redirect_uri, verificador):
    """Cambia el código que devuelve Google por el permiso permanente y lo guarda (cifrado)."""
    client_id, client_secret = app_web()
    r = requests.post(TOKEN_URL, timeout=20, data={
        'client_id': client_id, 'client_secret': client_secret, 'code': codigo,
        'redirect_uri': redirect_uri, 'grant_type': 'authorization_code', 'code_verifier': verificador,
    })
    if not r.ok:
        log.warning('Google no ha dado el permiso: %s', r.text[:300])
        raise GoogleError(r.status_code, 'Google no ha aceptado la conexión. Vuelve a probar.')
    datos = r.json()
    if SCOPE not in datos.get('scope', '').split():
        raise GoogleError(403, 'Hay que marcar la casilla de permiso de Google Calendar. Vuelve a probar.')
    if not datos.get('refresh_token'):
        raise GoogleError(400, 'Google no ha dado un permiso permanente. Vuelve a probar.')
    with _cerrojo:
        # Una cuenta nueva empieza de cero (sus propios calendarios y vínculos); la misma cuenta otra vez (por
        # ejemplo, para dar el permiso de ver los demás calendarios) sigue con lo que tenía, sin duplicar nada
        if not _misma_cuenta(usuario_id, datos['access_token']):
            db.olvidar_google(usuario_id)
        db.guardar_google(usuario_id, client_id, cifrado.cifrar(datos['refresh_token']))
        db.guardar_ajuste(f'google_permisos:{usuario_id}', datos.get('scope', ''))
        _tokens[usuario_id] = {'valor': datos['access_token'], 'caduca': time.time() + datos.get('expires_in', 3600)}
        _estados.pop(usuario_id, None)


def desconectar(usuario_id):
    """Retira el permiso en Google y olvida la sincronización (los calendarios se quedan en Google)."""
    credenciales = _credenciales(usuario_id) if db.google_de(usuario_id) else None
    if credenciales:
        try:
            requests.post(REVOKE_URL, timeout=10, data={'token': credenciales[2]})
        except requests.RequestException as error:
            log.warning('No se pudo retirar el permiso en Google (se olvida igualmente): %s', error)
    with _cerrojo:
        db.olvidar_google(usuario_id)
        _tokens.pop(usuario_id, None)
        _estados.pop(usuario_id, None)


def _misma_cuenta(usuario_id, access_token):
    """Si el permiso nuevo es de la misma cuenta de Google que ya tenía: puede abrir sus calendarios «Mi Notion»."""
    if not db.google_de(usuario_id):
        return False
    cal_id = next((db.leer_ajuste(f'google_cal:{usuario_id}:{clave}') for clave in CALENDARIOS
                   if db.leer_ajuste(f'google_cal:{usuario_id}:{clave}')), None)
    if not cal_id:
        return False
    try:
        r = requests.get(f'{API}/calendars/{quote(cal_id)}', timeout=15,
                         headers={'Authorization': f'Bearer {access_token}'})
    except requests.RequestException:
        return True  # sin poder comprobarlo, mejor no borrar nada
    return r.ok


def puede_leer(usuario_id=None):
    """Si el usuario ha dado permiso para ver sus demás calendarios (las conexiones antiguas no lo tienen)."""
    usuario_id = usuario_id or db.dueno_google()
    return SCOPE_LECTURA in (db.leer_ajuste(f'google_permisos:{usuario_id}') or '').split()


# --- Otros calendarios de la cuenta, solo para verlos -------------------------------------

CUMPLES = 'cumpleanos'  # pseudocalendario: los cumpleaños de los contactos (en el calendario principal)
NOMBRE_CUMPLES = '🎂 Cumpleaños de tus contactos'
# El calendario antiguo de cumpleaños de los contactos; si la cuenta aún lo tiene, se lee ese
_SUFIJO_CONTACTOS = '#contacts@group.v.calendar.google.com'
DIAS_ATRAS, DIAS_ADELANTE = 62, 400
MINUTOS_EXTERNOS = 15  # cada cuánto se vuelven a traer sus eventos
_traidos = {}          # usuario -> instante de la última vez


def calendarios_disponibles():
    """Los calendarios de la cuenta del usuario actual que puede elegir ver: [{cal_id, nombre, color}].

    Sin los «Mi Notion · …» (esos ya se sincronizan) y con los cumpleaños de los contactos el primero.
    """
    propios = {db.leer_ajuste(f'google_cal:{db.dueno_google()}:{clave}') for clave in CALENDARIOS}
    lista, pagina = [], None
    while True:
        respuesta = _peticion('GET', '/users/me/calendarList', params={'maxResults': 250, 'pageToken': pagina}
                              if pagina else {'maxResults': 250})
        for cal in respuesta.get('items', []):
            if cal['id'] in propios or cal['id'].endswith(_SUFIJO_CONTACTOS):
                continue
            nombre = 'Calendario principal' if cal.get('primary') else (cal.get('summaryOverride') or cal.get('summary') or cal['id'])
            lista.append({'cal_id': cal['id'], 'nombre': nombre, 'color': cal.get('backgroundColor', ''),
                          'principal': bool(cal.get('primary'))})
        pagina = respuesta.get('nextPageToken')
        if not pagina:
            break
    lista.sort(key=lambda c: (not c['principal'], c['nombre'].lower()))
    return [{'cal_id': CUMPLES, 'nombre': NOMBRE_CUMPLES, 'color': '#d6409f', 'principal': False}] + lista


def elegir_calendarios(ids):
    """Guarda qué calendarios quiere ver el usuario actual (de los disponibles) y los trae ya."""
    disponibles = {c['cal_id']: c for c in calendarios_disponibles()}
    elegidos = [disponibles[i] for i in ids if i in disponibles]
    db.elegir_externos(db.dueno_google(), elegidos)
    _traidos.pop(db.dueno_google(), None)
    traer_externos()
    return elegidos


def _leer_externo(item, cumple):
    """Evento de Google -> lo que se guarda para verlo, o None si está cancelado."""
    if item.get('status') == 'cancelled' or 'start' not in item:
        return None
    fecha, hora_inicio = _local(item['start'])
    fecha_fin, hora_fin = _local(item.get('end', item['start']))
    if not hora_inicio:
        # Todo el día: en Google el final es el día siguiente al último
        ultimo = date.fromisoformat(fecha_fin) - timedelta(days=1) if fecha_fin else date.fromisoformat(fecha)
        fecha_fin, hora_fin = (ultimo.isoformat() if ultimo > date.fromisoformat(fecha) else ''), ''
    elif fecha_fin == fecha:
        fecha_fin = ''
    return {'uid': item.get('id', ''), 'titulo': (item.get('summary') or '(sin título)').strip()[:200],
            'fecha': fecha, 'fecha_fin': fecha_fin, 'hora_inicio': hora_inicio, 'hora_fin': hora_fin,
            'enlace': item.get('htmlLink', ''), 'cumple': cumple}


def _eventos_de(cal_id, sin_cumples):
    """Los eventos de un calendario (o de los cumpleaños) en la ventana que se guarda, ya expandidos."""
    hoy = date.today()
    params = {'singleEvents': 'true', 'orderBy': 'startTime', 'maxResults': 2500,
              'timeMin': f'{hoy - timedelta(days=DIAS_ATRAS)}T00:00:00Z',
              'timeMax': f'{hoy + timedelta(days=DIAS_ADELANTE)}T00:00:00Z'}
    cumple = cal_id == CUMPLES
    if cumple:
        # Si la cuenta aún tiene el calendario antiguo de cumpleaños, ese; si no, los del principal
        antiguo = next((c['id'] for c in _peticion('GET', '/users/me/calendarList').get('items', [])
                        if c['id'].endswith(_SUFIJO_CONTACTOS)), None)
        ruta = antiguo or 'primary'
        if not antiguo:
            params['eventTypes'] = 'birthday'
    else:
        ruta = cal_id
    lista, pagina = [], None
    while True:
        respuesta = _peticion('GET', f'/calendars/{quote(ruta)}/events',
                              params={**params, **({'pageToken': pagina} if pagina else {})})
        for item in respuesta.get('items', []):
            if sin_cumples and not cumple and item.get('eventType') == 'birthday':
                continue  # ya salen con los cumpleaños: no repetirlos
            leido = _leer_externo(item, cumple)
            if leido:
                lista.append(leido)
        pagina = respuesta.get('nextPageToken')
        if not pagina:
            return lista


def traer_externos(forzar=False):
    """Trae los eventos de los otros calendarios que ve el usuario actual (como mucho cada MINUTOS_EXTERNOS)."""
    usuario_id = db.dueno_google()
    elegidos = db.externos_elegidos(usuario_id)
    if not elegidos or not puede_leer(usuario_id):
        return
    if not forzar and time.time() - _traidos.get(usuario_id, 0) < MINUTOS_EXTERNOS * 60:
        return
    sin_cumples = any(c['cal_id'] == CUMPLES for c in elegidos)
    for cal in elegidos:
        try:
            db.guardar_eventos_externos(usuario_id, cal['cal_id'], _eventos_de(cal['cal_id'], sin_cumples))
        except GoogleError as error:
            # Un calendario que ya no existe o se ha dejado de compartir: los demás siguen
            log.warning('No se pudo leer el calendario de Google «%s»: %s', cal['nombre'], error)
    _traidos[usuario_id] = time.time()


# --- Peticiones a Google ---------------------------------------------------------------

def _access_token():
    usuario_id = db.dueno_google()
    token = _tokens.get(usuario_id, {})
    if token.get('valor') and time.time() < token['caduca'] - 60:
        return token['valor']
    credenciales = _credenciales(usuario_id)
    if credenciales is None:
        raise GoogleError(0, 'Google Calendar no está conectado')
    client_id, client_secret, refresh_token = credenciales
    r = requests.post(TOKEN_URL, timeout=20, data={
        'client_id': client_id,
        'client_secret': client_secret,
        'refresh_token': refresh_token,
        'grant_type': 'refresh_token',
    })
    if not r.ok:
        if 'invalid_grant' in r.text:
            raise GoogleError(401, 'Google ha retirado el permiso (o ha caducado): vuelve a conectar Google Calendar '
                                   'en Conexiones')
        raise GoogleError(r.status_code, f'No se pudo renovar el acceso a Google: {r.text[:200]}')
    datos = r.json()
    _tokens[usuario_id] = {'valor': datos['access_token'], 'caduca': time.time() + datos.get('expires_in', 3600)}
    return datos['access_token']


def _peticion(metodo, ruta, **kwargs):
    r = requests.request(metodo, API + ruta, timeout=30,
                         headers={'Authorization': f'Bearer {_access_token()}'}, **kwargs)
    if r.status_code == 204 or (metodo == 'DELETE' and r.ok):
        return None
    if not r.ok:
        try:
            mensaje = r.json().get('error', {}).get('message', r.text)
        except ValueError:
            mensaje = r.text
        raise GoogleError(r.status_code, mensaje[:300])
    return r.json()


def _colorear(cal_id, color):
    """Pone el color del calendario (el que usa el iPhone). Si Google no lo permite, se sigue sin color."""
    try:
        _peticion('PATCH', f'/users/me/calendarList/{quote(cal_id)}', params={'colorRgbFormat': 'true'},
                  json={'backgroundColor': color, 'foregroundColor': '#ffffff', 'selected': True})
    except GoogleError as error:
        log.warning('No se pudo poner el color al calendario: %s', error)


def _calendarios():
    """{categoría: id del calendario de Google}. Crea los que falten; el antiguo "Mi Notion" pasa a ser "Otros"."""
    ids = {}
    usuario_id = db.dueno_google()
    for clave, (nombre, color) in CALENDARIOS.items():
        ajuste = f'google_cal:{usuario_id}:{clave}'
        cal_id = db.leer_ajuste(ajuste)
        if not cal_id and clave == 'Otro' and desde_el_env(usuario_id):
            cal_id = os.getenv('GOOGLE_CALENDAR_ID') or db.leer_ajuste('google_calendar_id')  # calendario antiguo
            if cal_id:
                try:
                    _peticion('PATCH', f'/calendars/{quote(cal_id)}', json={'summary': nombre})
                except GoogleError as error:
                    log.warning('No se pudo renombrar el calendario antiguo (sigue funcionando igual): %s', error)
                db.guardar_ajuste(ajuste, cal_id)
                _colorear(cal_id, color)
        if not cal_id:
            creado = _peticion('POST', '/calendars', json={'summary': nombre, 'timeZone': ZONA,
                                                           'description': 'Sincronizado con Mi Notion'})
            cal_id = creado['id']
            db.guardar_ajuste(ajuste, cal_id)
            _colorear(cal_id, color)
            log.info('Creado el calendario de Google "%s"', nombre)
        ids[clave] = cal_id
    return ids


def _clave(tipo, elemento):
    """Calendario en el que debe estar un elemento de la app."""
    if tipo == 'tarea':
        return 'tarea'
    return elemento['categoria'] if elemento['categoria'] in CALENDARIOS else 'Otro'


# --- De la app a Google ------------------------------------------------------------------

def _firma(datos):
    return hashlib.sha1(json.dumps(datos, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def firma_evento(evento):
    # Sin fecha de fin (un evento de un solo día) la firma es la de antes: así no se vuelven a subir todos
    campos = {k: evento[k] for k in db.CAMPOS_EVENTO if k != 'fecha_fin' or evento.get('fecha_fin')}
    return _firma({**campos, 'excepciones': sorted(db.excepciones_de(evento['id']))})


def firma_tarea(tarea):
    return _firma({k: tarea[k] for k in ('nombre', 'importancia', 'fecha_limite', 'hora_limite', 'status', 'persona')})


def _sumar_minutos(fecha, hora, minutos):
    momento = datetime.fromisoformat(f'{fecha}T{hora}') + timedelta(minutes=minutos)
    return min(momento, datetime.fromisoformat(f'{fecha}T23:59'))


def _inicio_fin(fecha, hora_inicio, hora_fin, minutos_por_defecto, fecha_fin=''):
    if not hora_inicio:
        # En Google el final de un evento de todo el día es el día siguiente al último
        siguiente = (date.fromisoformat(fecha_fin or fecha) + timedelta(days=1)).isoformat()
        return {'date': fecha}, {'date': siguiente}
    fin = f'{fecha_fin or fecha}T{hora_fin}:00' if hora_fin else \
        _sumar_minutos(fecha, hora_inicio, minutos_por_defecto).strftime('%Y-%m-%dT%H:%M:00')
    return {'dateTime': f'{fecha}T{hora_inicio}:00', 'timeZone': ZONA}, {'dateTime': fin, 'timeZone': ZONA}


def _fechas_con_instancia_propia(google_id):
    """Días de una serie que en Google tienen una repetición modificada aparte (no se deben excluir)."""
    dias = set()
    for v in db.vinculos('evento'):
        if v['google_id'].startswith(google_id + '_'):
            sufijo = v['google_id'][len(google_id) + 1:]
            if re.match(r'\d{8}', sufijo):
                dias.add(f'{sufijo[:4]}-{sufijo[4:6]}-{sufijo[6:8]}')
    return dias


def cuerpo_evento(evento, google_id=None):
    inicio, fin = _inicio_fin(evento['fecha'], evento['hora_inicio'], evento['hora_fin'], 60, evento.get('fecha_fin', ''))
    cuerpo = {
        'summary': evento['titulo'],
        'description': f'{eventos.EMOJI_CATEGORIA.get(evento["categoria"], "📌")} {evento["categoria"]} · creado en Mi Notion',
        'start': inicio,
        'end': fin,
        'extendedProperties': {'private': {'miNotion': 'evento', 'categoria': evento['categoria']}},
        'recurrence': [],
    }
    if evento['repeticion'] in eventos.CON_FIN:
        regla = 'RRULE:FREQ=' + {'diaria': 'DAILY', 'semanal': 'WEEKLY', 'quincenal': 'WEEKLY;INTERVAL=2',
                                 'mensual': 'MONTHLY'}[evento['repeticion']]
        dia = date.fromisoformat(evento['fecha']).day
        if evento['repeticion'] == 'mensual' and dia > 28:
            # "El 31 de cada mes": en los meses más cortos, su último día (como en la app)
            regla += f';BYMONTHDAY={",".join(str(d) for d in range(28, dia + 1))};BYSETPOS=-1'
        if evento['hasta']:
            hasta = date.fromisoformat(evento['hasta'])
            regla += f';UNTIL={hasta:%Y%m%d}' if not evento['hora_inicio'] else f';UNTIL={hasta:%Y%m%d}T235959Z'
        cuerpo['recurrence'].append(regla)
    elif evento['repeticion'] == 'anual':
        cuerpo['recurrence'].append('RRULE:FREQ=YEARLY')
    if evento['repeticion']:
        excluir = sorted(db.excepciones_de(evento['id']) - (_fechas_con_instancia_propia(google_id) if google_id else set()))
        if excluir:
            if evento['hora_inicio']:
                hora = evento['hora_inicio'].replace(':', '')
                cuerpo['recurrence'].append(f'EXDATE;TZID={ZONA}:' + ','.join(f'{d.replace("-", "")}T{hora}00' for d in excluir))
            else:
                cuerpo['recurrence'].append('EXDATE;VALUE=DATE:' + ','.join(d.replace('-', '') for d in excluir))
    return cuerpo


def cuerpo_tarea(tarea):
    inicio, fin = _inicio_fin(tarea['fecha_limite'], tarea['hora_limite'], '', 30)
    hecha = tarea['status'] == 'Terminado'
    detalles = [f'Tarea · importancia {tarea["importancia"].lower()} · {tarea["status"]}']
    if not db.es_persona_por_defecto(tarea['persona']):
        detalles.append(f'Encargado: {tarea["persona"]}')
    return {
        'summary': (PREFIJO_HECHA if hecha else PREFIJO_TAREA) + tarea['nombre'],
        'description': '\n'.join(detalles) + '\nCreada en Mi Notion',
        'start': inicio,
        'end': fin,
        'colorId': '8' if hecha else COLOR_IMPORTANCIA.get(tarea['importancia'], '5'),
        'extendedProperties': {'private': {'miNotion': 'tarea'}},
        'transparency': 'transparent',  # una tarea no ocupa ese hueco del día
    }


# --- De Google a la app ------------------------------------------------------------------

def _local(valor):
    """Fecha/hora de Google -> (fecha 'AAAA-MM-DD', hora 'HH:MM' o '')."""
    if 'date' in valor:
        return valor['date'], ''
    momento = datetime.fromisoformat(valor['dateTime'].replace('Z', '+00:00'))
    try:
        from zoneinfo import ZoneInfo
        momento = momento.astimezone(ZoneInfo(ZONA))
    except Exception:
        momento = momento.astimezone()
    return momento.date().isoformat(), momento.strftime('%H:%M')


def _regla_simple(frecuencia, reglas, fecha):
    """True si la regla es la que usa la app: un solo día de la semana, o el mismo día de cada mes."""
    if frecuencia in ('WEEKLY', 'BIWEEKLY'):
        return len(reglas.get('BYDAY', 'X').split(',')) == 1
    if frecuencia == 'MONTHLY':
        dia = date.fromisoformat(fecha).day
        por_dia = reglas.get('BYMONTHDAY')
        if 'BYDAY' in reglas:
            return False  # "el primer lunes de cada mes"
        if por_dia is None or por_dia == str(dia):
            return True
        return reglas.get('BYSETPOS') == '-1' and por_dia == ','.join(str(d) for d in range(28, dia + 1))
    return 'BYDAY' not in reglas


def leer_evento_google(item, categoria_calendario=None):
    """Evento de Google -> datos de un evento de la app. Devuelve (datos, excepciones) o (None, None) si no se admite."""
    fecha, hora_inicio = _local(item['start'])
    fecha_fin, hora_fin = _local(item['end'])
    if not hora_inicio:
        # Todo el día: en Google el final es el día siguiente al último
        ultimo = date.fromisoformat(fecha_fin) - timedelta(days=1) if fecha_fin else date.fromisoformat(fecha)
        fecha_fin, hora_fin = (ultimo.isoformat() if ultimo > date.fromisoformat(fecha) else ''), ''
    elif fecha_fin == fecha:
        fecha_fin = ''
    datos = {'titulo': (item.get('summary') or '(sin título)').strip(), 'fecha': fecha, 'hora_inicio': hora_inicio,
             'hora_fin': hora_fin, 'repeticion': '', 'hasta': '', 'fecha_fin': fecha_fin}
    excepciones = set()
    for linea in item.get('recurrence', []):
        if linea.startswith('RRULE:'):
            reglas = dict(p.split('=', 1) for p in linea[6:].split(';') if '=' in p)
            frecuencia = reglas.get('FREQ')
            intervalo = int(reglas.get('INTERVAL', '1'))
            cada_uno = intervalo == 1
            if frecuencia == 'WEEKLY' and intervalo == 2 and _regla_simple(frecuencia, reglas, fecha):
                frecuencia = 'BIWEEKLY'  # cada 2 semanas
            if frecuencia in ('DAILY', 'WEEKLY', 'BIWEEKLY', 'MONTHLY') and (cada_uno or frecuencia == 'BIWEEKLY') \
                    and _regla_simple(frecuencia, reglas, fecha):
                datos['repeticion'] = {'DAILY': 'diaria', 'WEEKLY': 'semanal', 'BIWEEKLY': 'quincenal',
                                       'MONTHLY': 'mensual'}[frecuencia]
                if 'UNTIL' in reglas:
                    u = reglas['UNTIL']
                    datos['hasta'] = f'{u[:4]}-{u[4:6]}-{u[6:8]}'
                elif 'COUNT' in reglas:
                    veces, inicio = int(reglas['COUNT']) - 1, date.fromisoformat(fecha)
                    ultimo = {'DAILY': lambda: inicio + timedelta(days=veces),
                              'WEEKLY': lambda: inicio + timedelta(weeks=veces),
                              'BIWEEKLY': lambda: inicio + timedelta(weeks=2 * veces),
                              'MONTHLY': lambda: eventos.sumar_meses(inicio, veces)}[frecuencia]()
                    datos['hasta'] = ultimo.isoformat()
            elif frecuencia == 'YEARLY' and cada_uno and 'COUNT' not in reglas:
                datos['repeticion'] = 'anual'
            else:
                return None, None  # repetición que la app no sabe representar (varios días de la semana, cada 3 semanas...)
        elif linea.startswith('EXDATE'):
            for valor in linea.split(':', 1)[1].split(','):
                excepciones.add(f'{valor[:4]}-{valor[4:6]}-{valor[6:8]}')
    categoria = categoria_calendario or item.get('extendedProperties', {}).get('private', {}).get('categoria')
    if categoria not in eventos.CATEGORIAS:
        import reglas  # se importa aquí para no cargar el motor de reglas si no hace falta
        normal = reglas.normalizar(datos['titulo'])
        categoria = next((c for patron, c in reglas.CATEGORIA_EVENTO if patron.search(normal)), 'Otro')
    datos['categoria'] = categoria
    return datos, excepciones


def _es_tarea(item):
    return item.get('extendedProperties', {}).get('private', {}).get('miNotion') == 'tarea'


def _aplicar_cambio(item, clave):
    """Lleva a la app un cambio que viene del calendario de Google `clave` (categoría o 'tarea')."""
    vinculo = db.vinculo_por_google(item['id'])
    if vinculo and vinculo['google_updated'] == item.get('updated') and vinculo['cal'] == clave:
        return  # es el eco de un cambio que hicimos nosotros
    categoria = clave if clave in eventos.CATEGORIAS else None

    # Repetición concreta de una serie (borrada o modificada en el móvil)
    if item.get('recurringEventId'):
        maestro = db.vinculo_por_google(item['recurringEventId'])
        dia, _ = _local(item['originalStartTime'])
        if maestro and maestro['tipo'] == 'evento':
            evento = db.obtener_evento(int(maestro['local_id']))
            if evento:
                db.anadir_excepcion(evento['id'], date.fromisoformat(dia))
                db.guardar_vinculo('evento', evento['id'], maestro['google_id'], firma_evento(evento), maestro['google_updated'])
        if item.get('status') == 'cancelled':
            if vinculo:
                db.borrar_evento(int(vinculo['local_id']))
                db.borrar_vinculo('evento', vinculo['local_id'])
            return
        datos, _ = leer_evento_google({**item, 'recurrence': []}, categoria)
        datos = eventos.validar(datos)
        if vinculo:
            evento_id = db.guardar_evento(datos, int(vinculo['local_id']))
        else:
            evento_id = db.guardar_evento(datos)
        db.guardar_vinculo('evento', evento_id, item['id'], firma_evento(db.obtener_evento(evento_id)),
                           item.get('updated', ''), clave)
        return

    if item.get('status') == 'cancelled':
        # Si se movió a otro calendario, en este aparece como borrado: no es un borrado de verdad
        if not vinculo or vinculo['cal'] != clave:
            return
        if vinculo['tipo'] == 'evento':
            db.borrar_evento(int(vinculo['local_id']))
        else:
            # Quitarla del calendario de Google = quitarle la fecha límite (la tarea sigue existiendo)
            tarea = db.fetch_task(vinculo['local_id'])
            if tarea:
                db.update_task(tarea['id'], {'fecha_limite': '', 'hora_limite': ''})
        db.borrar_vinculo(vinculo['tipo'], vinculo['local_id'])
        return

    if (vinculo and vinculo['tipo'] == 'tarea') or (not vinculo and (clave == 'tarea' or _es_tarea(item))):
        fecha, hora = _local(item['start'])
        nombre = re.sub(r'^(?:☑|✅)\s*', '', item.get('summary') or '').strip()
        if not vinculo:
            # Creada en el móvil dentro de "Mi Notion · Tareas": es una tarea nueva
            if not nombre:
                return
            tarea = herramientas_crear(nombre, fecha, hora)
        else:
            tarea = db.fetch_task(vinculo['local_id'])
            if tarea is None or firma_tarea(tarea) != vinculo['firma']:
                return  # ya no existe, o también cambió en la web: gana la web (se subirá después)
            tarea = db.update_task(tarea['id'], {'nombre': nombre or tarea['nombre'], 'fecha_limite': fecha, 'hora_limite': hora})
        db.guardar_vinculo('tarea', tarea['id'], item['id'], firma_tarea(tarea), item.get('updated', ''), clave)
        return

    datos, excepciones = leer_evento_google(item, categoria)
    if datos is None:
        _estado()['omitidos'] += 1
        log.info('Evento de Google con una repetición no compatible, se omite: %s', item.get('summary'))
        return
    datos = eventos.validar(datos)
    if vinculo:
        evento = db.obtener_evento(int(vinculo['local_id']))
        if evento and firma_evento(evento) != vinculo['firma']:
            return  # también cambió en la web: gana la web
        evento_id = db.guardar_evento(datos, int(vinculo['local_id'])) if evento else db.guardar_evento(datos)
    else:
        evento_id = db.guardar_evento(datos)
    db.fijar_excepciones(evento_id, excepciones)
    db.guardar_vinculo('evento', evento_id, item['id'], firma_evento(db.obtener_evento(evento_id)),
                       item.get('updated', ''), clave)


def herramientas_crear(nombre, fecha, hora):
    import herramientas  # se importa aquí para no crear un ciclo de importaciones
    return herramientas.crear_tarea(nombre, 'Media', fecha, '', hora_limite=hora)


def _traer_cambios(cal_id, clave):
    """Pide a Google lo que ha cambiado en un calendario desde la última vez (todo, la primera vez)."""
    ajuste = f'google_sync_token:{db.dueno_google()}:{clave}'
    token = db.leer_ajuste(ajuste)
    # Sin filtros de fecha: Google solo da el punto de sincronización (nextSyncToken) en listados completos.
    # El calendario es solo de esta app, así que nunca es muy grande.
    params = {'showDeleted': 'true', 'maxResults': 250}
    if token:
        params['syncToken'] = token
    cambios = []
    while True:
        try:
            pagina = _peticion('GET', f'/calendars/{quote(cal_id)}/events', params=params)
        except GoogleError as error:
            if error.codigo == 410 and token:  # el punto de sincronización caducó: se empieza de nuevo
                db.guardar_ajuste(ajuste, None)
                return _traer_cambios(cal_id, clave)
            raise
        cambios.extend(pagina.get('items', []))
        if pagina.get('nextPageToken'):
            params['pageToken'] = pagina['nextPageToken']
            continue
        # Primero las series y después sus repeticiones sueltas
        cambios.sort(key=lambda i: bool(i.get('recurringEventId')))
        return cambios, pagina.get('nextSyncToken')


# --- Subir los cambios de la app ---------------------------------------------------------

def _subir(ids, clave, tipo, local_id, cuerpo, firma, vinculo):
    destino = ids[clave]
    if vinculo:
        origen = ids.get(vinculo['cal'], destino)
        google_id = vinculo['google_id']
        if '_' in google_id:
            destino, clave = origen, vinculo['cal']  # una repetición suelta se queda con su serie
        try:
            resultado = _peticion('PUT', f'/calendars/{quote(destino)}/events/{quote(google_id)}', json=cuerpo)
        except GoogleError as error:
            if error.codigo not in (404, 410):
                raise
            resultado = _peticion('POST', f'/calendars/{quote(destino)}/events', json=cuerpo)  # lo borraron en Google
    else:
        resultado = _peticion('POST', f'/calendars/{quote(destino)}/events', json=cuerpo)
    db.guardar_vinculo(tipo, local_id, resultado['id'], firma, resultado.get('updated', ''), clave)


def _borrar_en_google(ids, vinculo):
    cal_id = ids.get(vinculo['cal'], ids['Otro'])
    try:
        _peticion('DELETE', f'/calendars/{quote(cal_id)}/events/{quote(vinculo["google_id"])}')
    except GoogleError as error:
        if error.codigo not in (404, 410):
            raise
    db.borrar_vinculo(vinculo['tipo'], vinculo['local_id'])


def _subir_cambios(ids):
    por_clave = {(v['tipo'], v['local_id']): v for v in db.vinculos()}

    locales = {}
    for evento in db.listar_eventos():
        locales[('evento', str(evento['id']))] = ('evento', evento)
    for tarea in db.fetch_all_tasks():
        if tarea['fecha_limite']:
            locales[('tarea', str(tarea['id']))] = ('tarea', tarea)

    for clave, (tipo, elemento) in locales.items():
        vinculo = por_clave.get(clave)
        firma = firma_evento(elemento) if tipo == 'evento' else firma_tarea(elemento)
        clave_cal = _clave(tipo, elemento)
        en_su_sitio = vinculo and (vinculo['cal'] == clave_cal or '_' in vinculo['google_id'])
        if vinculo and vinculo['firma'] == firma and en_su_sitio:
            continue
        if vinculo and not en_su_sitio:
            # Cambió de calendario. Con el permiso limitado Google no deja "mover" eventos, así que se borra
            # del calendario antiguo y se crea en el nuevo. Las repeticiones modificadas sueltas de la serie
            # se desvinculan para subirse como eventos propios (si no, se perderían al borrar la serie).
            for suelta in db.vinculos('evento'):
                if suelta['google_id'].startswith(vinculo['google_id'] + '_'):
                    db.borrar_vinculo('evento', suelta['local_id'])
            _borrar_en_google(ids, vinculo)
            vinculo = None
        cuerpo = cuerpo_evento(elemento, vinculo and vinculo['google_id']) if tipo == 'evento' else cuerpo_tarea(elemento)
        if vinculo and tipo == 'evento' and '_' in vinculo['google_id'] and elemento['repeticion'] == '':
            cuerpo.pop('recurrence', None)  # repetición suelta de una serie de Google: no lleva reglas propias
        _subir(ids, clave_cal, tipo, elemento['id'], cuerpo, firma, vinculo)

    # Lo que ya no existe en la app (o la tarea perdió su fecha) se borra de Google
    for clave, vinculo in por_clave.items():
        if clave not in locales:
            _borrar_en_google(ids, vinculo)


# --- Ciclo de sincronización -----------------------------------------------------------

def sincronizar(usuario=None):
    """Una vuelta completa del usuario actual (o de `usuario`): primero se traen los cambios de Google y
    luego se suben los de la app. Se sincroniza lo que ve ese usuario: lo suyo y lo de sus grupos."""
    marca = db.usar_usuario(usuario) if usuario else None
    try:
        if not configurado():
            raise GoogleError(0, 'Google Calendar no está conectado')
        return _sincronizar()
    finally:
        if marca is not None:
            db.soltar_usuario(marca)


def _a_sincronizar():
    """Usuarios activos con Google conectado (con el permiso del .env, el administrador principal).

    Sin usuarios creados todavía, [None]: se sincroniza como antes, con el del .env.
    """
    if not db.hay_usuarios():
        return [None] if configurado(0) else []
    ids = set(db.usuarios_con_google())
    admin = db.id_admin_principal()
    if admin and configurado(admin):
        ids.add(admin)
    usuarios = [db.obtener_usuario(i) for i in sorted(ids)]
    return [u for u in usuarios if u and u['estado'] == 'activo']


def sincronizar_todos():
    for usuario in _a_sincronizar():
        try:
            sincronizar(usuario)
        except Exception:
            pass  # ya está en su estado y en el log


def _sincronizar():
    estado = _estado()
    with _cerrojo:
        estado['omitidos'] = 0
        try:
            ids = _calendarios()
            cambios, tokens = [], {}
            for clave, cal_id in ids.items():
                items, tokens[clave] = _traer_cambios(cal_id, clave)
                cambios.extend((clave, item) for item in items)
            # Lo borrado al final: un evento movido de calendario aparece borrado en uno y nuevo en otro
            cambios.sort(key=lambda par: par[1].get('status') == 'cancelled')
            for clave, item in cambios:
                try:
                    _aplicar_cambio(item, clave)
                except (ValueError, KeyError) as error:
                    _estado()['omitidos'] += 1
                    log.warning('No se pudo aplicar un cambio de Google (%s): %s', item.get('summary'), error)
            _subir_cambios(ids)
            # Los puntos de sincronización se guardan al final: si algo falla, la próxima vuelta lo reintenta
            for clave, token in tokens.items():
                if token:
                    db.guardar_ajuste(f'google_sync_token:{db.dueno_google()}:{clave}', token)
            estado.update(ultima=datetime.now().isoformat(timespec='seconds'), error=None)
            # Los otros calendarios que ve (cumpleaños…): si fallan, la sincronización sigue valiendo
            try:
                traer_externos()
            except (GoogleError, requests.RequestException) as error:
                log.warning('No se pudieron traer los otros calendarios de Google: %s', error)
        except (GoogleError, requests.RequestException) as error:
            estado['error'] = error.mensaje if isinstance(error, GoogleError) else 'No se pudo conectar con Google'
            log.warning('Error sincronizando con Google Calendar: %s', error)
            raise
    return dict(estado)


def _bucle():
    log.info('Sincronización con Google Calendar cada %d s', INTERVALO)
    while True:
        sincronizar_todos()
        time.sleep(INTERVALO)


def arrancar_en_segundo_plano():
    # Siempre: aunque ahora nadie lo tenga, cualquiera puede conectar su Google desde la web
    threading.Thread(target=_bucle, name='google-calendar', daemon=True).start()
