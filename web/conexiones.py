"""Página Conexiones: cada usuario conecta él solo su Telegram, su Google Calendar y sus correos, con
las instrucciones paso a paso en la propia página y sin tocar el servidor.

- Telegram: un botón abre el bot con un código de un solo uso (t.me/bot?start=CÓDIGO); al pulsar
  «Iniciar», el bot vincula ese Telegram a la cuenta. Así se sabe seguro que el Telegram es suyo.
- Google Calendar: inicio de sesión con Google (OAuth con PKCE) y sincronización de lo que ve el usuario.
  El administrador pega una vez aquí el ID y el secreto de la app de Google.
- Correo: dirección y contraseña de aplicación (se comprueba antes de guardarla y se guarda cifrada).
"""
from datetime import datetime, timedelta
import logging
import secrets
import threading

from flask import Blueprint, g, jsonify, redirect, render_template, request, session, url_for
import requests

import cifrado
import correo
import db
import google_cal
import sesiones
import telegram_bot
import usuarios

log = logging.getLogger(__name__)
conexiones_bp = Blueprint('conexiones', __name__)

MINUTOS_CODIGO = 10
LETRAS_CODIGO = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'  # sin 0/O ni 1/I, por si hay que escribirlo a mano


def hash_codigo(codigo):
    """Lo que se guarda del código: su huella con la clave del servidor (ver cifrado.huella)."""
    return cifrado.huella(codigo.strip().upper(), 'codigo-telegram')


def _redirect_google():
    """Dirección a la que vuelve Google tras dar permiso (hay que darla de alta en la app de Google)."""
    return f'{sesiones._url_publica()}{url_for("conexiones.google_volver")}'


def _telegram_de(usuario):
    return next((c[3:] for c in usuarios.chats_de(usuario) if c.startswith('tg:')), '')


def _pagina(mensaje=None, error=None, codigo=None, estado_http=200):
    usuario = g.usuario
    bot = telegram_bot.nombre_del_bot()
    google = google_cal.estado_de(usuario['id'])
    app_google = google_cal.app_web()
    return render_template(
        'conectar.html', mensaje=mensaje, error=error,
        telegram=_telegram_de(usuario), bot=bot, codigo=codigo, minutos_codigo=MINUTOS_CODIGO,
        enlace_telegram=f'https://t.me/{bot}?start={codigo}' if bot and codigo else '',
        google=google, google_env=google_cal.desde_el_env(usuario['id']), google_disponible=bool(app_google),
        google_lee=google_cal.puede_leer(usuario['id']),
        app_google_id=app_google[0] if app_google else '', redirect_google=_redirect_google(),
        correos=correo.resumen_cuentas(), max_correos=correo.MAX_CUENTAS,
    ), estado_http


@conexiones_bp.route('/conectar', methods=['GET', 'POST'])
def conectar():
    if request.method == 'GET':
        aviso = {'google_ok': 'Google Calendar conectado. Tus eventos y tareas con fecha se están copiando a tu '
                              'Google Calendar: en unos minutos los verás en el móvil.',
                 'telegram_ok': '¡Telegram conectado! Ya puedes escribirle al bot.'}.get(request.args.get('hecho'))
        return _pagina(mensaje=aviso)

    usuario = g.usuario
    accion = request.form.get('accion')
    try:
        if accion == 'telegram_codigo':
            codigo = ''.join(secrets.choice(LETRAS_CODIGO) for _ in range(8))
            db.crear_codigo_telegram(usuario['id'], hash_codigo(codigo), datetime.now() + timedelta(minutes=MINUTOS_CODIGO))
            return _pagina(codigo=codigo)
        if accion == 'telegram_quitar':
            db.fijar_chats(usuario['id'], [c for c in usuario['chats'] if not c.startswith('tg:')])
            g.usuario = db.obtener_usuario(usuario['id'])
            return _pagina(mensaje='Telegram desconectado: el bot ya no te contestará ni te avisará por ahí.')
        if accion == 'correo_anadir':
            cuenta = correo.anadir_cuenta(usuario['id'], request.form.get('direccion'), request.form.get('clave'),
                                          request.form.get('servidor'), request.form.get('nombre'))
            return _pagina(mensaje=f'Correo {cuenta["usuario"]} conectado. En un momento verás aquí y en Correos '
                                   'cuántos tienes sin leer.')
        if accion == 'correo_quitar':
            if not correo.borrar_cuenta(usuario['id'], request.form.get('cuenta', '')):
                raise db.DatosNoValidos('Esa cuenta no existe o no se puede quitar desde aquí')
            return _pagina(mensaje='Cuenta de correo quitada. Su contraseña de aplicación ya no se guarda aquí; si '
                                   'quieres, bórrala también en tu correo.')
        if accion == 'google_quitar':
            if google_cal.desde_el_env(usuario['id']):
                raise db.DatosNoValidos('Esta conexión está configurada en el servidor (.env): se quita desde allí')
            google_cal.desconectar(usuario['id'])
            return _pagina(mensaje='Google Calendar desconectado. Los calendarios «Mi Notion» se quedan en tu Google '
                                   'Calendar: bórralos allí si ya no los quieres.')
        if accion == 'google_app' and usuario['es_admin']:
            google_cal.guardar_app_web(request.form.get('client_id'), request.form.get('client_secret'))
            return _pagina(mensaje='App de Google guardada. Ya podéis conectar vuestro Google Calendar (pruébalo tú '
                                   'primero).')
    except db.DatosNoValidos as error:
        return _pagina(error=error.mensaje, estado_http=400)
    return _pagina(error='Acción no válida', estado_http=400)


@conexiones_bp.route('/api/conectar/telegram')
def telegram_estado():
    """Para que la página note sola que ya se ha conectado Telegram (tras pulsar «Iniciar» en el bot)."""
    return jsonify({'conectado': bool(_telegram_de(db.obtener_usuario(g.usuario['id'])))})


@conexiones_bp.route('/api/google/calendarios', methods=['GET', 'POST'])
def google_calendarios():
    """GET: los otros calendarios de su cuenta de Google y cuáles ve. POST {ids: [...]}: elige cuáles ver."""
    if not google_cal.configurado():
        return jsonify({'error': 'Primero conecta Google Calendar'}), 400
    if not google_cal.puede_leer():
        return jsonify({'puede_leer': False, 'disponibles': [], 'elegidos': []})
    try:
        if request.method == 'POST':
            ids = (request.get_json(silent=True) or {}).get('ids')
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(ids) > 50:
                return jsonify({'error': 'Elige los calendarios de la lista'}), 400
            google_cal.elegir_calendarios(ids)
        disponibles = google_cal.calendarios_disponibles()
    except (google_cal.GoogleError, requests.RequestException) as error:
        log.warning('No se pudieron leer los calendarios de Google: %s', error)
        mensaje = error.mensaje if isinstance(error, google_cal.GoogleError) else 'No se puede contactar con Google'
        return jsonify({'error': f'No se han podido leer tus calendarios de Google: {mensaje}'}), 502
    elegidos = [c['cal_id'] for c in db.externos_elegidos(g.usuario['id'])]
    return jsonify({'puede_leer': True, 'disponibles': disponibles, 'elegidos': elegidos})


# --- Google: ida y vuelta ---------------------------------------------------------------------

@conexiones_bp.route('/google/conectar')
def google_conectar():
    if not google_cal.app_web():
        return _pagina(error='El administrador todavía no ha activado la conexión con Google', estado_http=400)
    session['google_oauth'] = {'estado': secrets.token_urlsafe(24), 'verificador': secrets.token_urlsafe(64)}
    return redirect(google_cal.url_para_conectar(_redirect_google(), session['google_oauth']['estado'],
                                                 session['google_oauth']['verificador']))


@conexiones_bp.route('/google/volver')
def google_volver():
    datos = session.pop('google_oauth', None)
    if request.args.get('error'):
        return _pagina(error='No has dado permiso a Google Calendar. Si quieres, vuelve a intentarlo.', estado_http=400)
    if not datos or not secrets.compare_digest(request.args.get('state', ''), datos['estado']) or not request.args.get('code'):
        return _pagina(error='La conexión con Google ha caducado o no es válida. Vuelve a pulsar «Conectar con Google».',
                       estado_http=400)
    try:
        google_cal.terminar_conexion(g.usuario['id'], request.args['code'], _redirect_google(), datos['verificador'])
    except google_cal.GoogleError as error:
        return _pagina(error=error.mensaje, estado_http=400)
    except Exception:
        log.exception('Error conectando Google Calendar')
        return _pagina(error='No se ha podido conectar con Google. Vuelve a probar en un rato.', estado_http=502)
    db.crear_notificacion(g.usuario['id'], 'google', 'Google Calendar conectado',
                          'Tus eventos y tareas con fecha se sincronizan con tu Google Calendar.', enlace='/conectar#google')
    # La primera sincronización, ya (crea los calendarios y sube lo que hay)
    threading.Thread(target=_sincronizar_sin_errores, args=(db.obtener_usuario(g.usuario['id']),), daemon=True).start()
    return redirect(url_for('conexiones.conectar', hecho='google_ok', _anchor='google'))


def _sincronizar_sin_errores(usuario):
    try:
        google_cal.sincronizar(usuario)
    except Exception:  # noqa: BLE001 - queda en su estado, que se ve en la página
        log.warning('Primera sincronización con Google de %s fallida', usuario['usuario'])


# --- Telegram: lo que hace el bot al recibir el código ---------------------------------------

def vincular_telegram(id_telegram, codigo):
    """Vincula ese Telegram a la cuenta del código. Devuelve el mensaje para contestar en el bot."""
    usuario = db.usar_codigo_telegram(hash_codigo(codigo))
    if usuario is None:
        return ('Ese código no vale o ha caducado. En la web, ve a *Conexiones* y vuelve a pulsar '
                '*Conectar con Telegram*.')
    chat = f'tg:{id_telegram}'
    if chat in usuarios.chats_en_uso(usuario['id']):
        return 'Este Telegram ya está conectado a otra cuenta de Mi Notion. Desconéctalo allí primero.'
    db.fijar_chats(usuario['id'], [c for c in usuario['chats'] if not c.startswith('tg:')] + [chat])
    db.crear_notificacion(usuario['id'], 'telegram', 'Telegram conectado',
                          'Ya puedes apuntar cosas y recibir avisos desde Telegram.', enlace='/conectar#telegram')
    log.info('Telegram conectado a %s', usuario['usuario'])
    if usuario['estado'] != 'activo':
        return (f'✅ ¡Hecho, {usuario["nombre"]}! Tu Telegram ya está conectado a Mi Notion. Podrás escribirme en '
                'cuanto el administrador apruebe tu cuenta.')
    return (f'✅ ¡Hecho, {usuario["nombre"]}! Tu Telegram ya está conectado a Mi Notion.\n\n'
            'Prueba a escribirme *qué tengo hoy*, *apunta comprar pan mañana* o */ayuda* para ver todo lo que entiendo.')
