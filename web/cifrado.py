"""Cifrado de los datos que hay que poder volver a leer: contraseñas de aplicación del correo y
permisos de Google de cada usuario.

Se usa Fernet (AES-128 en modo CBC + HMAC-SHA256, de la librería cryptography). La clave está en
data/clave_cifrado (se crea sola, solo la puede leer el usuario del contenedor) o en CLAVE_CIFRADO
del .env. Quien se lleve solo la base de datos no puede leer esas contraseñas. Si la clave se pierde,
hay que volver a conectar las cuentas.
"""
import hashlib
import hmac
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

import db

_fernet = None


def _clave():
    if os.getenv('CLAVE_CIFRADO'):
        return os.getenv('CLAVE_CIFRADO').encode()
    archivo = Path(db.DB_PATH).parent / 'clave_cifrado'
    if not archivo.exists():
        archivo.parent.mkdir(parents=True, exist_ok=True)
        archivo.write_bytes(Fernet.generate_key())
        os.chmod(archivo, 0o600)
    return archivo.read_bytes().strip()


def _f():
    global _fernet
    if _fernet is None:
        _fernet = Fernet(_clave())
    return _fernet


def cifrar(texto):
    return _f().encrypt((texto or '').encode()).decode()


def huella(texto, para):
    """HMAC-SHA256 del texto con la clave del servidor (distinta para cada uso, «para»).

    Para guardar códigos cortos (como el de conectar Telegram) sin que se puedan sacar probando: con un
    SHA-256 normal, quien tuviera la base de datos podría probar todos los códigos posibles en minutos;
    sin la clave del servidor, no.
    """
    clave = hmac.new(_clave(), para.encode(), hashlib.sha256).digest()
    return hmac.new(clave, texto.encode(), hashlib.sha256).hexdigest()


def descifrar(cifrado):
    """El texto original, o '' si no se puede descifrar (otra clave, dato estropeado)."""
    try:
        return _f().decrypt((cifrado or '').encode()).decode()
    except (InvalidToken, ValueError):
        return ''
