"""Inicio de sesión en la web.

- Las contraseñas se guardan solo como hash (scrypt con sal aleatoria, de Werkzeug): ni en la base
  de datos ni en ningún otro sitio queda la contraseña.
- La sesión va en una cookie firmada (no se puede falsificar sin la clave secreta del servidor),
  HttpOnly (el JavaScript de la página no la ve), SameSite=Lax (otras webs no la pueden usar para
  hacer cambios) y Secure cuando se entra por HTTPS.
- "Mantener la sesión iniciada": la cookie dura SESION_DIAS días (90 por defecto) y se renueva
  con cada visita, así que mientras se use al menos una vez cada 90 días no se vuelve a pedir.
  Sin marcarlo, la sesión se cierra al cerrar el navegador.
- Cambiar la contraseña (o "cerrar sesión en todos los dispositivos") invalida todas las cookies
  de ese usuario, aunque no hayan caducado.
- Tras varios intentos fallidos seguidos se bloquea un rato ese usuario y esa IP.
- Registro desde la web (/registro): la cuenta queda pendiente hasta que el administrador la
  aprueba en su página Cuenta. Se puede desactivar con REGISTRO=no en el .env.
- Cada uno pone su Telegram; el WhatsApp solo lo puede activar el administrador (desde su página Cuenta).
- Contraseña olvidada: el administrador manda desde su página Cuenta un enlace por el bot (Telegram, o
  WhatsApp si no tiene) para poner una nueva. Caduca en RESTABLECER_MINUTOS y sirve una sola vez.
"""
import hashlib
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import logging
import os
import re
import secrets
import threading
import time

from flask import (Blueprint, abort, g, jsonify, make_response, redirect, render_template, request, session,
                   url_for)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.security import check_password_hash, generate_password_hash

import db

log = logging.getLogger(__name__)
sesiones_bp = Blueprint('sesiones', __name__)

LONGITUD_MINIMA = 10
MAX_FALLOS = 5
BLOQUEO = 15 * 60  # segundos

# Rutas que se pueden ver sin iniciar sesión
PUBLICAS = {'sesiones.login', 'sesiones.registro', 'sesiones.restablecer', 'static', 'manifiesto', 'service_worker', 'legal_inicio', 'legal_privacidad'}
BLUEPRINTS_PUBLICOS = {'whatsapp'}  # el webhook de Meta tiene su propia verificación
# Cada uno conecta su correo y su Google en Conexiones: ya no queda nada solo para el administrador
SOLO_ADMIN_API = ()
SOLO_ADMIN_PAGINAS = ()
MAX_REGISTROS_IP = 3  # registros por hora desde una misma IP
MAX_PENDIENTES = 20  # solicitudes sin revisar a la vez (para que nadie llene la base de datos)
RESTABLECER_MINUTOS = 60  # lo que dura el enlace para poner una contraseña nueva


# --- Contraseñas ----------------------------------------------------------------------

def hash_clave(clave):
    return generate_password_hash(clave, method='scrypt')


def clave_valida(clave):
    """Mensaje de error si la contraseña es demasiado débil, o None."""
    if len(clave or '') < LONGITUD_MINIMA:
        return f'La contraseña debe tener al menos {LONGITUD_MINIMA} caracteres'
    if clave.strip() != clave:
        return 'La contraseña no puede empezar ni acabar con espacios'
    return None


# Hash de una contraseña cualquiera: si el usuario no existe se comprueba contra este, para que
# la respuesta tarde lo mismo y no se pueda adivinar qué usuarios existen
_HASH_FALSO = hash_clave(secrets.token_urlsafe(16))


def comprobar(usuario, clave):
    """El usuario si la contraseña es correcta, o None."""
    datos = db.usuario_por_nombre(usuario)
    if datos is None:
        check_password_hash(_HASH_FALSO, clave or '')
        return None
    if not check_password_hash(datos['clave_hash'], clave or ''):
        return None
    datos.pop('clave_hash')
    return datos


# --- Intentos fallidos ----------------------------------------------------------------

_fallos = {}  # clave -> [instantes de los fallos recientes]
_cerrojo = threading.Lock()


def _claves_intento(usuario):
    return [f'ip:{request.remote_addr}', f'usuario:{(usuario or "").strip().lower()}']


def _bloqueado(usuario):
    ahora = time.monotonic()
    with _cerrojo:
        for clave in _claves_intento(usuario):
            recientes = [t for t in _fallos.get(clave, []) if ahora - t < BLOQUEO]
            _fallos[clave] = recientes
            if len(recientes) >= MAX_FALLOS:
                return True
    return False


def _anotar_fallo(usuario):
    with _cerrojo:
        for clave in _claves_intento(usuario):
            _fallos.setdefault(clave, []).append(time.monotonic())


def _olvidar_fallos(usuario):
    with _cerrojo:
        for clave in _claves_intento(usuario):
            _fallos.pop(clave, None)


# --- Cookie de sesión -------------------------------------------------------------------

class _SesionSegura(SecureCookieSessionInterface):
    """Marca la cookie como Secure cuando se entra por HTTPS (nginx avisa con X-Forwarded-Proto).

    Así funciona tanto en https://...:8443 (la app del móvil) como en la dirección http:// de Tailscale.
    """

    def get_cookie_secure(self, app):
        return request.is_secure


def _clave_secreta():
    """SECRET_KEY del .env o, si no hay, una aleatoria guardada en data/ (sobrevive a las actualizaciones)."""
    if os.getenv('SECRET_KEY'):
        return os.getenv('SECRET_KEY')
    archivo = Path(db.DB_PATH).parent / 'clave_sesiones'
    if not archivo.exists():
        archivo.parent.mkdir(parents=True, exist_ok=True)
        archivo.write_text(secrets.token_hex(32), encoding='utf-8')
        os.chmod(archivo, 0o600)
    return archivo.read_text(encoding='utf-8').strip()


def configurar(app):
    from werkzeug.middleware.proxy_fix import ProxyFix

    # Detrás de nginx: la IP real del cliente y si la conexión original era HTTPS
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    app.secret_key = _clave_secreta()
    app.session_interface = _SesionSegura()
    app.config.update(
        SESSION_COOKIE_NAME='mi_notion_sesion',
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        PERMANENT_SESSION_LIFETIME=timedelta(days=int(os.getenv('SESION_DIAS', '90'))),
        SESSION_REFRESH_EACH_REQUEST=True,
    )
    app.register_blueprint(sesiones_bp)
    app.before_request(_exigir_sesion)
    app.teardown_request(_soltar_usuario)


def _usuario_de_la_sesion():
    usuario_id = session.get('uid')
    if not usuario_id:
        return None
    usuario = db.obtener_usuario(usuario_id)
    # Usuario borrado, contraseña cambiada o "cerrar todas las sesiones": la cookie ya no vale
    if usuario is None or usuario['estado'] != 'activo' or usuario['version_sesion'] != session.get('v'):
        session.clear()
        return None
    return usuario


def _mismo_origen():
    """Las peticiones que cambian algo deben venir de esta misma web (defensa extra contra CSRF)."""
    origen = request.headers.get('Origin')
    if not origen:
        return True  # navegadores antiguos o peticiones sin Origin: queda la protección de SameSite
    # Solo se compara el nombre, sin puerto: nginx pasa el Host sin el ":8443" de la app del móvil
    return (urlsplit(origen).hostname or '').lower() == request.host.split(':')[0].lower()


def _exigir_sesion():
    g.usuario = None
    if request.blueprint in BLUEPRINTS_PUBLICOS or request.endpoint in PUBLICAS:
        return None
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and not _mismo_origen():
        abort(403)

    usuario = _usuario_de_la_sesion()
    if usuario is None:
        if request.path.startswith('/api/'):
            return jsonify({'error': 'Tienes que iniciar sesión', 'login': True}), 401
        return redirect(url_for('sesiones.login', siguiente=request.full_path.rstrip('?')))

    g.usuario = usuario
    g.marca_usuario = db.usar_usuario(usuario)
    if not usuario['es_admin'] and (request.path.startswith(SOLO_ADMIN_API) or request.path in SOLO_ADMIN_PAGINAS):
        if request.path.startswith('/api/'):
            return jsonify({'error': 'Solo disponible para el administrador'}), 403
        return redirect('/')
    return None


def _soltar_usuario(_error=None):
    marca = g.pop('marca_usuario', None)
    if marca is not None:
        db.soltar_usuario(marca)


def _destino_seguro(siguiente):
    """Solo rutas de esta web ("/tareas"), nunca otra web ("//malo.com", "https://..." o "/<tab>/malo.com").

    Los navegadores ignoran tabuladores y saltos de línea dentro de una URL, así que se rechaza
    cualquier carácter de control y se devuelve la ruta ya interpretada, no el texto recibido.
    """
    if not siguiente or '\\' in siguiente or any(ord(c) < 32 or ord(c) == 127 for c in siguiente):
        return '/'
    partes = urlsplit(siguiente)
    if partes.scheme or partes.netloc or not partes.path.startswith('/') or partes.path.startswith('//'):
        return '/'
    return urlunsplit(('', '', partes.path, partes.query, ''))


# --- Páginas ----------------------------------------------------------------------------

@sesiones_bp.route('/login', methods=['GET', 'POST'])
def login():
    siguiente = _destino_seguro(request.values.get('siguiente'))
    if not db.hay_usuarios():
        return render_template('login.html', sin_usuarios=True, siguiente=siguiente), 503
    if request.method == 'GET':
        if _usuario_de_la_sesion():
            return redirect(siguiente)
        return render_template('login.html', siguiente=siguiente, salir=request.args.get('salir') == '1',
                               registro=_registro_abierto())

    if not _mismo_origen():
        abort(403)
    usuario = (request.form.get('usuario') or '').strip()
    clave = request.form.get('clave') or ''
    if _bloqueado(usuario):
        return render_template('login.html', siguiente=siguiente, usuario=usuario,
                               error='Demasiados intentos fallidos. Espera 15 minutos y vuelve a probar.'), 429
    datos = comprobar(usuario, clave)
    if datos is None:
        _anotar_fallo(usuario)
        log.warning('Inicio de sesión fallido para %r desde %s', usuario, request.remote_addr)
        return render_template('login.html', siguiente=siguiente, usuario=usuario,
                               error='Usuario o contraseña incorrectos', registro=_registro_abierto()), 401

    _olvidar_fallos(usuario)
    if datos['estado'] != 'activo':
        return render_template('login.html', siguiente=siguiente, usuario=usuario, registro=_registro_abierto(),
                               error='Tu cuenta todavía está pendiente de que el administrador la apruebe.'), 403
    session.clear()  # una sesión nueva al entrar: nada de lo anterior se reutiliza
    session['uid'] = datos['id']
    session['v'] = datos['version_sesion']
    session.permanent = request.form.get('recordar') == '1'
    session['sid'] = secrets.token_hex(8)  # identifica este dispositivo (p. ej. para no avisarle de su propio inicio)
    log.info('Sesión iniciada: %s', datos['usuario'])
    try:
        import notificaciones  # aquí para evitar una importación circular al arrancar
        notificaciones.avisar_inicio_sesion(datos, request.headers.get('User-Agent'), request.remote_addr, session['sid'])
    except Exception:  # noqa: BLE001 - que falle el aviso no impide entrar
        log.exception('No se pudo crear la notificación de inicio de sesión')
    return redirect(siguiente)


@sesiones_bp.route('/logout', methods=['POST'])
def logout():
    session.clear()
    # ?salir=1: la página de login borra la copia de las páginas que guarda la app instalada
    return redirect(url_for('sesiones.login', salir=1))


# --- Registro ---------------------------------------------------------------------------

def _registro_abierto():
    return os.getenv('REGISTRO', 'si').strip().lower() not in ('no', 'false', '0')


_registros = {}  # ip -> [instantes de los registros recientes]


def _demasiados_registros():
    ahora = time.monotonic()
    clave = request.remote_addr
    with _cerrojo:
        recientes = [t for t in _registros.get(clave, []) if ahora - t < 3600]
        _registros[clave] = recientes
        if len(recientes) >= MAX_REGISTROS_IP:
            return True
        recientes.append(ahora)
    return False


def _leer_telegram(formulario, usuario_id=None):
    """(chat, error) con el Telegram del formulario ('' si lo deja vacío).

    El WhatsApp no se lee nunca de aquí: solo lo activa el administrador (ver _fijar_whatsapp).
    """
    import usuarios  # aquí para evitar una importación circular al arrancar

    telegram = usuarios.leer_telegram(formulario.get('telegram'))
    if telegram is None:
        return '', 'El id de Telegram son solo números (escribe al bot y te lo dirá)'
    if telegram and telegram in usuarios.chats_en_uso(usuario_id):
        return '', 'Ese Telegram ya lo usa otra cuenta'
    return telegram, None


def _con_telegram(chats, telegram):
    """Los chats de un usuario con su Telegram cambiado por ese (el WhatsApp se queda como está)."""
    return [c for c in chats if not c.startswith('tg:')] + ([telegram] if telegram else [])


def _avisar_al_admin(texto):
    """Manda un mensaje al administrador por el bot (en segundo plano: si falla, no pasa nada)."""
    import usuarios

    usuarios.avisar(db.obtener_usuario(db.id_admin_principal()), texto)


@sesiones_bp.route('/registro', methods=['GET', 'POST'])
def registro():
    if not db.hay_usuarios() or not _registro_abierto():
        return redirect(url_for('sesiones.login'))
    if request.method == 'GET':
        if _usuario_de_la_sesion():
            return redirect('/')
        return render_template('registro.html', datos={})

    if not _mismo_origen():
        abort(403)
    datos = {campo: (request.form.get(campo) or '').strip() for campo in ('nombre', 'usuario', 'telegram')}
    clave = request.form.get('clave') or ''
    telegram, error = _leer_telegram(request.form)
    chats = [telegram] if telegram else []
    if not error:
        if not re.fullmatch(r'[A-Za-z0-9._-]{2,40}', datos['usuario']):
            error = 'El usuario debe tener entre 2 y 40 letras sin tildes, números, puntos o guiones'
        elif not 1 <= len(datos['nombre']) <= 60:
            error = 'Escribe tu nombre (hasta 60 caracteres)'
        elif clave != request.form.get('repetida'):
            error = 'Las dos contraseñas no coinciden'
        else:
            error = clave_valida(clave)
    if not error and db.usuario_por_nombre(datos['usuario']):
        error = 'Ese usuario ya existe, elige otro'
    if not error and (db.contar_pendientes() >= MAX_PENDIENTES or _demasiados_registros()):
        error = 'Ahora mismo no se pueden hacer más registros. Prueba dentro de un rato.'
    if error:
        return render_template('registro.html', datos=datos, error=error), 400

    db.crear_usuario(datos['usuario'], datos['nombre'], hash_clave(clave), False, chats, estado='pendiente')
    log.info('Nuevo registro pendiente de aprobar: %s', datos['usuario'])
    _avisar_al_admin(f'👤 *{datos["nombre"]}* ({datos["usuario"]}) se ha registrado en Mi Notion. '
                     'Apruébalo o recházalo en la web, en tu página Cuenta.')
    return render_template('registro.html', enviado=True, datos=datos)


# --- Cuenta -----------------------------------------------------------------------------

def _accion_de_admin(accion, usuario_id, formulario):
    """Aprobar, rechazar o eliminar a otro usuario, activar su WhatsApp o mandarle un enlace para
    cambiar la contraseña. Devuelve (mensaje, error)."""
    otro = db.obtener_usuario(int(usuario_id)) if usuario_id.isdigit() else None
    if otro is None or otro['es_admin']:
        return None, 'Ese usuario no existe o es administrador'
    if accion == 'whatsapp_usuario':
        return _fijar_whatsapp(otro, formulario.get('whatsapp'))
    if accion == 'restablecer' and otro['estado'] == 'activo':
        return _enviar_restablecimiento(otro)
    if accion == 'aprobar' and otro['estado'] == 'pendiente':
        db.aprobar_usuario(otro['id'])
        return f'{otro["nombre"]} ya puede entrar.', None
    if accion == 'rechazar' and otro['estado'] == 'pendiente':
        db.borrar_usuario(otro['id'])
        return f'Solicitud de {otro["nombre"]} rechazada.', None
    if accion == 'eliminar' and otro['estado'] == 'activo':
        db.borrar_usuario(otro['id'])
        return f'{otro["nombre"]} y todo lo suyo se han borrado.', None
    return None, 'Esa acción no se puede hacer'


@sesiones_bp.route('/cuenta', methods=['GET', 'POST'])
def cuenta():
    # aquí para evitar una importación circular al arrancar
    import grupos
    import usuarios

    usuario = g.usuario
    mensaje = error = None
    if request.method == 'POST':
        accion = request.form.get('accion')
        if accion == 'clave':
            if comprobar(usuario['usuario'], request.form.get('actual')) is None:
                error = 'La contraseña actual no es correcta'
            elif request.form.get('nueva') != request.form.get('repetida'):
                error = 'Las dos contraseñas nuevas no coinciden'
            else:
                error = clave_valida(request.form.get('nueva'))
            if not error:
                db.cambiar_clave(usuario['id'], hash_clave(request.form['nueva']))
                # Las demás sesiones se cierran; esta sigue abierta con la versión nueva
                session['v'] = db.obtener_usuario(usuario['id'])['version_sesion']
                mensaje = 'Contraseña cambiada. Se ha cerrado la sesión en los demás dispositivos.'
        elif accion == 'cerrar_todas':
            db.cerrar_sesiones(usuario['id'])
            session.clear()
            return redirect(url_for('sesiones.login', salir=1))
        elif accion == 'chats' and not usuario['es_admin']:
            telegram, error = _leer_telegram(request.form, usuario['id'])
            if not error:
                db.fijar_chats(usuario['id'], _con_telegram(usuario['chats'], telegram))
                usuario = g.usuario = db.obtener_usuario(usuario['id'])
                mensaje = 'Telegram guardado.' if telegram else 'Telegram quitado.'
        elif accion in ('aprobar', 'rechazar', 'eliminar', 'whatsapp_usuario', 'restablecer') and usuario['es_admin']:
            mensaje, error = _accion_de_admin(accion, request.form.get('id') or '', request.form)
        elif accion == 'whatsapp_reactivar' and usuario['es_admin']:
            mensaje, error = _reactivar_whatsapp(usuarios.chats_de(usuario))
        elif (accion or '').startswith('grupo_'):
            mensaje, error = grupos.accion(usuario, request.form)
        else:
            error = 'Acción no válida'

    otros = [u for u in db.listar_usuarios() if u['id'] != usuario['id']] if usuario['es_admin'] else []
    chats = usuarios.chats_de(usuario)
    return render_template(
        'cuenta.html', mensaje=mensaje, error=error, chats=chats,
        whatsapp=next((c for c in chats if not c.startswith('tg:')), ''),
        restablecer_minutos=RESTABLECER_MINUTOS,
        telegram=next((c[3:] for c in chats if c.startswith('tg:')), ''),
        pendientes=[u for u in otros if u['estado'] == 'pendiente'],
        activos=[u for u in otros if u['estado'] == 'activo'],
        ventanas_whatsapp=_ventanas_whatsapp(chats) if usuario['es_admin'] else [],
        # Lo hecho en los grupos se avisa dentro de su tarjeta (los formularios vuelven a #grupos)
        seccion='grupos' if (request.form.get('accion') or '').startswith('grupo_') else '',
        **grupos.datos(usuario),
    ), (400 if error else 200)


# --- WhatsApp: la ventana de 24 h -------------------------------------------------------------
# WhatsApp solo deja que el bot escriba libremente (recordatorios, resumen, avisos) en las 24 h
# siguientes al último mensaje de cada persona. Para volver a abrirla, el bot manda una plantilla
# de Meta (que se puede enviar siempre) y basta con contestarla.

ESPERA_REACTIVAR = timedelta(minutes=5)
_ultimo_reactivar = {}


def _ventanas_whatsapp(chats):
    """Para cada WhatsApp del usuario: hasta cuándo puede escribirle el bot (o desde cuándo no puede)."""
    import avisos
    ahora = datetime.now()
    ventanas = []
    for chat in (c for c in chats if not c.startswith('tg:')):
        hasta = avisos.ventana_hasta(chat)
        ventanas.append({'final': chat[-4:], 'abierta': bool(hasta and hasta > ahora),
                         'hasta': hasta.strftime('%d/%m a las %H:%M') if hasta else ''})
    return ventanas


def _reactivar_whatsapp(chats):
    """Comprueba la conexión con Meta y manda la plantilla a los WhatsApp del usuario. (mensaje, error)."""
    import whatsapp
    numeros = [c for c in chats if not c.startswith('tg:')]
    if not numeros:
        return None, 'No tienes ningún WhatsApp en el bot'
    ahora = datetime.now()
    if any(ahora - _ultimo_reactivar.get(n, datetime.min) < ESPERA_REACTIVAR for n in numeros):
        return None, 'Ya te lo he mandado hace un momento: mira tu WhatsApp (puedes repetirlo en unos minutos)'
    bien, estado = whatsapp.comprobar_conexion()
    if not bien:
        return None, f'WhatsApp no funciona: {estado}'
    enviados = [n for n in numeros if whatsapp.abrir_ventana(n)]
    for numero in enviados:
        _ultimo_reactivar[numero] = ahora
    if not enviados:
        return None, f'{estado}, pero Meta no ha dejado enviar el mensaje (mira los registros del servidor)'
    return (f'{estado}. Te he mandado un mensaje de prueba por WhatsApp: contéstale cualquier cosa y el bot '
            'podrá volver a escribirte durante 24 h.'), None


# --- WhatsApp de los demás: solo lo activa el administrador ------------------------------------

def _fijar_whatsapp(otro, texto):
    """Pone (o quita, si texto está vacío) el WhatsApp de otro usuario. (mensaje, error)."""
    import usuarios

    numero = usuarios.leer_whatsapp(texto)
    if numero is None:
        return None, 'El número de WhatsApp no es válido (con prefijo de país, p. ej. 34600111222)'
    if numero and numero in usuarios.chats_en_uso(otro['id']):
        return None, 'Ese WhatsApp ya lo usa otra cuenta'
    telegram = [c for c in otro['chats'] if c.startswith('tg:')]
    db.fijar_chats(otro['id'], ([numero] if numero else []) + telegram)
    if not numero:
        return f'{otro["nombre"]} ya no puede usar el bot por WhatsApp.', None
    return (f'{otro["nombre"]} ya puede usar el bot por WhatsApp (…{numero[-4:]})'
            + ('.' if otro['estado'] == 'activo' else ' en cuanto apruebes su cuenta.')), None


# --- Contraseña olvidada: enlace por el bot ----------------------------------------------------

def _hash_enlace(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _url_publica():
    """Dirección de la web para los enlaces: URL_PUBLICA del .env o, si no hay, por la que entra el administrador."""
    return (os.getenv('URL_PUBLICA') or request.host_url).rstrip('/')


def _enviar_restablecimiento(otro):
    """Crea un enlace para que otro usuario ponga una contraseña nueva y se lo manda por el bot. (mensaje, error)."""
    import telegram_bot
    import usuarios
    import whatsapp

    chats = sorted(usuarios.chats_de(otro), key=lambda c: not c.startswith('tg:'))  # Telegram primero
    if not chats:
        return None, f'{otro["nombre"]} no tiene Telegram ni WhatsApp en el bot: no hay por dónde mandarle el enlace'
    token = secrets.token_hex(32)  # sin "_" ni "*", que el Markdown de Telegram estropearía
    db.crear_restablecimiento(otro['id'], _hash_enlace(token), datetime.now() + timedelta(minutes=RESTABLECER_MINUTOS))
    enlace = f'{_url_publica()}{url_for("sesiones.restablecer", token=token)}'
    texto = (f'🔑 Hola, {otro["nombre"]}. Aquí tienes un enlace para poner una contraseña nueva en Mi Notion '
             f'(tu usuario es `{otro["usuario"]}`):\n\n{enlace}\n\nCaduca en {RESTABLECER_MINUTOS} minutos y '
             'solo sirve una vez. Si no lo has pedido, ignora este mensaje.')
    for chat in chats:
        try:
            if chat.startswith('tg:'):
                telegram_bot.enviar_mensaje(chat[3:], texto)
                canal = 'Telegram'
            elif whatsapp.enviar_mensaje(chat, texto):
                canal = 'WhatsApp'
            else:
                continue  # WhatsApp fuera de la ventana de 24 h
        except Exception as fallo:  # noqa: BLE001 - se prueba el siguiente chat
            log.warning('No se pudo mandar el enlace a %s por %s: %s', otro['usuario'], chat[:3], fallo)
            continue
        log.info('Enlace para cambiar la contraseña enviado a %s por %s', otro['usuario'], canal)
        return (f'Enlace enviado a {otro["nombre"]} por {canal}. Caduca en {RESTABLECER_MINUTOS} minutos; '
                'su contraseña actual sigue valiendo hasta que ponga la nueva.'), None
    db.borrar_restablecimientos(otro['id'])
    return None, (f'No se ha podido mandar el enlace a {otro["nombre"]}: el bot no ha podido escribirle '
                  '(¿ha escrito alguna vez al bot de Telegram? Por WhatsApp solo se puede en las 24 h '
                  'siguientes a su último mensaje).')


@sesiones_bp.route('/restablecer/<token>', methods=['GET', 'POST'])
def restablecer(token):
    otro = db.usuario_de_restablecimiento(_hash_enlace(token)) if re.fullmatch(r'[0-9a-f]{64}', token) else None
    if otro is None:
        respuesta = render_template('restablecer.html', caducado=True), 404
    elif request.method == 'GET':
        respuesta = render_template('restablecer.html', otro=otro)
    else:
        if not _mismo_origen():
            abort(403)
        clave = request.form.get('clave') or ''
        error = ('Las dos contraseñas no coinciden' if clave != request.form.get('repetida') else clave_valida(clave))
        if error:
            respuesta = render_template('restablecer.html', otro=otro, error=error), 400
        else:
            db.cambiar_clave(otro['id'], hash_clave(clave))  # también cierra sus sesiones y borra el enlace
            log.info('Contraseña cambiada con un enlace: %s', otro['usuario'])
            session.clear()
            respuesta = render_template('restablecer.html', hecho=True, otro=otro)
    # Que el enlace no se quede en cachés ni se mande a otras webs al pulsar un enlace
    respuesta = make_response(respuesta)
    respuesta.headers['Cache-Control'] = 'no-store'
    respuesta.headers['Referrer-Policy'] = 'no-referrer'
    return respuesta
