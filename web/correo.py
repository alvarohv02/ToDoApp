"""Correo por IMAP (Gmail, universidad, trabajo...): ver los no leídos y ordenarlos.

Cada usuario conecta sus cuentas desde la web (página Conexiones): dirección, contraseña de aplicación
(se comprueba antes de guardarla y se guarda cifrada) y, si no es un correo conocido, el servidor IMAP.
Las del .env (CORREO_CUENTAS=personal,uni con CORREO_PERSONAL_USUARIO, _CLAVE, _SERVIDOR...) siguen
funcionando y son del administrador. Cada uno ve solo las suyas.

Cada CORREO_MINUTOS se miran los no leídos de la bandeja de entrada de todas las cuentas (solo las
cabeceras, sin marcarlos como leídos); abrir, marcar como leído, archivar o borrar se hace al momento.
"""
import base64
import ipaddress
from datetime import datetime
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
import imaplib
import logging
import os
import re
import socket
import ssl
import threading
import time

import cifrado
import db
from db import DatosNoValidos

log = logging.getLogger(__name__)

MAX_POR_CUENTA = 50  # no leídos que se guardan de cada cuenta (los más recientes)
MAX_TEXTO = 20000  # caracteres del cuerpo que se muestran al abrir un correo
MAX_HTML = 1_500_000  # un correo en HTML más grande se enseña solo como texto
MAX_INCRUSTADAS = 3_000_000  # bytes de imágenes incrustadas (cid:) que se meten en el HTML
ACCIONES = ('leido', 'archivar', 'borrar')

# imaplib no conoce MOVE (RFC 6851), aunque Gmail y casi todos los servidores lo admiten
imaplib.Commands.setdefault('MOVE', ('SELECTED',))

estado = {}  # id de cuenta -> {'correos': [...], 'no_leidos': n, 'error': str|None, 'actualizado': iso}
_cerrojo = threading.Lock()


# --- Cuentas -----------------------------------------------------------------------------

MAX_CUENTAS = 5  # por usuario

# Servidor IMAP de los correos más comunes (el resto lo escribe el usuario)
SERVIDORES = {
    ('gmail.com', 'googlemail.com'): 'imap.gmail.com',
    ('icloud.com', 'me.com', 'mac.com'): 'imap.mail.me.com',
    ('yahoo.com', 'yahoo.es', 'ymail.com'): 'imap.mail.yahoo.com',
    ('gmx.com', 'gmx.es', 'gmx.net'): 'imap.gmx.com',
}
# Microsoft ya no deja entrar por IMAP con contraseña (ni de aplicación) en sus correos personales
MICROSOFT = ('outlook.com', 'outlook.es', 'hotmail.com', 'hotmail.es', 'live.com', 'live.es', 'msn.com')


def servidor_conocido(direccion):
    dominio = (direccion or '').rsplit('@', 1)[-1].strip().lower()
    return next((servidor for dominios, servidor in SERVIDORES.items() if dominio in dominios), '')


def _de_la_base(fila):
    return {
        'id': f'c{fila["id"]}',
        'nombre': fila['nombre'],
        'usuario': fila['direccion'],
        'login': fila.get('usuario_imap') or '',  # si para entrar no vale la dirección completa
        'clave': cifrado.descifrar(fila['clave_cifrada']),
        'servidor': fila['servidor'],
        'ip': '',
        'puerto': fila['puerto'],
        'usuario_id': fila['usuario_id'],
    }


def cuentas(usuario_id=None):
    """Cuentas del usuario actual (o de usuario_id), con la contraseña: no sacar de este módulo.

    Las del .env son del administrador principal.
    """
    usuario_id = usuario_id or db.id_dueno()
    del_env = _cuentas_del_env() if usuario_id and usuario_id == db.id_admin_principal() else []
    return del_env + [_de_la_base(f) for f in db.correo_cuentas(usuario_id)]


def todas_las_cuentas():
    """Las de todos los usuarios (para la revisión en segundo plano)."""
    return _cuentas_del_env() + [_de_la_base(f) for f in db.correo_cuentas()]


def _cuentas_del_env():
    """Cuentas configuradas en el .env (del administrador)."""
    lista = []
    for ident in (c.strip().lower() for c in os.getenv('CORREO_CUENTAS', '').split(',')):
        if not ident:
            continue
        clave = f'CORREO_{ident.upper()}_'
        usuario = os.getenv(clave + 'USUARIO', '').strip()
        servidor = os.getenv(clave + 'SERVIDOR', '').strip()
        if not servidor and usuario.lower().endswith(('@gmail.com', '@googlemail.com')):
            servidor = 'imap.gmail.com'
        lista.append({
            'id': ident,
            'nombre': os.getenv(clave + 'NOMBRE', '').strip() or ident.capitalize(),
            'usuario': usuario,
            'clave': os.getenv(clave + 'CLAVE', '').replace(' ', ''),  # Google la muestra en grupos de 4
            'servidor': servidor,
            # Opcional: conectar a esta IP (p. ej. la del servidor de correo en la red de casa) en vez de
            # a la que dé el DNS; el certificado se sigue comprobando con el nombre de SERVIDOR
            'ip': os.getenv(clave + 'IP', '').strip(),
            'puerto': int(os.getenv(clave + 'PUERTO', '993') or 993),
            'usuario_id': db.id_admin_principal(),
        })
    return lista


def configurado():
    """Si el usuario actual tiene alguna cuenta de correo."""
    return bool(cuentas())


# --- Conectar y quitar cuentas desde la web -------------------------------------------------

def _comprobar_servidor(servidor):
    """Solo servidores de Internet: nada de la red de casa, Tailscale o el propio servidor."""
    try:
        ip_escrita = ipaddress.ip_address(servidor)
    except ValueError:
        ip_escrita = None  # es un nombre, no una IP: se comprueba abajo
    if ip_escrita is not None and not ip_escrita.is_global:
        raise DatosNoValidos('Ese servidor no está en Internet: solo se pueden conectar correos públicos')
    # Etiqueta a etiqueta y con la longitud limitada (una sola expresión con grupos repetidos puede tardar
    # muchísimo con un texto larguísimo hecho a propósito)
    etiquetas = (servidor or '').split('.')
    if (len(servidor or '') > 253 or len(etiquetas) < 2
            or not all(re.fullmatch(r'(?i)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?', e) for e in etiquetas)):
        raise DatosNoValidos('El servidor IMAP no es válido (algo como imap.tucorreo.es)')
    try:
        direcciones = {info[4][0] for info in socket.getaddrinfo(servidor, 993, proto=socket.IPPROTO_TCP)}
    except (OSError, UnicodeError):
        raise DatosNoValidos(f'No encuentro el servidor {servidor}: revisa que esté bien escrito') from None
    if not direcciones or not all(ipaddress.ip_address(ip.split('%')[0]).is_global for ip in direcciones):
        raise DatosNoValidos('Ese servidor no está en Internet: solo se pueden conectar correos públicos')


def anadir_cuenta(usuario_id, direccion, clave, servidor='', nombre=''):
    """Comprueba que se puede entrar con esos datos y guarda la cuenta. Devuelve su resumen."""
    direccion = (direccion or '').strip().lower()
    clave = (clave or '').replace(' ', '')  # Google la muestra en grupos de 4
    servidor = (servidor or '').strip().lower() or servidor_conocido(direccion)
    nombre = (nombre or '').strip()[:30] or direccion.split('@')[0].capitalize()
    local, _, dominio = direccion.partition('@')
    if (len(direccion) > 120 or not re.fullmatch(r'[^@\s]{1,64}', local) or not re.fullmatch(r'[^@\s]+', dominio)
            or '.' not in dominio.strip('.')):
        raise DatosNoValidos('Escribe tu dirección de correo completa (p. ej. lucia@gmail.com)')
    if direccion.rsplit('@', 1)[1] in MICROSOFT:
        raise DatosNoValidos('Outlook y Hotmail ya no dejan conectar su correo así (Microsoft quitó las contraseñas '
                             'de aplicación para IMAP). Si reenvías ese correo a un Gmail, puedes conectar el Gmail.')
    if not clave or len(clave) > 200:
        raise DatosNoValidos('Falta la contraseña')
    if len(cuentas(usuario_id)) >= MAX_CUENTAS:
        raise DatosNoValidos(f'Puedes tener como mucho {MAX_CUENTAS} cuentas de correo')
    if any(c['usuario'].lower() == direccion for c in cuentas(usuario_id)):
        raise DatosNoValidos('Esa cuenta ya está conectada')
    if servidor:
        _comprobar_servidor(servidor)
    else:
        servidor = _buscar_servidor(dominio)

    cuenta = {'id': 'nueva', 'nombre': nombre, 'usuario': direccion, 'login': '', 'clave': clave,
              'servidor': servidor, 'ip': '', 'puerto': 993}
    # Casi todos entran con la dirección completa; algunos (como varias universidades), solo con lo de antes de la @
    conocido = servidor in SERVIDORES.values() or re.search(r'(?:office365|outlook)\.com$', servidor)
    for login in dict.fromkeys([direccion] if conocido else [direccion, local]):
        cuenta['login'] = login
        try:
            _cerrar(_conectar(cuenta))
            break
        except DatosNoValidos:
            raise
        except Exception as error:
            log.info('No se pudo conectar el correo de %s (%s) como %s: %s', direccion, servidor, login, error)
            if not _es_error_de_clave(error):
                raise DatosNoValidos(f'No he podido conectar con {servidor}: {_mensaje_error(error)}') from None
    else:
        raise DatosNoValidos(_mensaje_clave_mala(servidor))

    nuevo_id = db.crear_correo_cuenta(usuario_id, nombre, direccion, cifrado.cifrar(clave), servidor,
                                      usuario_imap='' if cuenta['login'] == direccion else cuenta['login'])
    guardada = _de_la_base(next(f for f in db.correo_cuentas(usuario_id) if f['id'] == nuevo_id))
    threading.Thread(target=_revisar, args=(guardada,), daemon=True).start()  # sus no leídos, ya
    return {'id': guardada['id'], 'nombre': nombre, 'usuario': direccion}


def _buscar_servidor(dominio):
    """Si no se sabe el servidor, prueba los nombres de siempre (imap.dominio, correo.dominio, mail.dominio)."""
    for servidor in (f'imap.{dominio}', f'correo.{dominio}', f'mail.{dominio}'):
        try:
            _comprobar_servidor(servidor)
            conexion = imaplib.IMAP4_SSL(servidor, 993, ssl_context=ssl.create_default_context(), timeout=8)
        except Exception:
            continue
        _cerrar(conexion)
        return servidor
    raise DatosNoValidos('No he encontrado solo el servidor de tu correo: escríbelo en «Servidor IMAP». Lo pone en la '
                         'ayuda de tu correo como «servidor de entrada» o «IMAP» (algo como correo.tudominio.es)')


def _mensaje_clave_mala(servidor):
    if servidor in SERVIDORES.values():
        return ('El correo no acepta esa contraseña. Tiene que ser una contraseña de aplicación '
                '(no la normal) y, en Gmail, con IMAP activado')
    if re.search(r'(?:office365|outlook)\.com$', servidor):
        return ('Ese correo es de Microsoft, que ya no deja conectarlo con una contraseña. Si lo reenvías a un Gmail, '
                'puedes conectar el Gmail')
    return ('El correo no acepta esa contraseña. Usa la misma con la que entras en su correo web (la de tu universidad '
            'o trabajo). Si allí tienes activada la verificación en dos pasos, puede que pida una contraseña de aplicación')


def borrar_cuenta(usuario_id, ident):
    """Quita una cuenta conectada desde la web (las del .env no). True si existía y era suya."""
    if not re.fullmatch(r'c\d+', ident or '') or not db.borrar_correo_cuenta(usuario_id, int(ident[1:])):
        return False
    with _cerrojo:
        estado.pop(ident, None)
    return True


def _cuenta(ident):
    cuenta = next((c for c in cuentas() if c['id'] == ident), None)
    if cuenta is None:
        raise DatosNoValidos('Esa cuenta de correo no existe')
    return cuenta


class _IMAPPorIP(imaplib.IMAP4_SSL):
    """Conecta a una IP (la del servidor en la red de casa) comprobando el certificado con su nombre."""

    def __init__(self, ip, nombre, puerto, ssl_context, timeout):
        self._nombre = nombre
        super().__init__(ip, puerto, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout):
        return self.ssl_context.wrap_socket(socket.create_connection((self.host, self.port), timeout),
                                            server_hostname=self._nombre)


def _conectar(cuenta):
    if not (cuenta['usuario'] and cuenta['clave'] and cuenta['servidor']):
        raise DatosNoValidos('Falta la dirección, la contraseña o el servidor: vuelve a conectar la cuenta')
    # Siempre se comprueba el certificado (imaplib, por defecto, no lo hace)
    contexto = ssl.create_default_context()
    if cuenta['ip']:
        conexion = _IMAPPorIP(cuenta['ip'], cuenta['servidor'], cuenta['puerto'], contexto, 30)
    else:
        conexion = imaplib.IMAP4_SSL(cuenta['servidor'], cuenta['puerto'], ssl_context=contexto, timeout=30)
    conexion.login(cuenta.get('login') or cuenta['usuario'], cuenta['clave'])
    return conexion


# --- Leer ----------------------------------------------------------------------------------

def _texto(valor):
    """Cabecera codificada ('=?UTF-8?B?...?=') -> texto normal."""
    try:
        return str(make_header(decode_header(valor or ''))).strip()
    except Exception:
        return (valor or '').strip()


def _fecha(valor):
    try:
        return parsedate_to_datetime(valor).astimezone().replace(tzinfo=None).isoformat(timespec='minutes')
    except Exception:
        return ''


def _resumen(uid, cabeceras, cuenta):
    mensaje = message_from_bytes(cabeceras)
    nombre, direccion = parseaddr(_texto(mensaje['From']))
    return {
        'cuenta': cuenta['id'],
        'cuenta_nombre': cuenta['nombre'],
        'uid': uid,
        'de': nombre or direccion,
        'direccion': direccion,
        'asunto': _texto(mensaje['Subject']) or '(sin asunto)',
        'fecha': _fecha(mensaje['Date']),
    }


def _no_leidos(cuenta):
    """(número total de no leídos, los MAX_POR_CUENTA más recientes) de la bandeja de entrada."""
    conexion = _conectar(cuenta)
    try:
        conexion.select('INBOX', readonly=True)
        _, datos = conexion.uid('SEARCH', None, 'UNSEEN')
        uids = datos[0].split()
        recientes = uids[-MAX_POR_CUENTA:]
        correos = []
        if recientes:
            _, datos = conexion.uid('FETCH', b','.join(recientes), '(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])')
            for parte in datos:
                if isinstance(parte, tuple):
                    uid = re.search(rb'UID (\d+)', parte[0])
                    if uid:
                        correos.append(_resumen(uid.group(1).decode(), parte[1], cuenta))
        correos.sort(key=lambda c: c['fecha'], reverse=True)
        return len(uids), correos
    finally:
        _cerrar(conexion)


def _cerrar(conexion):
    try:
        conexion.logout()
    except Exception:
        pass


def _es_error_de_clave(error):
    return isinstance(error, imaplib.IMAP4.error) and bool(re.search(r'(?i)auth|login|credential|password', str(error)))


def _revisar(cuenta):
    """Vuelve a mirar los no leídos de una cuenta."""
    anterior = estado.get(cuenta['id'], {})
    try:
        total, correos = _no_leidos(cuenta)
        nuevo = {'correos': correos, 'no_leidos': total, 'error': None}
    except Exception as error:
        log.warning('Correo %s: %s', cuenta['id'], error)
        nuevo = {'correos': anterior.get('correos', []), 'no_leidos': anterior.get('no_leidos', 0),
                 'error': _mensaje_error(error), 'clave_mala': _es_error_de_clave(error)}
        if nuevo['clave_mala']:
            nuevo['error'] += (' (no se reintenta solo: pulsa Actualizar o vuelve a conectarla en Conexiones con una '
                               'contraseña de aplicación nueva)')
    nuevo['actualizado'] = datetime.now().isoformat(timespec='seconds')
    with _cerrojo:
        estado[cuenta['id']] = nuevo


def actualizar(automatico=False):
    """Vuelve a mirar los no leídos: de las cuentas del usuario actual o, en la revisión automática, de todas.

    En la revisión automática se saltan las cuentas cuya contraseña ha fallado: reintentar cada pocos
    minutos con una clave mala puede hacer que el servidor bloquee la cuenta. Se vuelven a probar al
    pulsar «Actualizar», al preguntar al bot o al reiniciar.
    """
    configuradas = todas_las_cuentas() if automatico else cuentas()
    for cuenta in configuradas:
        if automatico and estado.get(cuenta['id'], {}).get('clave_mala'):
            continue
        _revisar(cuenta)
    if automatico:
        with _cerrojo:
            for ident in set(estado) - {c['id'] for c in configuradas}:
                del estado[ident]


def _mensaje_error(error):
    """Motivo para enseñar en la web o el bot; el detalle técnico solo va a los registros del servidor."""
    if isinstance(error, DatosNoValidos):
        return error.mensaje
    if _es_error_de_clave(error):
        return 'Usuario o contraseña de aplicación incorrectos'
    if isinstance(error, ssl.SSLCertVerificationError):
        return 'El certificado del servidor de correo no es válido'
    if isinstance(error, (OSError, TimeoutError)):
        return 'No se pudo conectar con el servidor de correo'
    return 'Error del servidor de correo (detalles en los registros)'


def resumen_cuentas():
    """Estado de cada cuenta del usuario actual, sin datos sensibles (para la web y el bot).

    desde_web: se puede quitar desde la web (las del .env, no).
    """
    suyas = cuentas()
    with _cerrojo:
        return [{'id': c['id'], 'nombre': c['nombre'], 'usuario': c['usuario'],
                 'no_leidos': estado.get(c['id'], {}).get('no_leidos', 0),
                 'error': estado.get(c['id'], {}).get('error'),
                 'actualizado': estado.get(c['id'], {}).get('actualizado'),
                 'desde_web': c['id'].startswith('c') and c['id'][1:].isdigit()} for c in suyas]


def no_leidos():
    """Los no leídos guardados de las cuentas del usuario actual, de más reciente a más antiguo."""
    suyas = {c['id'] for c in cuentas()}
    with _cerrojo:
        todos = [c for ident, datos in estado.items() if ident in suyas for c in datos.get('correos', [])]
    return sorted(todos, key=lambda c: c['fecha'], reverse=True)


class _SoloTexto(HTMLParser):
    """Saca el texto de un correo en HTML (sin estilos ni scripts)."""

    def __init__(self):
        super().__init__()
        self.partes, self._ignorar = [], 0

    def handle_starttag(self, etiqueta, atributos):
        if etiqueta in ('style', 'script', 'head'):
            self._ignorar += 1
        elif etiqueta in ('br', 'p', 'div', 'tr', 'li', 'h1', 'h2', 'h3'):
            self.partes.append('\n')

    def handle_endtag(self, etiqueta):
        if etiqueta in ('style', 'script', 'head') and self._ignorar:
            self._ignorar -= 1

    def handle_data(self, datos):
        if not self._ignorar:
            self.partes.append(datos)


def _limpiar_texto(texto):
    """Arregla la versión de texto plano que generan muchos programas de correo.

    Quita los comentarios condicionales de Outlook (<!--[if mso]>...), los enlaces largos entre
    <...> (se queda el texto del enlace), las líneas partidas con dos espacios y los huecos de más.
    """
    texto = texto.replace('\r', '')
    texto = re.sub(r'<!--\[if [^\]]*\]>.*?<!\[endif\]-->', '', texto, flags=re.S)
    texto = re.sub(r'<!--\[if [^\]]*\]><!-->|<!--<!\[endif\]-->|<!--.*?-->', '', texto, flags=re.S)
    texto = re.sub(r'<(?:https?|mailto):[^>\s]+>', '', texto)
    texto = re.sub(r' {2,}\n', ' ', texto)
    texto = '\n'.join(linea.rstrip() for linea in texto.split('\n'))
    texto = re.sub(r'\n{3,}', '\n\n', texto)
    return texto.strip()


def _html_a_texto(html):
    lector = _SoloTexto()
    lector.feed(html)
    return _limpiar_texto(''.join(lector.partes))


def _partes(mensaje):
    """(texto plano, html, imágenes incrustadas {cid: (tipo, bytes)}) de un correo."""
    plano = html = None
    incrustadas = {}
    for parte in mensaje.walk():
        if parte.get_content_maintype() == 'multipart':
            continue
        cid = (parte.get('Content-ID') or '').strip().strip('<>')
        if parte.get_content_maintype() == 'image' and cid:
            datos = parte.get_payload(decode=True)
            if datos:
                incrustadas[cid] = (parte.get_content_type(), datos)
            continue
        if parte.get_filename():
            continue
        try:
            contenido = parte.get_payload(decode=True).decode(parte.get_content_charset() or 'utf-8', 'replace')
        except Exception:
            continue
        if parte.get_content_type() == 'text/plain' and plano is None:
            plano = contenido
        elif parte.get_content_type() == 'text/html' and html is None:
            html = contenido
    return plano, html, incrustadas


def _html_para_mostrar(html, incrustadas):
    """El HTML del correo listo para la web, que lo pinta en un marco aislado (sin scripts ni nada más).

    Se quitan <base> y <meta http-equiv> (no deben cambiar adónde van los enlaces ni recargar el marco)
    y las imágenes incrustadas (cid:) se convierten en data: para verse sin pedir nada fuera.
    """
    html = re.sub(r'(?is)<base\b[^>]*>|<meta\b[^>]*http-equiv[^>]*>', '', html)
    usado = 0

    def incrustar(m):
        nonlocal usado
        tipo, datos = incrustadas.get(m.group(1), (None, None))
        if not datos or usado + len(datos) > MAX_INCRUSTADAS:
            return m.group(0)
        usado += len(datos)
        return f'data:{tipo};base64,{base64.b64encode(datos).decode()}'

    html = re.sub(r'cid:([^"\'\s)>]+)', incrustar, html)
    return html if len(html) <= MAX_HTML else ''


def _cuerpo(mensaje):
    """Texto del correo para el bot (y para la web si no hay HTML): limpio y sin enlaces largos."""
    plano, html, _ = _partes(mensaje)
    texto = _limpiar_texto(plano) if plano else (_html_a_texto(html) if html else '')
    if html and (not texto or '<!--' in (plano or '')):
        texto = _html_a_texto(html) or texto
    return texto[:MAX_TEXTO]


def leer(ident, uid):
    """Un correo completo (sin marcarlo como leído)."""
    cuenta = _cuenta(ident)
    conexion = _conectar(cuenta)
    try:
        conexion.select('INBOX', readonly=True)
        _, datos = conexion.uid('FETCH', str(uid), '(BODY.PEEK[])')
        crudo = next((p[1] for p in datos if isinstance(p, tuple)), None)
        if crudo is None:
            raise DatosNoValidos('Ese correo ya no está en la bandeja de entrada')
        mensaje = message_from_bytes(crudo)
        _, html, incrustadas = _partes(mensaje)
        adjuntos = [_texto(p.get_filename()) for p in mensaje.walk() if p.get_filename()]
        html = _html_para_mostrar(html, incrustadas) if html else ''
        return {**_resumen(str(uid), crudo, cuenta), 'para': _texto(mensaje['To']), 'texto': _cuerpo(mensaje),
                'html': html, 'imagenes_remotas': bool(re.search(r'(?i)<img\b[^>]*\bsrc=["\']?https?:', html)),
                'adjuntos': adjuntos}
    finally:
        _cerrar(conexion)


# --- Ordenar -------------------------------------------------------------------------------

def _carpeta_especial(conexion, marca, nombres):
    """Carpeta con esa marca especial (\\Trash, \\All, \\Archive) o, si no, con alguno de esos nombres."""
    _, lineas = conexion.list()
    carpetas = []
    for linea in lineas or []:
        m = re.match(rb'\((?P<marcas>[^)]*)\) (?:"[^"]*"|NIL) (?P<nombre>.+)$', linea or b'')
        if m:
            carpetas.append((m.group('marcas').decode(errors='replace'), m.group('nombre').decode(errors='replace')))
    for marcas, nombre in carpetas:
        if marca.lower() in marcas.lower():
            return nombre
    for marcas, nombre in carpetas:
        if nombre.strip('"').split('/')[-1].lower() in nombres:
            return nombre
    return None


def _mover(conexion, uid, carpeta):
    if 'MOVE' in conexion.capabilities:
        estado_mov, _ = conexion.uid('MOVE', uid, carpeta)
        if estado_mov == 'OK':
            return
    conexion.uid('COPY', uid, carpeta)
    conexion.uid('STORE', uid, '+FLAGS', '(\\Deleted)')
    conexion.expunge()


def accion(ident, uid, que):
    """'leido', 'archivar' o 'borrar' un correo de la bandeja de entrada."""
    if que not in ACCIONES:
        raise DatosNoValidos('Acción no válida')
    cuenta = _cuenta(ident)
    uid = str(uid)
    conexion = _conectar(cuenta)
    try:
        conexion.select('INBOX')
        conexion.uid('STORE', uid, '+FLAGS', '(\\Seen)')
        if que == 'archivar':
            carpeta = _carpeta_especial(conexion, '\\All', ()) if cuenta['servidor'] == 'imap.gmail.com' else \
                _carpeta_especial(conexion, '\\Archive', ('archive', 'archivo', 'archived', 'archivados'))
            if carpeta is None:
                raise DatosNoValidos('Esta cuenta no tiene carpeta de archivo: márcalo como leído o bórralo')
            _mover(conexion, uid, carpeta)
        elif que == 'borrar':
            carpeta = _carpeta_especial(conexion, '\\Trash', ('trash', 'papelera', 'deleted items', 'elementos eliminados'))
            if carpeta:
                _mover(conexion, uid, carpeta)
            else:
                conexion.uid('STORE', uid, '+FLAGS', '(\\Deleted)')
                conexion.expunge()
    finally:
        _cerrar(conexion)

    # Ya no está sin leer: fuera de la lista guardada
    with _cerrojo:
        datos = estado.get(ident)
        if datos:
            antes = len(datos['correos'])
            datos['correos'] = [c for c in datos['correos'] if c['uid'] != uid]
            datos['no_leidos'] = max(0, datos['no_leidos'] - (antes - len(datos['correos'])))


# --- En segundo plano --------------------------------------------------------------------

def _bucle():
    minutos = max(1, int(os.getenv('CORREO_MINUTOS', '5') or 5))
    while True:
        try:
            actualizar(automatico=True)
        except Exception:
            log.exception('Error revisando el correo')
        time.sleep(minutos * 60)


def arrancar_en_segundo_plano():
    # Siempre: aunque ahora no haya cuentas, cualquiera puede conectar una desde la web
    threading.Thread(target=_bucle, name='correo', daemon=True).start()
