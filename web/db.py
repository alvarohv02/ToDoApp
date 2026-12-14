from datetime import date, datetime
from pathlib import Path
import contextvars
import json
import os
import sqlite3
import uuid

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'data' / 'tareas.sqlite3'

class DatosNoValidos(ValueError):
    """Error con un mensaje escrito para el usuario: se puede enseñar tal cual en la web o en el bot.

    Cualquier otra excepción puede llevar detalles internos y no debe llegar a la web.
    """

    def __init__(self, mensaje):
        super().__init__(mensaje)
        self.mensaje = mensaje


ESTADOS = ['Sin Empezar', 'En Curso', 'Terminado']
IMPORTANCIAS = ['Alta', 'Media', 'Baja']
CAMPOS = ('id', 'nombre', 'importancia', 'fecha_limite', 'hora_limite', 'status', 'fecha', 'persona')


def get_db_connection():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA foreign_keys = ON')
    return connection


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    with get_db_connection() as connection:
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS tareas (
                id TEXT PRIMARY KEY,
                nombre TEXT NOT NULL,
                importancia TEXT NOT NULL,
                fecha_limite TEXT,
                status TEXT NOT NULL,
                fecha TEXT NOT NULL,
                persona TEXT NOT NULL
            )
            '''
        )
        # Bases de datos anteriores no tenían hora límite: se añade la columna si falta
        columnas = {fila['name'] for fila in connection.execute('PRAGMA table_info(tareas)')}
        if 'hora_limite' not in columnas:
            connection.execute("ALTER TABLE tareas ADD COLUMN hora_limite TEXT NOT NULL DEFAULT ''")
        # Cada tarea es de un usuario. Las de antes de haber usuarios (sin dueño) son del administrador
        if 'usuario_id' not in columnas:
            connection.execute('ALTER TABLE tareas ADD COLUMN usuario_id INTEGER')
        # Tarea compartida con un grupo (familia): quién la ve lo decide _con_permiso
        if 'grupo_id' not in columnas:
            connection.execute('ALTER TABLE tareas ADD COLUMN grupo_id INTEGER')
        connection.execute('CREATE INDEX IF NOT EXISTS idx_tareas_fecha_limite ON tareas (fecha_limite)')
        connection.execute('CREATE INDEX IF NOT EXISTS idx_tareas_status ON tareas (status)')

        # Historial de la conversación por WhatsApp (memoria del asistente)
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS whatsapp_mensajes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telefono TEXT NOT NULL,
                rol TEXT NOT NULL,
                contenido TEXT NOT NULL,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )
        connection.execute('CREATE INDEX IF NOT EXISTS idx_wa_telefono ON whatsapp_mensajes (telefono, id)')

        # IDs de mensajes ya procesados: Meta reintenta los webhooks y no queremos duplicar tareas
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS whatsapp_procesados (
                wa_id TEXT PRIMARY KEY,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )

        # Recordatorios: destino es "tg:<chat_id>" (Telegram) o el número de WhatsApp
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS recordatorios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                destino TEXT NOT NULL,
                texto TEXT NOT NULL,
                cuando TEXT NOT NULL,
                estado TEXT NOT NULL DEFAULT 'pendiente',
                intentos INTEGER NOT NULL DEFAULT 0,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )
        connection.execute('CREATE INDEX IF NOT EXISTS idx_recordatorios_cuando ON recordatorios (estado, cuando)')

        # Eventos del calendario (clases, cumpleaños...): no generan avisos
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS eventos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                titulo TEXT NOT NULL,
                categoria TEXT NOT NULL DEFAULT 'Otro',
                fecha TEXT NOT NULL,
                hora_inicio TEXT NOT NULL DEFAULT '',
                hora_fin TEXT NOT NULL DEFAULT '',
                repeticion TEXT NOT NULL DEFAULT '',
                hasta TEXT NOT NULL DEFAULT ''
            )
            '''
        )
        # Cada evento es de un usuario. Los de antes de haber usuarios (sin dueño) son del administrador
        columnas = {fila['name'] for fila in connection.execute('PRAGMA table_info(eventos)')}
        if 'usuario_id' not in columnas:
            connection.execute('ALTER TABLE eventos ADD COLUMN usuario_id INTEGER')
        if 'grupo_id' not in columnas:
            connection.execute('ALTER TABLE eventos ADD COLUMN grupo_id INTEGER')
        # Día en que termina un evento de varios días ("sábado 23:00 → domingo 01:00"); vacío: el mismo día
        if 'fecha_fin' not in columnas:
            connection.execute("ALTER TABLE eventos ADD COLUMN fecha_fin TEXT NOT NULL DEFAULT ''")
        # Encargado de un evento de grupo (un miembro, mencionado con @). No va a Google
        if 'persona' not in columnas:
            connection.execute("ALTER TABLE eventos ADD COLUMN persona TEXT NOT NULL DEFAULT ''")
        columnas = {fila['name'] for fila in connection.execute('PRAGMA table_info(recordatorios)')}
        if 'grupo_id' not in columnas:
            connection.execute('ALTER TABLE recordatorios ADD COLUMN grupo_id INTEGER')

        # Grupos (familias): qué tipos de cosas se pueden compartir en él y quién está dentro.
        # Un miembro 'invitado' aún no ha aceptado: no ve nada del grupo
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS grupos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nombre TEXT NOT NULL,
                comparte TEXT NOT NULL DEFAULT 'tareas,eventos,recordatorios',
                creado_por INTEGER,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS grupo_miembros (
                grupo_id INTEGER NOT NULL,
                usuario_id INTEGER NOT NULL,
                estado TEXT NOT NULL DEFAULT 'invitado',
                invitado_por INTEGER,
                PRIMARY KEY (grupo_id, usuario_id)
            )
            '''
        )

        # Carpetas de tareas ("Universidad", "Casa"...). Una carpeta es solo de quien la crea o de un grupo:
        # - personal: cada usuario coloca en ella sus tareas (tarea_carpetas, una fila por usuario), también
        #   las compartidas en un grupo, y cada miembro las ordena a su manera;
        # - de grupo (grupo_id): la ven todos sus miembros y sus tareas son del grupo (tareas.carpeta_compartida)
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS carpetas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER NOT NULL,
                nombre TEXT NOT NULL,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )
        columnas = {fila['name'] for fila in connection.execute('PRAGMA table_info(carpetas)')}
        if 'grupo_id' not in columnas:
            connection.execute('ALTER TABLE carpetas ADD COLUMN grupo_id INTEGER')
        # Qué ha elegido ver en una carpeta de grupo quien puede ver todas sus tareas: solo_mias 1 = solo las
        # suyas, 0 = todas aunque en el grupo haya elegido solo las suyas; sin fila, lo mismo que en el grupo
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS carpeta_solo_mias (
                usuario_id INTEGER NOT NULL,
                carpeta_id INTEGER NOT NULL,
                PRIMARY KEY (usuario_id, carpeta_id)
            )
            '''
        )
        if 'solo_mias' not in {fila['name'] for fila in connection.execute('PRAGMA table_info(carpeta_solo_mias)')}:
            connection.execute('ALTER TABLE carpeta_solo_mias ADD COLUMN solo_mias INTEGER NOT NULL DEFAULT 1')
        # Grupos en los que su administrador ha elegido ver solo sus tareas (salvo en las carpetas que diga otra cosa)
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS grupo_solo_mias (
                usuario_id INTEGER NOT NULL,
                grupo_id INTEGER NOT NULL,
                PRIMARY KEY (usuario_id, grupo_id)
            )
            '''
        )
        # Con carpetas de grupo, el nombre no se repite dentro de cada sitio (lo comprueba _nombre_carpeta)
        connection.execute('DROP INDEX IF EXISTS idx_carpetas_nombre')
        columnas = {fila['name'] for fila in connection.execute('PRAGMA table_info(tareas)')}
        if 'carpeta_compartida' not in columnas:
            connection.execute('ALTER TABLE tareas ADD COLUMN carpeta_compartida INTEGER')
        # Quién más ve una tarea de grupo: '' (nadie más), 'todos' (todo el grupo) o ids de usuarios ('2,5')
        if 'visible_para' not in columnas:
            connection.execute("ALTER TABLE tareas ADD COLUMN visible_para TEXT NOT NULL DEFAULT ''")
        connection.execute('UPDATE tareas SET carpeta_compartida = NULL WHERE carpeta_compartida IS NOT NULL AND '
                           'carpeta_compartida NOT IN (SELECT id FROM carpetas WHERE grupo_id IS NOT NULL)')
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS tarea_carpetas (
                tarea_id TEXT NOT NULL,
                usuario_id INTEGER NOT NULL,
                carpeta_id INTEGER NOT NULL,
                PRIMARY KEY (tarea_id, usuario_id)
            )
            '''
        )
        connection.execute('DELETE FROM tarea_carpetas WHERE tarea_id NOT IN (SELECT id FROM tareas) '
                           'OR carpeta_id NOT IN (SELECT id FROM carpetas)')

        # Notas: de texto libre (contenido) o listas (nota_elementos, que se tachan al pulsarlos).
        # Como las tareas, son de quien las crea o de un grupo (grupo_id)
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS notas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER,
                grupo_id INTEGER,
                titulo TEXT NOT NULL DEFAULT '',
                tipo TEXT NOT NULL DEFAULT 'texto',
                contenido TEXT NOT NULL DEFAULT '',
                fijada INTEGER NOT NULL DEFAULT 0,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                actualizado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS nota_elementos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nota_id INTEGER NOT NULL REFERENCES notas(id) ON DELETE CASCADE,
                texto TEXT NOT NULL,
                hecho INTEGER NOT NULL DEFAULT 0,
                orden INTEGER NOT NULL DEFAULT 0
            )
            '''
        )
        connection.execute('CREATE INDEX IF NOT EXISTS idx_nota_elementos ON nota_elementos (nota_id, orden)')

        # Usuarios de la web. La contraseña se guarda solo como hash (scrypt con sal, de Werkzeug).
        # chats: sus chats del bot ("34600111222,tg:123456789"), para saber de quién es cada mensaje.
        # version_sesion: al cambiarla se cierran todas sus sesiones abiertas
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario TEXT NOT NULL UNIQUE COLLATE NOCASE,
                nombre TEXT NOT NULL,
                clave_hash TEXT NOT NULL,
                es_admin INTEGER NOT NULL DEFAULT 0,
                chats TEXT NOT NULL DEFAULT '',
                version_sesion INTEGER NOT NULL DEFAULT 1,
                estado TEXT NOT NULL DEFAULT 'activo',
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )
        # estado: 'activo' o 'pendiente' (registrado desde la web, a falta de que lo apruebe el administrador)
        columnas = {fila['name'] for fila in connection.execute('PRAGMA table_info(usuarios)')}
        if 'estado' not in columnas:
            connection.execute("ALTER TABLE usuarios ADD COLUMN estado TEXT NOT NULL DEFAULT 'activo'")

        # Notificaciones dentro de la web (la campana). sesion: la sesión que la ha provocado (p. ej. el
        # dispositivo que acaba de iniciar sesión), que no la cuenta como nueva
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS notificaciones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
                tipo TEXT NOT NULL,
                titulo TEXT NOT NULL,
                texto TEXT NOT NULL DEFAULT '',
                enlace TEXT NOT NULL DEFAULT '',
                sesion TEXT NOT NULL DEFAULT '',
                leida INTEGER NOT NULL DEFAULT 0,
                creado_en TEXT NOT NULL
            )
            '''
        )
        connection.execute('CREATE INDEX IF NOT EXISTS idx_notificaciones ON notificaciones (usuario_id, id)')

        # Enlaces para poner una contraseña nueva que manda el administrador por el bot. Solo se guarda el
        # hash del enlace (quien vea la base de datos no puede usarlo), caduca y sirve una sola vez
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS restablecimientos (
                token_hash TEXT PRIMARY KEY,
                usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
                caduca TEXT NOT NULL
            )
            '''
        )

        # Días concretos que se han quitado (o cambiado) de un evento que se repite
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS evento_excepciones (
                evento_id INTEGER NOT NULL REFERENCES eventos(id) ON DELETE CASCADE,
                fecha TEXT NOT NULL,
                PRIMARY KEY (evento_id, fecha)
            )
            '''
        )

        # Sincronización con Google Calendar
        # Lo que ha cambiado cada mensaje del bot, para poder deshacerlo ("deshaz")
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS deshacer (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telefono TEXT NOT NULL,
                resumen TEXT NOT NULL,
                cambios TEXT NOT NULL,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )
        connection.execute('''CREATE TABLE IF NOT EXISTS ajustes (clave TEXT PRIMARY KEY, valor TEXT NOT NULL)''')
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS google_vinculos (
                tipo TEXT NOT NULL,              -- 'evento' o 'tarea'
                local_id TEXT NOT NULL,
                google_id TEXT NOT NULL UNIQUE,
                firma TEXT NOT NULL,             -- contenido local en la última sincronización
                google_updated TEXT NOT NULL,    -- marca 'updated' de Google en la última sincronización
                PRIMARY KEY (tipo, local_id)
            )
            '''
        )
        # Calendario de Google en el que está cada elemento (uno por categoría); los antiguos estaban en "Otro"
        columnas = {fila['name'] for fila in connection.execute('PRAGMA table_info(google_vinculos)')}
        if 'cal' not in columnas:
            connection.execute("ALTER TABLE google_vinculos ADD COLUMN cal TEXT NOT NULL DEFAULT 'Otro'")
        # Cada usuario conecta su propia cuenta de Google: los vínculos son de cada uno. Los de antes
        # (cuando solo el administrador tenía Google) pasan a ser suyos. 0 = aún sin administrador
        admin = connection.execute('SELECT MIN(id) FROM usuarios WHERE es_admin = 1').fetchone()[0]
        if 'usuario_id' not in columnas:
            connection.execute(
                '''
                CREATE TABLE google_vinculos_nueva (
                    usuario_id INTEGER NOT NULL,
                    tipo TEXT NOT NULL,
                    local_id TEXT NOT NULL,
                    google_id TEXT NOT NULL,
                    firma TEXT NOT NULL,
                    google_updated TEXT NOT NULL,
                    cal TEXT NOT NULL DEFAULT 'Otro',
                    PRIMARY KEY (usuario_id, tipo, local_id),
                    UNIQUE (usuario_id, google_id)
                )
                '''
            )
            connection.execute('INSERT INTO google_vinculos_nueva (usuario_id, tipo, local_id, google_id, firma, '
                               'google_updated, cal) SELECT ?, tipo, local_id, google_id, firma, google_updated, cal '
                               'FROM google_vinculos', (admin or 0,))
            connection.execute('DROP TABLE google_vinculos')
            connection.execute('ALTER TABLE google_vinculos_nueva RENAME TO google_vinculos')
        if admin:
            connection.execute('UPDATE google_vinculos SET usuario_id = ? WHERE usuario_id = 0', (admin,))
            # Los calendarios y puntos de sincronización de antes ("google_cal:Clase") también son suyos
            for fila in connection.execute("SELECT clave FROM ajustes WHERE (clave LIKE 'google_cal:%' "
                                           "OR clave LIKE 'google_sync_token:%') AND clave NOT LIKE '%:%:%'").fetchall():
                prefijo, clave = fila['clave'].split(':', 1)
                connection.execute('UPDATE OR IGNORE ajustes SET clave = ? WHERE clave = ?',
                                   (f'{prefijo}:{admin}:{clave}', fila['clave']))

        # Cuentas de correo que cada usuario conecta desde la web (las del .env son del administrador).
        # La contraseña de aplicación va cifrada (ver cifrado.py)
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS correo_cuentas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
                nombre TEXT NOT NULL,
                direccion TEXT NOT NULL,
                clave_cifrada TEXT NOT NULL,
                servidor TEXT NOT NULL,
                puerto INTEGER NOT NULL DEFAULT 993,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )
        # Usuario para entrar al correo, si no es la dirección completa (en algunas universidades, lo de antes de la @)
        if 'usuario_imap' not in {f[1] for f in connection.execute('PRAGMA table_info(correo_cuentas)')}:
            connection.execute("ALTER TABLE correo_cuentas ADD COLUMN usuario_imap TEXT NOT NULL DEFAULT ''")
        # Permiso de Google Calendar de cada usuario (el token de renovación va cifrado). client_id: la
        # app de Google con la que se dio (el token solo sirve con ella)
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS google_cuentas (
                usuario_id INTEGER PRIMARY KEY REFERENCES usuarios(id) ON DELETE CASCADE,
                client_id TEXT NOT NULL,
                token_cifrado TEXT NOT NULL,
                conectado_en TEXT NOT NULL
            )
            '''
        )
        # Otros calendarios de Google que cada uno quiere ver en la app (solo para verlos, no se editan aquí).
        # cal_id 'cumpleanos' = los cumpleaños de sus contactos
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS google_externos (
                usuario_id INTEGER NOT NULL,
                cal_id TEXT NOT NULL,
                nombre TEXT NOT NULL,
                color TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (usuario_id, cal_id)
            )
            '''
        )
        # Sus eventos (con las repeticiones ya expandidas), copiados cada poco desde Google
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS eventos_externos (
                usuario_id INTEGER NOT NULL,
                cal_id TEXT NOT NULL,
                uid TEXT NOT NULL,
                titulo TEXT NOT NULL,
                fecha TEXT NOT NULL,
                fecha_fin TEXT NOT NULL DEFAULT '',
                hora_inicio TEXT NOT NULL DEFAULT '',
                hora_fin TEXT NOT NULL DEFAULT '',
                enlace TEXT NOT NULL DEFAULT '',
                cumple INTEGER NOT NULL DEFAULT 0
            )
            '''
        )
        connection.execute('CREATE INDEX IF NOT EXISTS idx_eventos_externos ON eventos_externos (usuario_id, fecha)')
        # Códigos de un solo uso para conectar Telegram con un botón (t.me/bot?start=CÓDIGO)
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS telegram_codigos (
                codigo_hash TEXT PRIMARY KEY,
                usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
                caduca TEXT NOT NULL
            )
            '''
        )

        # Pregunta pendiente ("¿cuál de estas?") a la espera de que el usuario elija
        connection.execute(
            '''
            CREATE TABLE IF NOT EXISTS whatsapp_pendiente (
                telefono TEXT PRIMARY KEY,
                accion TEXT NOT NULL,
                creado_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            '''
        )

        if not connection.execute("SELECT 1 FROM ajustes WHERE clave = 'grupos_con_notas'").fetchone():
            connection.execute("UPDATE grupos SET comparte = comparte || ',notas' "
                               "WHERE (',' || comparte || ',') NOT LIKE '%,notas,%'")
            connection.execute("INSERT INTO ajustes (clave, valor) VALUES ('grupos_con_notas', '1')")

        # Antes los eventos de Google que se repetían cada 2 semanas se saltaban: se vuelve a leer todo el
        # calendario una vez para traerlos (lo que ya estaba vinculado no cambia)
        if not connection.execute("SELECT 1 FROM ajustes WHERE clave = 'google_releer_quincenales'").fetchone():
            connection.execute("DELETE FROM ajustes WHERE clave LIKE 'google_sync_token:%'")
            connection.execute("INSERT INTO ajustes (clave, valor) VALUES ('google_releer_quincenales', '1')")

        # El administrador de cada grupo es quien lo creó (creado_por). Si no lo tiene o ya no está dentro,
        # pasa a serlo el miembro que lleva más tiempo
        connection.execute(_SIN_ADMIN_A_MIEMBRO_MAS_ANTIGUO)

        # La persona por defecto es el nombre de cada usuario. Las tareas de antes con la de por defecto
        # ("Sin asignar", o PERSONA_POR_DEFECTO del .env en las del administrador) pasan a llevar el de su dueño
        admin = connection.execute('SELECT MIN(id) FROM usuarios WHERE es_admin = 1').fetchone()[0]
        if admin is not None:
            dueno = 'COALESCE(tareas.usuario_id, ?)'
            connection.execute(
                f"UPDATE tareas SET persona = (SELECT nombre FROM usuarios WHERE id = {dueno}) "
                f"WHERE persona = 'Sin asignar' AND EXISTS (SELECT 1 FROM usuarios WHERE id = {dueno})", (admin, admin))
            antigua = os.getenv('PERSONA_POR_DEFECTO', '').strip()
            if antigua:
                connection.execute(
                    'UPDATE tareas SET persona = (SELECT nombre FROM usuarios WHERE id = ?) '
                    'WHERE persona = ? AND (usuario_id = ? OR usuario_id IS NULL)', (admin, antigua, admin))


def row_to_task(row):
    return {
        'id': row['id'],
        'nombre': row['nombre'],
        'importancia': row['importancia'],
        'fecha_limite': row['fecha_limite'] or '',
        'hora_limite': row['hora_limite'] or '',
        'status': row['status'],
        'fecha': row['fecha'],
        'persona': row['persona'],
        'grupo_id': row['grupo_id'],
        'usuario_id': row['usuario_id'],
        # Carpeta en la que la ve el usuario actual: la del grupo si está en una, si no la suya personal
        'carpeta_id': row['carpeta_id'] if 'carpeta_id' in row.keys() else None,
        'visible_para': _leer_visible_para(row['visible_para']) if row['grupo_id'] else [],
    }


def _leer_visible_para(texto):
    """'' -> [], 'todos' -> 'todos', '2,5' -> [2, 5]."""
    return 'todos' if texto == 'todos' else [int(i) for i in (texto or '').split(',') if i.isdigit()]


def _con_permiso(tareas, con_preferencia=False):
    """Solo las tareas que puede ver el usuario actual, con 'mia' puesto en cada una.

    Una tarea de grupo la ven: el administrador del grupo y quien creó su carpeta (todas); quien la creó; su
    persona encargada, y a quien se le haya dado permiso (visible_para). Con con_preferencia, además, quien puede
    verlas todas y ha elegido «Solo las mías» se queda solo con las suyas: lo que diga la carpeta y, si no dice
    nada, lo que haya elegido el administrador para todo el grupo.
    """
    if not any(t['grupo_id'] for t in tareas) or id_dueno() is None:
        return [dict(t, mia=True) for t in tareas]
    import asignaciones  # se importa aquí para no crear un ciclo de importaciones
    usuario = _usuario.get() or obtener_usuario(id_dueno())
    yo = usuario['id']
    with get_db_connection() as connection:
        mis_carpetas = {f[0] for f in connection.execute(
            'SELECT id FROM carpetas WHERE grupo_id IS NOT NULL AND usuario_id = ?', (yo,))}
        en_carpeta = {f[0]: bool(f[1]) for f in connection.execute(
            'SELECT carpeta_id, solo_mias FROM carpeta_solo_mias WHERE usuario_id = ?', (yo,))}
        administro = {f[0] for f in connection.execute('SELECT id FROM grupos WHERE creado_por = ?', (yo,))}
        en_grupo = {f[0] for f in connection.execute('SELECT grupo_id FROM grupo_solo_mias WHERE usuario_id = ?', (yo,))}
    miembros, visibles = {}, []
    for tarea in tareas:
        grupo = tarea['grupo_id']
        if not grupo:
            visibles.append(dict(tarea, mia=True))
            continue
        if grupo not in miembros:
            miembros[grupo] = miembros_de(grupo)
        para = tarea['visible_para']
        mia = para == 'todos' or yo in para or asignaciones.le_toca(tarea['persona'], usuario, miembros[grupo])
        ve_todas = grupo in administro or tarea['carpeta_id'] in mis_carpetas
        creada_por_mi = (tarea['usuario_id'] or id_admin_principal()) == yo
        if not (mia or ve_todas or creada_por_mi):
            continue
        if con_preferencia and ve_todas and not mia:
            solo_mias = en_carpeta.get(tarea['carpeta_id'])
            if solo_mias is None:
                solo_mias = grupo in administro and grupo in en_grupo
            if solo_mias:
                continue
        visibles.append(dict(tarea, mia=mia))
    return visibles


# Columnas de una tarea, con la carpeta en la que la tiene el usuario actual (parámetro: _id_carpetas())
_COLUMNAS_TAREA = '''id, nombre, importancia, fecha_limite, hora_limite, status, fecha, persona, grupo_id, usuario_id,
    visible_para, COALESCE(carpeta_compartida,
             (SELECT tc.carpeta_id FROM tarea_carpetas tc WHERE tc.tarea_id = tareas.id AND tc.usuario_id = ?))
        AS carpeta_id'''


def fetch_all_tasks(todas=False):
    """Las tareas que ve el usuario actual, respetando las carpetas en las que ha elegido «Solo las mías»
    (con todas=True, también las que así no quiere ver: la página de Tareas las esconde ella)."""
    condicion, parametros = _filtro_dueno('tareas')
    with get_db_connection() as connection:
        rows = connection.execute(
            f'''
            SELECT {_COLUMNAS_TAREA}
            FROM tareas
            WHERE {condicion}
            ORDER BY
                CASE WHEN fecha_limite IS NULL OR fecha_limite = '' THEN 1 ELSE 0 END,
                fecha_limite,
                CASE WHEN hora_limite = '' THEN 1 ELSE 0 END,
                hora_limite,
                fecha DESC,
                nombre COLLATE NOCASE
            ''',
            (_id_carpetas(), *parametros),
        ).fetchall()

    return _con_permiso([row_to_task(row) for row in rows], con_preferencia=not todas)


def fetch_task(task_id):
    """La tarea, o None si no existe o el usuario actual no puede verla."""
    tarea = _fetch_task_sin_permiso(task_id)
    return next(iter(_con_permiso([tarea])), None) if tarea else None


def _fetch_task_sin_permiso(task_id):
    condicion, parametros = _filtro_dueno('tareas')
    with get_db_connection() as connection:
        row = connection.execute(
            f'''
            SELECT {_COLUMNAS_TAREA}
            FROM tareas
            WHERE id = ? AND {condicion}
            ''',
            (_id_carpetas(), task_id, *parametros),
        ).fetchone()

    return row_to_task(row) if row else None


def persona_por_defecto():
    """A quién se asigna una tarea si no se indica nadie: el nombre con el que se registró el usuario actual
    (en los procesos de fondo, el del administrador principal).

    Solo sin usuarios todavía se usa PERSONA_POR_DEFECTO del .env.
    """
    usuario = _usuario.get()
    if usuario is None and id_admin_principal() is not None:
        usuario = obtener_usuario(id_admin_principal())
    if usuario:
        return usuario['nombre']
    return os.getenv('PERSONA_POR_DEFECTO', '').strip() or 'Sin asignar'


def es_persona_por_defecto(persona):
    """True si no merece la pena mostrar la persona (sin asignar o el propio usuario)."""
    return not persona or persona in ('Sin asignar', persona_por_defecto())


def build_task_payload(data, existing=None):
    existing = existing or {}

    nombre = (data.get('nombre') or existing.get('nombre') or '').strip()
    importancia = (data.get('importancia') or existing.get('importancia') or '').strip()
    fecha_limite = data.get('fecha_limite') if 'fecha_limite' in data else existing.get('fecha_limite') or ''
    fecha_limite = fecha_limite or ''
    hora_limite = data.get('hora_limite') if 'hora_limite' in data else existing.get('hora_limite') or ''
    hora_limite = (hora_limite or '')[:5] if fecha_limite else ''  # sin fecha no tiene sentido una hora
    status = (data.get('status') or existing.get('status') or 'Sin Empezar').strip() or 'Sin Empezar'
    fecha = (data.get('fecha') or existing.get('fecha') or date.today().strftime('%d/%m/%Y')).strip()
    persona = (data.get('persona') or existing.get('persona') or persona_por_defecto()).strip() or persona_por_defecto()

    if not nombre:
        raise DatosNoValidos('El nombre de la tarea es obligatorio')

    if 'grupo_id' in data:
        grupo_id = comprobar_grupo('tareas', data.get('grupo_id'), existing or None)
    else:
        grupo_id = existing.get('grupo_id')

    if not importancia:
        raise DatosNoValidos('La importancia de la tarea es obligatoria')

    carpeta_id = existing.get('carpeta_id')
    if 'carpeta_id' in data:
        carpeta = comprobar_carpeta(data.get('carpeta_id'))
        carpeta_id = carpeta['id'] if carpeta else None
        if carpeta and carpeta['grupo_id']:
            # Lo que está en una carpeta de grupo es de ese grupo
            grupo_id = comprobar_grupo('tareas', carpeta['grupo_id'], existing or None)
    elif carpeta_id and grupo_id != existing.get('grupo_id'):
        carpeta = obtener_carpeta(carpeta_id)
        if carpeta and carpeta['grupo_id'] and carpeta['grupo_id'] != grupo_id:
            carpeta_id = None  # ha dejado de ser de ese grupo: sale de su carpeta

    if hora_limite:
        try:
            datetime.strptime(hora_limite, '%H:%M')
        except ValueError as error:
            raise DatosNoValidos('Hora límite no válida (usa HH:MM)') from error

    return {
        'id': data.get('id') or existing.get('id') or uuid.uuid4().hex,
        'nombre': nombre,
        'importancia': importancia,
        'fecha_limite': fecha_limite,
        'hora_limite': hora_limite,
        'status': status,
        'fecha': fecha,
        'persona': persona,
        'grupo_id': grupo_id,
        'carpeta_id': carpeta_id,
        'visible_para': _visible_para(data, existing, grupo_id),
    }


def _visible_para(data, existing, grupo_id):
    """Quién más ve la tarea, como se guarda en la base de datos: '', 'todos' o ids de miembros del grupo."""
    if not grupo_id:
        return ''
    if 'visible_para' in data:
        pedido = data['visible_para']
    else:
        pedido = existing.get('visible_para') if existing.get('grupo_id') == grupo_id else []
    if pedido == 'todos':
        return 'todos'
    ids = {str(i) for i in pedido} if isinstance(pedido, (list, tuple)) else set()
    return ','.join(str(m['id']) for m in miembros_de(grupo_id) if str(m['id']) in ids)


def insert_task(data):
    task = build_task_payload(data)

    with get_db_connection() as connection:
        connection.execute(
            '''
            INSERT INTO tareas (id, nombre, importancia, fecha_limite, hora_limite, status, fecha, persona, usuario_id,
                                grupo_id, visible_para)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (*(task[campo] for campo in CAMPOS), id_dueno(), task['grupo_id'], task['visible_para']),
        )
        _poner_en_carpeta(connection, task['id'], task['carpeta_id'], task['grupo_id'])
        connection.commit()

    _anotar({'accion': 'borrar', 'tabla': 'tareas', 'id': task['id']})
    return fetch_task(task['id']) or task


def update_task(task_id, data):
    """Devuelve la tarea actualizada o None si no existe. Si con el cambio el usuario deja de verla (por
    ejemplo, se la pasa a otro), la devuelve con 'oculta'."""
    existing = fetch_task(task_id)
    if existing is None:
        return None

    task = build_task_payload(data, existing)
    _anotar_estado('tareas', task_id)
    condicion, parametros = _filtro_dueno('tareas')

    with get_db_connection() as connection:
        connection.execute(
            f'''
            UPDATE tareas
            SET nombre = ?, importancia = ?, fecha_limite = ?, hora_limite = ?, status = ?, fecha = ?, persona = ?,
                grupo_id = ?, visible_para = ?
            WHERE id = ? AND {condicion}
            ''',
            (
                task['nombre'],
                task['importancia'],
                task['fecha_limite'],
                task['hora_limite'],
                task['status'],
                task['fecha'],
                task['persona'],
                task['grupo_id'],
                task['visible_para'],
                task['id'],
                *parametros,
            ),
        )
        if task['carpeta_id'] != existing.get('carpeta_id'):
            _poner_en_carpeta(connection, task_id, task['carpeta_id'], task['grupo_id'])
        connection.commit()

    return fetch_task(task_id) or dict(_fetch_task_sin_permiso(task_id) or task, mia=False, oculta=True)


def delete_task(task_id):
    """Devuelve True si se ha borrado algo."""
    if fetch_task(task_id) is None:
        return False  # no existe o es de otro usuario
    _anotar_estado('tareas', task_id)
    condicion, parametros = _filtro_dueno('tareas')
    with get_db_connection() as connection:
        cursor = connection.execute(f'DELETE FROM tareas WHERE id = ? AND {condicion}', (task_id, *parametros))
        # Su sitio en las carpetas se queda, por si se deshace el borrado desde el bot (se limpia al arrancar)
        connection.commit()

    return cursor.rowcount > 0


# --- Carpetas de tareas ---------------------------------------------------------------
# Una carpeta es solo de quien la crea o de un grupo. En las personales cada usuario coloca sus tareas
# (una tarea está como mucho en una carpeta de cada usuario). Lo que está en una carpeta de grupo es del
# grupo: la carpeta la ven todos sus miembros, y sus tareas, quien diga _con_permiso.

MAX_CARPETAS = 50


def _id_carpetas():
    """Dueño de las carpetas: el usuario actual (0 si aún no hay usuarios)."""
    return id_dueno() or 0


def _carpetas_visibles():
    """(condición, parámetros): las carpetas personales del usuario y las de sus grupos que comparten tareas."""
    grupos, de_grupos = _de_mis_grupos('tareas', id_dueno())
    return f'((usuario_id = ? AND grupo_id IS NULL) OR {grupos})', [_id_carpetas(), *de_grupos]


# Columnas de una carpeta, con lo que puede ver y ha elegido ver en ella el usuario actual
# (tres parámetros: _id_carpetas() las tres veces)
_COLUMNAS_CARPETA = '''id, nombre, grupo_id, usuario_id,
    (SELECT s.solo_mias FROM carpeta_solo_mias s WHERE s.carpeta_id = carpetas.id AND s.usuario_id = ?) AS elegido,
    EXISTS (SELECT 1 FROM grupos g WHERE g.id = carpetas.grupo_id AND g.creado_por = ?) AS administro,
    EXISTS (SELECT 1 FROM grupo_solo_mias gs WHERE gs.grupo_id = carpetas.grupo_id AND gs.usuario_id = ?) AS grupo_solo_mias'''


def _carpeta_a_dict(fila):
    carpeta = dict(fila)
    carpeta['mia'] = carpeta.pop('usuario_id') == _id_carpetas()  # la ha creado el usuario actual
    # En las de grupo, todas sus tareas solo las ven el administrador del grupo y quien la creó, y pueden
    # elegir ver solo las suyas
    administro = carpeta.pop('administro')
    elegido, del_grupo = carpeta.pop('elegido'), bool(carpeta.pop('grupo_solo_mias') and administro)
    carpeta['ver_todas'] = bool(carpeta['grupo_id'] and (carpeta['mia'] or administro))
    # ver: 'grupo' (lo mismo que se ha elegido para el grupo), 'todas' o 'mias'; solo_mias: lo que resulta
    carpeta['ver'] = 'grupo' if elegido is None or not carpeta['ver_todas'] else ('mias' if elegido else 'todas')
    carpeta['solo_mias'] = bool(carpeta['ver_todas'] and (elegido if elegido is not None else del_grupo))
    return carpeta


def listar_carpetas():
    condicion, parametros = _carpetas_visibles()
    with get_db_connection() as connection:
        filas = connection.execute(
            f'SELECT {_COLUMNAS_CARPETA} FROM carpetas WHERE {condicion} ORDER BY nombre COLLATE NOCASE',
            (_id_carpetas(), _id_carpetas(), _id_carpetas(), *parametros)).fetchall()
    return [_carpeta_a_dict(f) for f in filas]


def obtener_carpeta(carpeta_id):
    condicion, parametros = _carpetas_visibles()
    with get_db_connection() as connection:
        fila = connection.execute(f'SELECT {_COLUMNAS_CARPETA} FROM carpetas WHERE id = ? AND {condicion}',
                                  (_id_carpetas(), _id_carpetas(), _id_carpetas(), carpeta_id, *parametros)).fetchone()
    return _carpeta_a_dict(fila) if fila else None


def _nombre_carpeta(nombre, grupo_id=None, excepto=None):
    """El nombre limpio. No puede repetirse entre las carpetas personales del usuario ni dentro de un grupo."""
    nombre = ' '.join((nombre or '').split())
    if not 1 <= len(nombre) <= 40:
        raise DatosNoValidos('Ponle a la carpeta un nombre de hasta 40 caracteres')
    if grupo_id:
        donde, parametros = 'grupo_id = ?', [grupo_id]
    else:
        donde, parametros = 'usuario_id = ? AND grupo_id IS NULL', [_id_carpetas()]
    with get_db_connection() as connection:
        repetida = connection.execute(
            f'SELECT 1 FROM carpetas WHERE {donde} AND nombre = ? COLLATE NOCASE AND id IS NOT ?',
            (*parametros, nombre, excepto)).fetchone()
    if repetida:
        raise DatosNoValidos(f'Ya hay una carpeta llamada «{nombre}» en ese grupo' if grupo_id
                             else f'Ya tienes una carpeta llamada «{nombre}»')
    return nombre


def _leer_grupo(grupo_id):
    return int(grupo_id) if str(grupo_id or '').strip().isdigit() else None


def crear_carpeta(nombre, grupo_id=None):
    """Crea una carpeta solo para el usuario actual o, con grupo_id, para un grupo suyo."""
    grupo_id = comprobar_grupo('tareas', _leer_grupo(grupo_id))
    nombre = _nombre_carpeta(nombre, grupo_id)
    with get_db_connection() as connection:
        creadas = connection.execute('SELECT COUNT(*) FROM carpetas WHERE usuario_id = ?', (_id_carpetas(),)).fetchone()[0]
    if creadas >= MAX_CARPETAS:
        raise DatosNoValidos(f'Como mucho puedes crear {MAX_CARPETAS} carpetas')
    with get_db_connection() as connection:
        cursor = connection.execute('INSERT INTO carpetas (usuario_id, nombre, grupo_id) VALUES (?, ?, ?)',
                                    (_id_carpetas(), nombre, grupo_id))
        connection.commit()
    return obtener_carpeta(cursor.lastrowid)


def cambiar_carpeta(carpeta_id, datos):
    """Cambia el nombre y para quién es la carpeta (datos: nombre y/o grupo_id). Devuelve la carpeta,
    o None si no existe o el usuario no la ve.

    Al pasarla a un grupo, todas sus tareas pasan a ser del grupo. Al volver a ser solo de quien la creó,
    las tareas suyas dejan de compartirse; las de los demás siguen en el grupo, fuera de la carpeta.
    """
    carpeta = obtener_carpeta(carpeta_id)
    if carpeta is None:
        return None
    grupo_id = carpeta['grupo_id']
    if 'grupo_id' in datos and _leer_grupo(datos.get('grupo_id')) != carpeta['grupo_id']:
        grupo_id = _leer_grupo(datos.get('grupo_id'))
        if carpeta['grupo_id'] and grupo_id:
            raise DatosNoValidos('Para pasarla a otro grupo, primero hazla solo tuya')
        if carpeta['grupo_id'] and not carpeta['mia']:
            raise DatosNoValidos('Solo quien creó la carpeta puede dejar de compartirla')
        comprobar_grupo('tareas', grupo_id)
    nombre = _nombre_carpeta(datos['nombre'] if 'nombre' in datos else carpeta['nombre'], grupo_id, excepto=carpeta_id)

    a_compartir = []
    if grupo_id and not carpeta['grupo_id']:
        # Sus tareas pasan al grupo (las que el usuario puede cambiar así; las demás salen de la carpeta)
        with get_db_connection() as connection:
            ids = [f[0] for f in connection.execute(
                'SELECT tarea_id FROM tarea_carpetas WHERE carpeta_id = ? AND usuario_id = ?', (carpeta_id, _id_carpetas()))]
        for tarea in filter(None, map(fetch_task, ids)):
            try:
                comprobar_grupo('tareas', grupo_id, tarea)
                a_compartir.append(tarea['id'])
            except DatosNoValidos:
                pass

    with get_db_connection() as connection:
        connection.execute('UPDATE carpetas SET nombre = ?, grupo_id = ? WHERE id = ?', (nombre, grupo_id, carpeta_id))
        if grupo_id and not carpeta['grupo_id']:
            for tarea_id in a_compartir:
                connection.execute('UPDATE tareas SET grupo_id = ?, carpeta_compartida = ? WHERE id = ?',
                                   (grupo_id, carpeta_id, tarea_id))
                connection.execute('DELETE FROM tarea_carpetas WHERE tarea_id = ?', (tarea_id,))
            connection.execute('DELETE FROM tarea_carpetas WHERE carpeta_id = ?', (carpeta_id,))
        elif carpeta['grupo_id'] and not grupo_id:
            mias = 'usuario_id = ? OR usuario_id IS NULL' if id_dueno() == id_admin_principal() else 'usuario_id = ?'
            for (tarea_id,) in connection.execute(
                    f'SELECT id FROM tareas WHERE carpeta_compartida = ? AND ({mias})', (carpeta_id, id_dueno())).fetchall():
                connection.execute('UPDATE tareas SET grupo_id = NULL WHERE id = ?', (tarea_id,))
                connection.execute('INSERT OR REPLACE INTO tarea_carpetas (tarea_id, usuario_id, carpeta_id) '
                                   'VALUES (?, ?, ?)', (tarea_id, _id_carpetas(), carpeta_id))
            connection.execute('UPDATE tareas SET carpeta_compartida = NULL WHERE carpeta_compartida = ?', (carpeta_id,))
        connection.commit()
    return obtener_carpeta(carpeta_id)


def ver_en_carpeta(carpeta_id, ver):
    """Qué ve el usuario actual en esa carpeta: 'todas', 'mias' o 'grupo' (lo mismo que en todo el grupo).
    Devuelve la carpeta, o None si no la ve."""
    carpeta = obtener_carpeta(carpeta_id)
    if carpeta is None:
        return None
    if ver not in ('todas', 'mias', 'grupo'):
        raise DatosNoValidos('Elige ver todas las tareas, solo las tuyas o lo mismo que en el grupo')
    if not carpeta['ver_todas']:
        raise DatosNoValidos('Solo el administrador del grupo y quien creó la carpeta pueden elegir qué tareas ver')
    with get_db_connection() as connection:
        if ver == 'grupo':
            connection.execute('DELETE FROM carpeta_solo_mias WHERE usuario_id = ? AND carpeta_id = ?',
                               (_id_carpetas(), carpeta_id))
        else:
            connection.execute('INSERT OR REPLACE INTO carpeta_solo_mias (usuario_id, carpeta_id, solo_mias) VALUES (?, ?, ?)',
                               (_id_carpetas(), carpeta_id, int(ver == 'mias')))
        connection.commit()
    return obtener_carpeta(carpeta_id)


def ver_en_grupo(grupo_id, solo_mias):
    """El administrador del grupo ve todas sus tareas o solo las suyas (las carpetas pueden decir otra cosa)."""
    grupo = obtener_grupo(grupo_id)
    yo = id_dueno()
    if grupo is None or not es_admin_de_grupo(grupo, yo):
        raise DatosNoValidos('Solo el administrador del grupo puede elegir ver todas sus tareas o solo las suyas')
    with get_db_connection() as connection:
        connection.execute('INSERT OR IGNORE INTO grupo_solo_mias (usuario_id, grupo_id) VALUES (?, ?)' if solo_mias
                           else 'DELETE FROM grupo_solo_mias WHERE usuario_id = ? AND grupo_id = ?', (yo, grupo_id))
        connection.commit()


def grupos_solo_mias():
    """Ids de los grupos en los que el usuario actual ha elegido ver solo sus tareas."""
    with get_db_connection() as connection:
        return {f[0] for f in connection.execute('SELECT grupo_id FROM grupo_solo_mias WHERE usuario_id = ?', (id_dueno(),))}


def borrar_carpeta(carpeta_id):
    """Borra la carpeta; sus tareas se quedan, sin carpeta (y las de un grupo, en el grupo).
    Devuelve False si no existe."""
    if obtener_carpeta(carpeta_id) is None:
        return False
    with get_db_connection() as connection:
        connection.execute('DELETE FROM tarea_carpetas WHERE carpeta_id = ?', (carpeta_id,))
        connection.execute('UPDATE tareas SET carpeta_compartida = NULL WHERE carpeta_compartida = ?', (carpeta_id,))
        connection.execute('DELETE FROM carpeta_solo_mias WHERE carpeta_id = ?', (carpeta_id,))
        connection.execute('DELETE FROM carpetas WHERE id = ?', (carpeta_id,))
        connection.commit()
    return True


def comprobar_carpeta(carpeta_id):
    """La carpeta (que ve el usuario actual) en la que se quiere poner una tarea, o None para ninguna."""
    if carpeta_id in (None, ''):
        return None
    carpeta = obtener_carpeta(int(carpeta_id)) if str(carpeta_id).strip().isdigit() else None
    if carpeta is None:
        raise DatosNoValidos('Esa carpeta no existe')
    return carpeta


def _poner_en_carpeta(connection, tarea_id, carpeta_id, grupo_id):
    """Coloca la tarea en la carpeta: si es de grupo, para todos; si es personal, solo para el usuario actual."""
    fila = connection.execute('SELECT grupo_id FROM carpetas WHERE id = ?', (carpeta_id,)).fetchone() if carpeta_id else None
    if fila and fila['grupo_id'] and fila['grupo_id'] == grupo_id:
        connection.execute('UPDATE tareas SET carpeta_compartida = ? WHERE id = ?', (carpeta_id, tarea_id))
        connection.execute('DELETE FROM tarea_carpetas WHERE tarea_id = ?', (tarea_id,))
        return
    connection.execute('UPDATE tareas SET carpeta_compartida = NULL WHERE id = ?', (tarea_id,))
    connection.execute('DELETE FROM tarea_carpetas WHERE tarea_id = ? AND usuario_id = ?', (tarea_id, _id_carpetas()))
    if fila and not fila['grupo_id']:
        connection.execute('INSERT INTO tarea_carpetas (tarea_id, usuario_id, carpeta_id) VALUES (?, ?, ?)',
                           (tarea_id, _id_carpetas(), carpeta_id))


# --- Notas --------------------------------------------------------------------------------
# De texto libre o listas (como la de la compra) cuyos elementos se tachan al pulsarlos.
# Se ven y se cambian igual que las tareas: las del usuario y las compartidas en sus grupos.

TIPOS_NOTA = ('texto', 'lista', 'tabla')
MAX_NOTAS = 500
MAX_ELEMENTOS = 300
MAX_TITULO_NOTA = 80
MAX_CONTENIDO_NOTA = 20000
# Tablas (como una hoja de Excel): filas x columnas de texto; las fórmulas (=SUMA(B2:B5)) se calculan en la web
MAX_FILAS_TABLA = 200
MAX_COLUMNAS_TABLA = 26
MAX_CELDA = 500
TABLA_NUEVA = {'filas': [['', '', ''] for _ in range(4)], 'encabezado': True}


def _tabla(valor):
    """Contenido de una nota de tabla: JSON {'filas': [[celda, …], …], 'encabezado': bool} limpio y validado."""
    try:
        datos = json.loads(valor) if isinstance(valor, str) else valor
    except ValueError as error:
        raise DatosNoValidos('La tabla no es válida') from error
    filas = datos.get('filas') if isinstance(datos, dict) else None
    if not isinstance(filas, list) or not filas or not all(isinstance(f, list) for f in filas):
        raise DatosNoValidos('La tabla no es válida')
    if len(filas) > MAX_FILAS_TABLA:
        raise DatosNoValidos(f'Una tabla puede tener como mucho {MAX_FILAS_TABLA} filas')
    columnas = max(len(f) for f in filas)
    if not 1 <= columnas <= MAX_COLUMNAS_TABLA:
        raise DatosNoValidos(f'Una tabla puede tener como mucho {MAX_COLUMNAS_TABLA} columnas')
    limpias = []
    for fila in filas:
        celdas = ['' if c is None else str(c) if isinstance(c, (str, int, float)) else None for c in fila]
        if None in celdas:
            raise DatosNoValidos('La tabla no es válida')
        if any(len(c) > MAX_CELDA for c in celdas):
            raise DatosNoValidos(f'Cada celda puede tener como mucho {MAX_CELDA} caracteres')
        limpias.append(celdas + [''] * (columnas - len(celdas)))  # todas las filas con las mismas columnas
    return json.dumps({'filas': limpias, 'encabezado': bool(datos.get('encabezado', True))}, ensure_ascii=False)


def _contenido_nota(tipo, valor):
    if tipo == 'texto':
        return _texto_nota(valor, MAX_CONTENIDO_NOTA, 'El texto')
    if tipo == 'tabla':
        return _tabla(valor if valor not in (None, '') else TABLA_NUEVA)
    return ''
MAX_ELEMENTO = 200


def _elementos_de(connection, nota_ids):
    elementos = {i: [] for i in nota_ids}
    if nota_ids:
        filas = connection.execute(
            f'SELECT id, nota_id, texto, hecho FROM nota_elementos WHERE nota_id IN ({",".join("?" * len(nota_ids))}) '
            'ORDER BY orden, id', list(nota_ids)).fetchall()
        for fila in filas:
            elementos[fila['nota_id']].append({'id': fila['id'], 'texto': fila['texto'], 'hecho': bool(fila['hecho'])})
    return elementos


def _nota_a_dict(fila, elementos):
    nota = dict(fila)
    nota['fijada'] = bool(nota['fijada'])
    nota['elementos'] = elementos if nota['tipo'] == 'lista' else []
    return nota


def listar_notas():
    """Las notas que ve el usuario actual: fijadas primero y luego las cambiadas más recientemente."""
    condicion, parametros = _filtro_dueno('notas')
    with get_db_connection() as connection:
        filas = connection.execute(
            f'SELECT id, titulo, tipo, contenido, fijada, grupo_id, usuario_id, creado_en, actualizado_en FROM notas '
            f'WHERE {condicion} ORDER BY fijada DESC, actualizado_en DESC, id DESC', parametros).fetchall()
        elementos = _elementos_de(connection, [f['id'] for f in filas])
    return [_nota_a_dict(f, elementos[f['id']]) for f in filas]


def obtener_nota(nota_id):
    condicion, parametros = _filtro_dueno('notas')
    with get_db_connection() as connection:
        fila = connection.execute(
            f'SELECT id, titulo, tipo, contenido, fijada, grupo_id, usuario_id, creado_en, actualizado_en FROM notas '
            f'WHERE id = ? AND {condicion}', (nota_id, *parametros)).fetchone()
        if fila is None:
            return None
        return _nota_a_dict(fila, _elementos_de(connection, [fila['id']])[fila['id']])


def _texto_nota(valor, maximo, que):
    texto = (valor or '') if isinstance(valor, str) else ''
    if len(texto) > maximo:
        raise DatosNoValidos(f'{que} es demasiado largo (máximo {maximo} caracteres)')
    return texto


def crear_nota(datos):
    tipo = datos.get('tipo')
    if tipo not in TIPOS_NOTA:
        raise DatosNoValidos('Elige si la nota es de texto libre, una lista o una tabla')
    titulo = _texto_nota(datos.get('titulo'), MAX_TITULO_NOTA, 'El título').strip()
    contenido = _contenido_nota(tipo, datos.get('contenido'))
    grupo_id = comprobar_grupo('notas', datos.get('grupo_id'))
    condicion, parametros = _filtro_dueno('notas')
    with get_db_connection() as connection:
        if connection.execute(f'SELECT COUNT(*) FROM notas WHERE {condicion}', parametros).fetchone()[0] >= MAX_NOTAS:
            raise DatosNoValidos(f'Como mucho puedes tener {MAX_NOTAS} notas')
        cursor = connection.execute(
            'INSERT INTO notas (usuario_id, grupo_id, titulo, tipo, contenido) VALUES (?, ?, ?, ?, ?)',
            (id_dueno(), grupo_id, titulo, tipo, contenido))
        connection.commit()
    return obtener_nota(cursor.lastrowid)


def cambiar_nota(nota_id, datos):
    """Cambia título, texto, si está fijada o con quién se comparte. None si no existe (o no la ve)."""
    nota = obtener_nota(nota_id)
    if nota is None:
        return None
    titulo = _texto_nota(datos['titulo'], MAX_TITULO_NOTA, 'El título').strip() if 'titulo' in datos else nota['titulo']
    contenido = nota['contenido']
    if 'contenido' in datos and nota['tipo'] in ('texto', 'tabla'):
        contenido = _contenido_nota(nota['tipo'], datos['contenido'])
    fijada = bool(datos['fijada']) if 'fijada' in datos else nota['fijada']
    grupo_id = comprobar_grupo('notas', datos.get('grupo_id'), nota) if 'grupo_id' in datos else nota['grupo_id']
    with get_db_connection() as connection:
        connection.execute(
            'UPDATE notas SET titulo = ?, contenido = ?, fijada = ?, grupo_id = ?, actualizado_en = CURRENT_TIMESTAMP '
            'WHERE id = ?', (titulo, contenido, int(fijada), grupo_id, nota_id))
        connection.commit()
    return obtener_nota(nota_id)


def borrar_nota(nota_id):
    if obtener_nota(nota_id) is None:
        return False
    with get_db_connection() as connection:
        connection.execute('DELETE FROM nota_elementos WHERE nota_id = ?', (nota_id,))
        connection.execute('DELETE FROM notas WHERE id = ?', (nota_id,))
        connection.commit()
    return True


def _lista(nota_id):
    nota = obtener_nota(nota_id)
    if nota is None or nota['tipo'] != 'lista':
        return None
    return nota


def _tocar_nota(connection, nota_id):
    connection.execute('UPDATE notas SET actualizado_en = CURRENT_TIMESTAMP WHERE id = ?', (nota_id,))


def anadir_elementos(nota_id, textos):
    """Añade elementos al final de una lista (uno por línea si se pega varios). None si no es una lista suya."""
    nota = _lista(nota_id)
    if nota is None:
        return None
    nuevos = [t.strip() for texto in textos for t in str(texto or '').splitlines() if t.strip()]
    if not nuevos:
        raise DatosNoValidos('Escribe algo para añadir a la lista')
    if any(len(t) > MAX_ELEMENTO for t in nuevos):
        raise DatosNoValidos(f'Cada elemento puede tener como mucho {MAX_ELEMENTO} caracteres')
    if len(nota['elementos']) + len(nuevos) > MAX_ELEMENTOS:
        raise DatosNoValidos(f'Una lista puede tener como mucho {MAX_ELEMENTOS} elementos')
    with get_db_connection() as connection:
        orden = connection.execute('SELECT COALESCE(MAX(orden), 0) FROM nota_elementos WHERE nota_id = ?',
                                   (nota_id,)).fetchone()[0]
        for i, texto in enumerate(nuevos, start=1):
            connection.execute('INSERT INTO nota_elementos (nota_id, texto, orden) VALUES (?, ?, ?)',
                               (nota_id, texto, orden + i))
        _tocar_nota(connection, nota_id)
        connection.commit()
    return obtener_nota(nota_id)


def cambiar_elemento(nota_id, elemento_id, datos):
    """Tacha/destacha (hecho) o cambia el texto de un elemento. None si no existe."""
    nota = _lista(nota_id)
    if nota is None or not any(e['id'] == elemento_id for e in nota['elementos']):
        return None
    cambios, parametros = [], []
    if 'texto' in datos:
        texto = str(datos['texto'] or '').strip()
        if not texto:
            raise DatosNoValidos('El elemento no puede quedar vacío')
        if len(texto) > MAX_ELEMENTO:
            raise DatosNoValidos(f'Cada elemento puede tener como mucho {MAX_ELEMENTO} caracteres')
        cambios.append('texto = ?')
        parametros.append(texto)
    if 'hecho' in datos:
        cambios.append('hecho = ?')
        parametros.append(int(bool(datos['hecho'])))
    if cambios:
        with get_db_connection() as connection:
            connection.execute(f'UPDATE nota_elementos SET {", ".join(cambios)} WHERE id = ? AND nota_id = ?',
                               (*parametros, elemento_id, nota_id))
            _tocar_nota(connection, nota_id)
            connection.commit()
    return obtener_nota(nota_id)


def borrar_elemento(nota_id, elemento_id):
    nota = _lista(nota_id)
    if nota is None or not any(e['id'] == elemento_id for e in nota['elementos']):
        return None
    with get_db_connection() as connection:
        connection.execute('DELETE FROM nota_elementos WHERE id = ? AND nota_id = ?', (elemento_id, nota_id))
        _tocar_nota(connection, nota_id)
        connection.commit()
    return obtener_nota(nota_id)


def ordenar_lista(nota_id, accion):
    """'desmarcar': quita todas las tachaduras (para reutilizar la lista); 'limpiar': borra lo tachado."""
    nota = _lista(nota_id)
    if nota is None:
        return None
    with get_db_connection() as connection:
        if accion == 'desmarcar':
            connection.execute('UPDATE nota_elementos SET hecho = 0 WHERE nota_id = ?', (nota_id,))
        elif accion == 'limpiar':
            connection.execute('DELETE FROM nota_elementos WHERE nota_id = ? AND hecho = 1', (nota_id,))
        else:
            raise DatosNoValidos('Acción no válida')
        _tocar_nota(connection, nota_id)
        connection.commit()
    return obtener_nota(nota_id)


# --- WhatsApp -----------------------------------------------------------------

def marcar_procesado(wa_id):
    """Registra el ID del mensaje. Devuelve False si ya se había procesado."""
    with get_db_connection() as connection:
        try:
            connection.execute('INSERT INTO whatsapp_procesados (wa_id) VALUES (?)', (wa_id,))
            connection.commit()
        except sqlite3.IntegrityError:
            return False

    return True


def guardar_mensaje(telefono, rol, contenido):
    with get_db_connection() as connection:
        connection.execute(
            'INSERT INTO whatsapp_mensajes (telefono, rol, contenido) VALUES (?, ?, ?)',
            (telefono, rol, contenido),
        )
        connection.commit()


def historial(telefono, limite=20):
    """Últimos mensajes de la conversación, del más antiguo al más reciente."""
    with get_db_connection() as connection:
        rows = connection.execute(
            '''
            SELECT rol, contenido FROM whatsapp_mensajes
            WHERE telefono = ?
            ORDER BY id DESC
            LIMIT ?
            ''',
            (telefono, limite),
        ).fetchall()

    mensajes = [{'role': row['rol'], 'content': row['contenido']} for row in reversed(rows)]

    # La API exige que la conversación empiece por un mensaje del usuario
    while mensajes and mensajes[0]['role'] != 'user':
        mensajes.pop(0)

    return mensajes


def guardar_pendiente(telefono, accion):
    with get_db_connection() as connection:
        connection.execute(
            'INSERT OR REPLACE INTO whatsapp_pendiente (telefono, accion) VALUES (?, ?)',
            (telefono, json.dumps(accion, ensure_ascii=False)),
        )
        connection.commit()


def recuperar_pendiente(telefono, minutos=15):
    """Devuelve y borra la acción pendiente, si no ha caducado."""
    with get_db_connection() as connection:
        row = connection.execute(
            '''
            SELECT accion FROM whatsapp_pendiente
            WHERE telefono = ? AND creado_en >= datetime('now', ?)
            ''',
            (telefono, f'-{minutos} minutes'),
        ).fetchone()
        connection.execute('DELETE FROM whatsapp_pendiente WHERE telefono = ?', (telefono,))
        connection.commit()

    return json.loads(row['accion']) if row else None


# --- Recordatorios --------------------------------------------------------------
# "cuando" se guarda como hora local 'AAAA-MM-DD HH:MM' (el contenedor usa TZ=Europe/Madrid)

def crear_recordatorio(destino, texto, cuando, grupo_id=None):
    with get_db_connection() as connection:
        cursor = connection.execute(
            'INSERT INTO recordatorios (destino, texto, cuando, grupo_id) VALUES (?, ?, ?, ?)',
            (destino, texto, cuando.strftime('%Y-%m-%d %H:%M'), grupo_id),
        )
        connection.commit()
    _anotar({'accion': 'borrar', 'tabla': 'recordatorios', 'id': cursor.lastrowid})
    return cursor.lastrowid


def _de_estos_chats(destinos):
    """(condición, parámetros): recordatorios de esos chats o de los grupos del usuario actual."""
    destinos = [destinos] if isinstance(destinos, str) else list(destinos)
    condiciones = [f'destino IN ({", ".join("?" * len(destinos))})'] if destinos else []
    parametros = list(destinos)
    grupos, de_grupos = _de_mis_grupos('recordatorios')
    if de_grupos:
        condiciones.append(grupos)
        parametros += de_grupos
    return '(' + (' OR '.join(condiciones) or '0') + ')', parametros


def recordatorios_pendientes(destinos):
    """Recordatorios pendientes de uno o varios chats (p. ej. el WhatsApp y el Telegram de una persona)
    y los de sus grupos."""
    condicion, parametros = _de_estos_chats(destinos)
    with get_db_connection() as connection:
        rows = connection.execute(
            f"SELECT id, destino, texto, cuando, grupo_id FROM recordatorios WHERE {condicion} "
            "AND estado = 'pendiente' ORDER BY cuando",
            parametros,
        ).fetchall()
    return [dict(row) for row in rows]


def recordatorios_vencidos(ahora):
    with get_db_connection() as connection:
        rows = connection.execute(
            "SELECT id, destino, texto, cuando, intentos, grupo_id FROM recordatorios "
            "WHERE estado = 'pendiente' AND cuando <= ? ORDER BY cuando",
            (ahora.strftime('%Y-%m-%d %H:%M'),),
        ).fetchall()
    return [dict(row) for row in rows]


def actualizar_recordatorio(recordatorio_id, estado, intentos=None):
    _anotar_estado('recordatorios', recordatorio_id)
    with get_db_connection() as connection:
        if intentos is None:
            connection.execute('UPDATE recordatorios SET estado = ? WHERE id = ?', (estado, recordatorio_id))
        else:
            connection.execute('UPDATE recordatorios SET estado = ?, intentos = ? WHERE id = ?',
                               (estado, intentos, recordatorio_id))
        connection.commit()


def ultimo_mensaje_usuario(telefono):
    """Fecha (UTC, texto) del último mensaje que escribió el usuario, o None."""
    with get_db_connection() as connection:
        row = connection.execute(
            "SELECT MAX(creado_en) AS ultimo FROM whatsapp_mensajes WHERE telefono = ? AND rol = 'user'",
            (telefono,),
        ).fetchone()
    return row['ultimo'] if row else None


def listar_recordatorios(destinos=None, dias_historial=30):
    """Pendientes primero (por fecha) y después los enviados o fallidos de los últimos días.

    Con destinos, solo los de esos chats (los de un usuario) y los de sus grupos.
    """
    filtro, parametros = '', []
    if destinos is not None:
        condicion, parametros = _de_estos_chats(destinos)
        filtro = f'AND {condicion}'
    with get_db_connection() as connection:
        rows = connection.execute(
            f'''
            SELECT id, destino, texto, cuando, estado, grupo_id FROM recordatorios
            WHERE (estado = 'pendiente'
               OR (estado IN ('enviado', 'error') AND cuando >= strftime('%Y-%m-%d %H:%M', 'now', 'localtime', ?)))
               {filtro}
            ORDER BY CASE estado WHEN 'pendiente' THEN 0 ELSE 1 END,
                     CASE estado WHEN 'pendiente' THEN cuando END ASC,
                     cuando DESC
            ''',
            (f'-{dias_historial} days', *parametros),
        ).fetchall()
    return [dict(row) for row in rows]


def obtener_recordatorio(recordatorio_id):
    with get_db_connection() as connection:
        row = connection.execute(
            'SELECT id, destino, texto, cuando, estado, grupo_id FROM recordatorios WHERE id = ?',
            (recordatorio_id,),
        ).fetchone()
    return dict(row) if row else None


_SIN_CAMBIO = object()


def editar_recordatorio(recordatorio_id, texto, cuando, destino=None, grupo_id=_SIN_CAMBIO):
    """Cambia texto, hora y (si se indican) el chat y el grupo; vuelve a dejarlo pendiente para la nueva hora."""
    _anotar_estado('recordatorios', recordatorio_id)
    with get_db_connection() as connection:
        connection.execute(
            "UPDATE recordatorios SET texto = ?, cuando = ?, destino = COALESCE(?, destino), estado = 'pendiente', "
            'intentos = 0 WHERE id = ?',
            (texto, cuando.strftime('%Y-%m-%d %H:%M'), destino, recordatorio_id),
        )
        if grupo_id is not _SIN_CAMBIO:
            connection.execute('UPDATE recordatorios SET grupo_id = ? WHERE id = ?', (grupo_id, recordatorio_id))
        connection.commit()


# --- Eventos ----------------------------------------------------------------------

CAMPOS_EVENTO = ('titulo', 'categoria', 'fecha', 'hora_inicio', 'hora_fin', 'repeticion', 'hasta', 'fecha_fin')


def _filtro_dueno(tipo):
    """(condición SQL, parámetros) para quedarse con las tareas o eventos que ve el usuario actual:
    los suyos y los compartidos en sus grupos que comparten ese tipo ('tareas' o 'eventos').

    Sin usuarios creados todavía no se filtra nada (como antes de existir el inicio de sesión).
    Lo que no tiene dueño es del administrador principal.
    """
    dueno = id_dueno()
    if dueno is None:
        return '1', ()
    if dueno == id_admin_principal():
        propio, parametros = '(usuario_id = ? OR usuario_id IS NULL)', [dueno]
    else:
        propio, parametros = 'usuario_id = ?', [dueno]
    grupos, de_grupos = _de_mis_grupos(tipo, dueno)
    return f'({propio} OR {grupos})', [*parametros, *de_grupos]


def listar_eventos():
    condicion, parametros = _filtro_dueno('eventos')
    with get_db_connection() as connection:
        rows = connection.execute(
            f'SELECT id, {", ".join(CAMPOS_EVENTO)}, persona, grupo_id, usuario_id FROM eventos WHERE {condicion} ORDER BY fecha, hora_inicio',
            parametros,
        ).fetchall()
    return [dict(row) for row in rows]


def obtener_evento(evento_id):
    condicion, parametros = _filtro_dueno('eventos')
    with get_db_connection() as connection:
        row = connection.execute(
            f'SELECT id, {", ".join(CAMPOS_EVENTO)}, persona, grupo_id, usuario_id FROM eventos WHERE id = ? AND {condicion}',
            (evento_id, *parametros),
        ).fetchone()
    return dict(row) if row else None


def guardar_evento(datos, evento_id=None):
    """Crea el evento (sin id) o lo sobrescribe. Devuelve su id.

    Con 'grupo_id' en los datos también cambia el grupo; sin él, lo deja como estaba (o sin grupo, si es nuevo).
    Igual con 'persona' (el encargado): lo que llega de Google no lo trae y no lo borra.
    """
    campos = CAMPOS_EVENTO + tuple(c for c in ('persona', 'grupo_id') if c in datos)
    valores = tuple(datos.get(campo, '') if campo == 'fecha_fin' else datos[campo] for campo in campos)
    if evento_id is not None:
        _anotar_estado('eventos', evento_id)
    condicion, parametros = _filtro_dueno('eventos')
    with get_db_connection() as connection:
        if evento_id is None:
            cursor = connection.execute(
                f'INSERT INTO eventos ({", ".join(campos)}, usuario_id) '
                f'VALUES ({", ".join("?" * len(campos))}, ?)',
                (*valores, id_dueno()),
            )
            evento_id = cursor.lastrowid
            _anotar({'accion': 'borrar', 'tabla': 'eventos', 'id': evento_id})
        else:
            connection.execute(
                f'UPDATE eventos SET {", ".join(f"{c} = ?" for c in campos)} WHERE id = ? AND {condicion}',
                (*valores, evento_id, *parametros),
            )
        connection.commit()
    return evento_id


def borrar_evento(evento_id):
    if obtener_evento(evento_id) is None:
        return False  # no existe o es de otro usuario
    _anotar_estado('eventos', evento_id)
    condicion, parametros = _filtro_dueno('eventos')
    with get_db_connection() as connection:
        cursor = connection.execute(f'DELETE FROM eventos WHERE id = ? AND {condicion}', (evento_id, *parametros))
        connection.commit()
    return cursor.rowcount > 0


def recordatorios_en_rango(destinos, desde, hasta):
    """Recordatorios pendientes de uno o varios chats entre dos fechas (ambas incluidas)."""
    return [r for r in recordatorios_pendientes(destinos) if desde.isoformat() <= r['cuando'][:10] <= hasta.isoformat()]


def anadir_excepcion(evento_id, fecha):
    """Quita un día concreto de un evento que se repite."""
    _anotar_estado('eventos', evento_id)
    with get_db_connection() as connection:
        connection.execute('INSERT OR IGNORE INTO evento_excepciones (evento_id, fecha) VALUES (?, ?)',
                           (evento_id, fecha.isoformat()))
        connection.commit()


def excepciones_por_evento():
    """{evento_id: {'AAAA-MM-DD', ...}} con los días quitados de cada serie."""
    with get_db_connection() as connection:
        rows = connection.execute('SELECT evento_id, fecha FROM evento_excepciones').fetchall()
    resultado = {}
    for row in rows:
        resultado.setdefault(row['evento_id'], set()).add(row['fecha'])
    return resultado


# --- Ajustes y vínculos con Google Calendar ------------------------------------------

def leer_ajuste(clave, defecto=None):
    with get_db_connection() as connection:
        row = connection.execute('SELECT valor FROM ajustes WHERE clave = ?', (clave,)).fetchone()
    return row['valor'] if row else defecto


def guardar_ajuste(clave, valor):
    with get_db_connection() as connection:
        if valor is None:
            connection.execute('DELETE FROM ajustes WHERE clave = ?', (clave,))
        else:
            connection.execute('INSERT OR REPLACE INTO ajustes (clave, valor) VALUES (?, ?)', (clave, str(valor)))
        connection.commit()


# Los vínculos con Google son del usuario actual: cada uno sincroniza con su propia cuenta

def dueno_google():
    """Usuario cuya sincronización con Google se está haciendo (0 si aún no hay usuarios)."""
    return id_dueno() or 0


def vinculos(tipo=None):
    with get_db_connection() as connection:
        if tipo:
            rows = connection.execute('SELECT * FROM google_vinculos WHERE usuario_id = ? AND tipo = ?',
                                      (dueno_google(), tipo)).fetchall()
        else:
            rows = connection.execute('SELECT * FROM google_vinculos WHERE usuario_id = ?', (dueno_google(),)).fetchall()
    return [dict(row) for row in rows]


def vinculo_por_google(google_id):
    with get_db_connection() as connection:
        row = connection.execute('SELECT * FROM google_vinculos WHERE usuario_id = ? AND google_id = ?',
                                 (dueno_google(), google_id)).fetchone()
    return dict(row) if row else None


def guardar_vinculo(tipo, local_id, google_id, firma, google_updated, cal=None):
    """Guarda el vínculo. Sin `cal` se conserva el calendario que ya tuviera (o 'Otro')."""
    usuario_id = dueno_google()
    with get_db_connection() as connection:
        if cal is None:
            fila = connection.execute('SELECT cal FROM google_vinculos WHERE usuario_id = ? AND '
                                      '(google_id = ? OR (tipo = ? AND local_id = ?))',
                                      (usuario_id, google_id, tipo, str(local_id))).fetchone()
            cal = fila['cal'] if fila else 'Otro'
        connection.execute('DELETE FROM google_vinculos WHERE usuario_id = ? AND google_id = ? AND NOT (tipo = ? AND local_id = ?)',
                           (usuario_id, google_id, tipo, str(local_id)))
        connection.execute(
            'INSERT OR REPLACE INTO google_vinculos (usuario_id, tipo, local_id, google_id, firma, google_updated, cal) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (usuario_id, tipo, str(local_id), google_id, firma, google_updated, cal),
        )
        connection.commit()


def borrar_vinculo(tipo, local_id):
    with get_db_connection() as connection:
        connection.execute('DELETE FROM google_vinculos WHERE usuario_id = ? AND tipo = ? AND local_id = ?',
                           (dueno_google(), tipo, str(local_id)))
        connection.commit()


def olvidar_google(usuario_id):
    """Quita el permiso de Google de un usuario con todo lo de su sincronización (vínculos, calendarios y los
    otros calendarios que veía)."""
    with get_db_connection() as connection:
        connection.execute('DELETE FROM google_cuentas WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM google_vinculos WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM google_externos WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM eventos_externos WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM ajustes WHERE clave LIKE ? OR clave LIKE ? OR clave = ?',
                           (f'google_cal:{usuario_id}:%', f'google_sync_token:{usuario_id}:%',
                            f'google_permisos:{usuario_id}'))
        connection.commit()


# --- Otros calendarios de Google (solo para verlos) --------------------------------------------

def externos_elegidos(usuario_id):
    """[{cal_id, nombre, color}] que el usuario ha elegido ver."""
    with get_db_connection() as connection:
        filas = connection.execute('SELECT cal_id, nombre, color FROM google_externos WHERE usuario_id = ? '
                                   'ORDER BY nombre COLLATE NOCASE', (usuario_id,)).fetchall()
    return [dict(f) for f in filas]


def elegir_externos(usuario_id, calendarios):
    """Guarda qué otros calendarios ve (lista de {cal_id, nombre, color}) y olvida los eventos de los que quita."""
    ids = {c['cal_id'] for c in calendarios}
    with get_db_connection() as connection:
        connection.execute('DELETE FROM google_externos WHERE usuario_id = ?', (usuario_id,))
        connection.executemany('INSERT INTO google_externos (usuario_id, cal_id, nombre, color) VALUES (?, ?, ?, ?)',
                               [(usuario_id, c['cal_id'], c['nombre'], c.get('color', '')) for c in calendarios])
        antiguos = [f[0] for f in connection.execute(
            'SELECT DISTINCT cal_id FROM eventos_externos WHERE usuario_id = ?', (usuario_id,)).fetchall()]
        for cal_id in antiguos:
            if cal_id not in ids:
                connection.execute('DELETE FROM eventos_externos WHERE usuario_id = ? AND cal_id = ?', (usuario_id, cal_id))
        connection.commit()


def guardar_eventos_externos(usuario_id, cal_id, lista):
    """Sustituye los eventos guardados de un calendario externo por los que se acaban de traer."""
    with get_db_connection() as connection:
        connection.execute('DELETE FROM eventos_externos WHERE usuario_id = ? AND cal_id = ?', (usuario_id, cal_id))
        connection.executemany(
            'INSERT INTO eventos_externos (usuario_id, cal_id, uid, titulo, fecha, fecha_fin, hora_inicio, hora_fin, '
            'enlace, cumple) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            [(usuario_id, cal_id, e['uid'], e['titulo'], e['fecha'], e.get('fecha_fin', ''), e.get('hora_inicio', ''),
              e.get('hora_fin', ''), e.get('enlace', ''), int(bool(e.get('cumple')))) for e in lista])
        connection.commit()


def eventos_externos_en(usuario_id, desde, hasta):
    """Los eventos de sus otros calendarios que tocan esos días (también los de varios días que empezaron antes)."""
    with get_db_connection() as connection:
        filas = connection.execute(
            'SELECT e.*, g.nombre AS calendario, g.color FROM eventos_externos e '
            'JOIN google_externos g ON g.usuario_id = e.usuario_id AND g.cal_id = e.cal_id '
            "WHERE e.usuario_id = ? AND e.fecha <= ? AND (CASE WHEN e.fecha_fin = '' THEN e.fecha ELSE e.fecha_fin END) >= ?",
            (usuario_id, hasta, desde)).fetchall()
    return [dict(f) for f in filas]


def guardar_google(usuario_id, client_id, token_cifrado):
    with get_db_connection() as connection:
        connection.execute('INSERT OR REPLACE INTO google_cuentas (usuario_id, client_id, token_cifrado, conectado_en) '
                           'VALUES (?, ?, ?, ?)', (usuario_id, client_id, token_cifrado,
                                                   datetime.now().isoformat(timespec='seconds')))
        connection.commit()


def google_de(usuario_id):
    with get_db_connection() as connection:
        fila = connection.execute('SELECT * FROM google_cuentas WHERE usuario_id = ?', (usuario_id,)).fetchone()
    return dict(fila) if fila else None


def usuarios_con_google():
    with get_db_connection() as connection:
        return [f[0] for f in connection.execute('SELECT usuario_id FROM google_cuentas')]


# --- Cuentas de correo de cada usuario --------------------------------------------------------

def correo_cuentas(usuario_id=None):
    """Las cuentas de un usuario (o de todos, con usuario_id=None), con la contraseña aún cifrada."""
    with get_db_connection() as connection:
        if usuario_id is None:
            filas = connection.execute('SELECT * FROM correo_cuentas ORDER BY id').fetchall()
        else:
            filas = connection.execute('SELECT * FROM correo_cuentas WHERE usuario_id = ? ORDER BY id',
                                       (usuario_id,)).fetchall()
    return [dict(f) for f in filas]


def crear_correo_cuenta(usuario_id, nombre, direccion, clave_cifrada, servidor, puerto=993, usuario_imap=''):
    with get_db_connection() as connection:
        cursor = connection.execute(
            'INSERT INTO correo_cuentas (usuario_id, nombre, direccion, clave_cifrada, servidor, puerto, usuario_imap) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)', (usuario_id, nombre, direccion, clave_cifrada, servidor, puerto, usuario_imap))
        connection.commit()
    return cursor.lastrowid


def borrar_correo_cuenta(usuario_id, cuenta_id):
    """True si se ha borrado (solo puede borrar las suyas)."""
    with get_db_connection() as connection:
        cursor = connection.execute('DELETE FROM correo_cuentas WHERE id = ? AND usuario_id = ?', (cuenta_id, usuario_id))
        connection.commit()
    return cursor.rowcount > 0


# --- Conectar Telegram con un botón -----------------------------------------------------------

def crear_codigo_telegram(usuario_id, codigo_hash, caduca):
    with get_db_connection() as connection:
        connection.execute('DELETE FROM telegram_codigos WHERE usuario_id = ? OR caduca < ?',
                           (usuario_id, datetime.now().isoformat(timespec='seconds')))
        connection.execute('INSERT INTO telegram_codigos (codigo_hash, usuario_id, caduca) VALUES (?, ?, ?)',
                           (codigo_hash, usuario_id, caduca.isoformat(timespec='seconds')))
        connection.commit()


def usar_codigo_telegram(codigo_hash):
    """El usuario de un código que no ha caducado (y lo gasta), o None."""
    with get_db_connection() as connection:
        fila = connection.execute('SELECT usuario_id FROM telegram_codigos WHERE codigo_hash = ? AND caduca > ?',
                                  (codigo_hash, datetime.now().isoformat(timespec='seconds'))).fetchone()
        connection.execute('DELETE FROM telegram_codigos WHERE codigo_hash = ?', (codigo_hash,))
        connection.commit()
    return obtener_usuario(fila[0]) if fila else None


def excepciones_de(evento_id):
    return excepciones_por_evento().get(evento_id, set())


def fijar_excepciones(evento_id, fechas):
    """Sustituye los días quitados de una serie (fechas en 'AAAA-MM-DD')."""
    _anotar_estado('eventos', evento_id)
    with get_db_connection() as connection:
        connection.execute('DELETE FROM evento_excepciones WHERE evento_id = ?', (evento_id,))
        connection.executemany('INSERT INTO evento_excepciones (evento_id, fecha) VALUES (?, ?)',
                               [(evento_id, f) for f in sorted(fechas)])
        connection.commit()


# --- Deshacer ------------------------------------------------------------------------
# Mientras el bot procesa un mensaje, cada cambio en tareas, eventos y recordatorios apunta en
# un "diario" cómo volver atrás: borrar lo que se ha creado o reponer la fila tal como estaba.
# Fuera de un mensaje del bot (la web, la sincronización con Google...) no se apunta nada.

MAX_DESHACER = 10
TABLAS_DESHACER = ('tareas', 'eventos', 'recordatorios')
_diario = contextvars.ContextVar('diario', default=None)


def empezar_diario():
    return _diario.set([])


def terminar_diario(marca):
    cambios = _diario.get()
    _diario.reset(marca)
    return cambios or []


def _anotar(cambio):
    diario = _diario.get()
    if diario is not None:
        diario.append(cambio)


def _anotar_estado(tabla, fila_id):
    """Apunta cómo está ahora una fila (antes de cambiarla o borrarla) para poder reponerla."""
    if _diario.get() is None:
        return
    with get_db_connection() as connection:
        fila = connection.execute(f'SELECT * FROM {tabla} WHERE id = ?', (fila_id,)).fetchone()
        dias = []
        if fila and tabla == 'eventos':
            dias = [r['fecha'] for r in connection.execute(
                'SELECT fecha FROM evento_excepciones WHERE evento_id = ?', (fila_id,))]
    if fila:
        _anotar({'accion': 'reponer', 'tabla': tabla, 'fila': dict(fila), 'excepciones': dias})


def guardar_deshacer(telefono, resumen, cambios):
    with get_db_connection() as connection:
        connection.execute('INSERT INTO deshacer (telefono, resumen, cambios) VALUES (?, ?, ?)',
                           (telefono, resumen, json.dumps(cambios, ensure_ascii=False)))
        # Solo se guardan los últimos mensajes de cada chat
        connection.execute(
            'DELETE FROM deshacer WHERE telefono = ? AND id NOT IN '
            '(SELECT id FROM deshacer WHERE telefono = ? ORDER BY id DESC LIMIT ?)',
            (telefono, telefono, MAX_DESHACER))
        connection.commit()


def hay_para_deshacer(telefono, horas=24):
    with get_db_connection() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM deshacer WHERE telefono = ? AND creado_en >= datetime('now', ?)",
            (telefono, f'-{horas} hours')).fetchone()[0]


def deshacer_ultimo(telefono, horas=24):
    """Revierte los cambios del último mensaje de ese chat. Devuelve su resumen, o None si no hay nada."""
    with get_db_connection() as connection:
        fila = connection.execute(
            "SELECT id, resumen, cambios FROM deshacer WHERE telefono = ? AND creado_en >= datetime('now', ?) "
            'ORDER BY id DESC LIMIT 1', (telefono, f'-{horas} hours')).fetchone()
        if fila is None:
            return None
        # Al revés de como se hicieron: si algo cambió dos veces, queda como estaba al principio
        for cambio in reversed(json.loads(fila['cambios'])):
            tabla = cambio['tabla']
            if tabla not in TABLAS_DESHACER:
                continue
            if cambio['accion'] == 'borrar':
                connection.execute(f'DELETE FROM {tabla} WHERE id = ?', (cambio['id'],))
            elif cambio['accion'] == 'reponer':
                columnas = list(cambio['fila'])
                connection.execute(
                    f'INSERT OR REPLACE INTO {tabla} ({", ".join(columnas)}) VALUES ({", ".join("?" * len(columnas))})',
                    [cambio['fila'][c] for c in columnas])
                if tabla == 'eventos':
                    connection.execute('DELETE FROM evento_excepciones WHERE evento_id = ?', (cambio['fila']['id'],))
                    connection.executemany('INSERT INTO evento_excepciones (evento_id, fecha) VALUES (?, ?)',
                                           [(cambio['fila']['id'], dia) for dia in cambio['excepciones']])
        connection.execute('DELETE FROM deshacer WHERE id = ?', (fila['id'],))
        connection.commit()
    return fila['resumen']


# --- Usuarios -----------------------------------------------------------------------
# El usuario "actual" (el que ha iniciado sesión en la web, o el dueño del chat que escribe al bot)
# se guarda en una variable de contexto, igual que el diario de deshacer: así las funciones de
# eventos no necesitan recibirlo y cada hilo o petición tiene el suyo.

CAMPOS_USUARIO = 'id, usuario, nombre, es_admin, chats, version_sesion, estado, creado_en'
_usuario = contextvars.ContextVar('usuario', default=None)


def usar_usuario(usuario):
    """Fija el usuario actual. Devuelve una marca para volver al anterior con soltar_usuario()."""
    return _usuario.set(usuario)


def soltar_usuario(marca):
    _usuario.reset(marca)


def usuario_actual():
    return _usuario.get()


def _usuario_a_dict(fila):
    if fila is None:
        return None
    usuario = dict(fila)
    usuario['es_admin'] = bool(usuario['es_admin'])
    usuario['chats'] = [c.strip() for c in usuario['chats'].split(',') if c.strip()]
    return usuario


def listar_usuarios():
    with get_db_connection() as connection:
        rows = connection.execute(f'SELECT {CAMPOS_USUARIO} FROM usuarios ORDER BY id').fetchall()
    return [_usuario_a_dict(r) for r in rows]


def hay_usuarios():
    with get_db_connection() as connection:
        return connection.execute('SELECT COUNT(*) FROM usuarios').fetchone()[0] > 0


def obtener_usuario(usuario_id):
    with get_db_connection() as connection:
        fila = connection.execute(f'SELECT {CAMPOS_USUARIO} FROM usuarios WHERE id = ?', (usuario_id,)).fetchone()
    return _usuario_a_dict(fila)


def usuario_por_nombre(usuario):
    """El usuario con su hash (solo para comprobar la contraseña al iniciar sesión)."""
    with get_db_connection() as connection:
        fila = connection.execute(f'SELECT {CAMPOS_USUARIO}, clave_hash FROM usuarios WHERE usuario = ?',
                                  ((usuario or '').strip(),)).fetchone()
    if fila is None:
        return None
    datos = _usuario_a_dict({k: fila[k] for k in fila.keys() if k != 'clave_hash'})
    datos['clave_hash'] = fila['clave_hash']
    return datos


def crear_usuario(usuario, nombre, clave_hash, es_admin=False, chats=(), estado='activo'):
    with get_db_connection() as connection:
        cursor = connection.execute(
            'INSERT INTO usuarios (usuario, nombre, clave_hash, es_admin, chats, estado) VALUES (?, ?, ?, ?, ?, ?)',
            (usuario.strip(), nombre.strip(), clave_hash, int(es_admin), ','.join(chats), estado))
        connection.commit()
    return cursor.lastrowid


def cambiar_clave(usuario_id, clave_hash):
    """Cambia la contraseña y cierra todas las sesiones abiertas de ese usuario."""
    with get_db_connection() as connection:
        connection.execute('UPDATE usuarios SET clave_hash = ?, version_sesion = version_sesion + 1 WHERE id = ?',
                           (clave_hash, usuario_id))
        # Con la contraseña cambiada, los enlaces para cambiarla que quedaran ya no sirven
        connection.execute('DELETE FROM restablecimientos WHERE usuario_id = ?', (usuario_id,))
        connection.commit()


def crear_restablecimiento(usuario_id, token_hash, caduca):
    """Guarda un enlace nuevo para cambiar la contraseña; los anteriores de ese usuario dejan de servir."""
    with get_db_connection() as connection:
        connection.execute('DELETE FROM restablecimientos WHERE usuario_id = ? OR caduca < ?',
                           (usuario_id, datetime.now().isoformat(timespec='seconds')))
        connection.execute('INSERT INTO restablecimientos (token_hash, usuario_id, caduca) VALUES (?, ?, ?)',
                           (token_hash, usuario_id, caduca.isoformat(timespec='seconds')))
        connection.commit()


# --- Notificaciones de la web ---------------------------------------------------------------

MAX_NOTIFICACIONES = 50  # por usuario: las más antiguas se van borrando


def crear_notificacion(usuario_id, tipo, titulo, texto='', enlace='', sesion=''):
    with get_db_connection() as connection:
        cursor = connection.execute(
            'INSERT INTO notificaciones (usuario_id, tipo, titulo, texto, enlace, sesion, creado_en) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (usuario_id, tipo, titulo, texto, enlace, sesion, datetime.now().isoformat(timespec='seconds')))
        connection.execute(
            'DELETE FROM notificaciones WHERE usuario_id = ? AND id NOT IN '
            '(SELECT id FROM notificaciones WHERE usuario_id = ? ORDER BY id DESC LIMIT ?)',
            (usuario_id, usuario_id, MAX_NOTIFICACIONES))
        connection.commit()
    return cursor.lastrowid


def listar_notificaciones(usuario_id):
    """Las notificaciones del usuario, de la más reciente a la más antigua."""
    with get_db_connection() as connection:
        filas = connection.execute(
            'SELECT id, tipo, titulo, texto, enlace, sesion, leida, creado_en FROM notificaciones '
            'WHERE usuario_id = ? ORDER BY id DESC', (usuario_id,)).fetchall()
    return [{**dict(f), 'leida': bool(f['leida'])} for f in filas]


def contar_notificaciones(usuario_id, sesion=''):
    """Las que no ha leído, sin contar las que ha provocado esta misma sesión."""
    with get_db_connection() as connection:
        return connection.execute(
            'SELECT COUNT(*) FROM notificaciones WHERE usuario_id = ? AND leida = 0 AND sesion != ?',
            (usuario_id, sesion or '-')).fetchone()[0]  # sin sesión ("-" no es de ninguna), cuentan todas


def marcar_notificaciones_leidas(usuario_id):
    with get_db_connection() as connection:
        connection.execute('UPDATE notificaciones SET leida = 1 WHERE usuario_id = ? AND leida = 0', (usuario_id,))
        connection.commit()


def borrar_notificaciones(usuario_id):
    with get_db_connection() as connection:
        connection.execute('DELETE FROM notificaciones WHERE usuario_id = ?', (usuario_id,))
        connection.commit()


def borrar_restablecimientos(usuario_id):
    with get_db_connection() as connection:
        connection.execute('DELETE FROM restablecimientos WHERE usuario_id = ?', (usuario_id,))
        connection.commit()


def usuario_de_restablecimiento(token_hash):
    """El usuario (activo) de un enlace para cambiar la contraseña que no ha caducado, o None."""
    with get_db_connection() as connection:
        fila = connection.execute(
            "SELECT r.usuario_id FROM restablecimientos r JOIN usuarios u ON u.id = r.usuario_id "
            "WHERE r.token_hash = ? AND r.caduca > ? AND u.estado = 'activo'",
            (token_hash, datetime.now().isoformat(timespec='seconds'))).fetchone()
    return obtener_usuario(fila[0]) if fila else None


def cerrar_sesiones(usuario_id):
    with get_db_connection() as connection:
        connection.execute('UPDATE usuarios SET version_sesion = version_sesion + 1 WHERE id = ?', (usuario_id,))
        connection.commit()


def fijar_chats(usuario_id, chats):
    with get_db_connection() as connection:
        connection.execute('UPDATE usuarios SET chats = ? WHERE id = ?', (','.join(chats), usuario_id))
        connection.commit()


def aprobar_usuario(usuario_id):
    with get_db_connection() as connection:
        connection.execute("UPDATE usuarios SET estado = 'activo' WHERE id = ?", (usuario_id,))
        connection.commit()


def contar_pendientes():
    with get_db_connection() as connection:
        return connection.execute("SELECT COUNT(*) FROM usuarios WHERE estado = 'pendiente'").fetchone()[0]


def borrar_usuario(usuario_id):
    """Borra el usuario junto con sus tareas, sus eventos y los recordatorios de sus chats.

    Lo que tenía compartido en un grupo se queda en el grupo.
    """
    usuario = obtener_usuario(usuario_id)
    if usuario is None:
        return
    for grupo in grupos_de(usuario_id, estado=None):
        salir_de_grupo(grupo['id'], usuario_id)
    olvidar_google(usuario_id)
    with get_db_connection() as connection:
        eventos = [(f[0],) for f in connection.execute(
            'SELECT id FROM eventos WHERE usuario_id = ? AND grupo_id IS NULL', (usuario_id,))]
        connection.executemany('DELETE FROM evento_excepciones WHERE evento_id = ?', eventos)
        connection.execute('DELETE FROM eventos WHERE usuario_id = ? AND grupo_id IS NULL', (usuario_id,))
        connection.execute('DELETE FROM tareas WHERE usuario_id = ? AND grupo_id IS NULL', (usuario_id,))
        connection.execute('DELETE FROM nota_elementos WHERE nota_id IN '
                           '(SELECT id FROM notas WHERE usuario_id = ? AND grupo_id IS NULL)', (usuario_id,))
        connection.execute('DELETE FROM notas WHERE usuario_id = ? AND grupo_id IS NULL', (usuario_id,))
        connection.executemany('DELETE FROM recordatorios WHERE destino = ?', [(c,) for c in usuario['chats']])
        connection.execute('DELETE FROM tarea_carpetas WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM carpeta_solo_mias WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM grupo_solo_mias WHERE usuario_id = ?', (usuario_id,))
        # Sus carpetas personales; las de grupo se quedan en el grupo
        connection.execute('DELETE FROM carpetas WHERE usuario_id = ? AND grupo_id IS NULL', (usuario_id,))
        # Las tareas que se acaban de borrar tampoco pueden seguir en las carpetas de otros
        connection.execute('DELETE FROM tarea_carpetas WHERE tarea_id NOT IN (SELECT id FROM tareas)')
        connection.execute('DELETE FROM restablecimientos WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM notificaciones WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM correo_cuentas WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM telegram_codigos WHERE usuario_id = ?', (usuario_id,))
        connection.execute('DELETE FROM usuarios WHERE id = ?', (usuario_id,))
        connection.commit()


def id_admin_principal():
    """El primer administrador: dueño de lo que había antes de los usuarios (eventos, correo, Google)."""
    with get_db_connection() as connection:
        fila = connection.execute('SELECT MIN(id) FROM usuarios WHERE es_admin = 1').fetchone()
    return fila[0] if fila else None


def id_dueno():
    """Id del usuario actual; sin ninguno fijado (procesos de fondo), el administrador principal."""
    usuario = _usuario.get()
    return usuario['id'] if usuario else id_admin_principal()


def usuario_por_chat(chat):
    """El usuario dueño de un chat del bot. Un chat que no es de nadie se trata como del administrador."""
    for usuario in listar_usuarios():
        if usuario['estado'] == 'activo' and chat in usuario['chats']:
            return usuario
    admin = id_admin_principal()
    return obtener_usuario(admin) if admin else None


def chats_ajenos(usuario_id):
    """Chats que pertenecen a otros usuarios."""
    return {c for u in listar_usuarios() if u['id'] != usuario_id for c in u['chats']}


# --- Grupos (familias) ----------------------------------------------------------------------
# Cada tarea, evento o recordatorio puede pertenecer a un grupo: entonces lo ven y lo cambian
# todos sus miembros, siempre que el grupo comparta ese tipo de cosas (las tareas, solo quien diga _con_permiso).

TIPOS_GRUPO = {'tareas': 'Tareas', 'eventos': 'Calendario', 'recordatorios': 'Recordatorios', 'notas': 'Notas'}
_SUBCONSULTA_GRUPOS = (
    "grupo_id IN (SELECT m.grupo_id FROM grupo_miembros m JOIN grupos g ON g.id = m.grupo_id "
    "WHERE m.usuario_id = ? AND m.estado = 'miembro' AND (',' || g.comparte || ',') LIKE ?)"
)


def _de_mis_grupos(tipo, usuario_id=None):
    """(condición, parámetros) para lo compartido en los grupos del usuario que comparten ese tipo.

    Sin usuario (procesos de fondo sin nadie fijado) no hay grupos: ('0', []).
    """
    if usuario_id is None:
        usuario = _usuario.get()
        usuario_id = usuario['id'] if usuario else None
    if usuario_id is None:
        return '0', []
    return _SUBCONSULTA_GRUPOS, [usuario_id, f'%,{tipo},%']


# Grupos sin administrador (sin creado_por o porque ya no está dentro): pasa a serlo el miembro más antiguo
_SIN_ADMIN_A_MIEMBRO_MAS_ANTIGUO = (
    "UPDATE grupos SET creado_por = (SELECT m.usuario_id FROM grupo_miembros m WHERE m.grupo_id = grupos.id "
    "AND m.estado = 'miembro' ORDER BY m.rowid LIMIT 1) "
    "WHERE NOT EXISTS (SELECT 1 FROM grupo_miembros m WHERE m.grupo_id = grupos.id AND m.usuario_id = grupos.creado_por "
    "AND m.estado = 'miembro')")


def _grupo_a_dict(fila):
    grupo = dict(fila)
    grupo['comparte'] = [t for t in grupo['comparte'].split(',') if t in TIPOS_GRUPO]
    return grupo


def grupos_de(usuario_id, estado='miembro', tipo=None):
    """Grupos de un usuario ('miembro': en los que está; 'invitado': invitaciones sin responder; None: ambos).

    Con tipo, solo los que comparten ese tipo de cosas.
    """
    filtro, parametros = '', [usuario_id]
    if estado:
        filtro += ' AND m.estado = ?'
        parametros.append(estado)
    with get_db_connection() as connection:
        filas = connection.execute(
            'SELECT g.id, g.nombre, g.comparte, g.creado_por, m.estado, m.invitado_por FROM grupos g '
            f'JOIN grupo_miembros m ON m.grupo_id = g.id WHERE m.usuario_id = ?{filtro} ORDER BY g.nombre COLLATE NOCASE',
            parametros).fetchall()
    grupos = [_grupo_a_dict(f) for f in filas]
    return [g for g in grupos if tipo in g['comparte']] if tipo else grupos


def obtener_grupo(grupo_id):
    with get_db_connection() as connection:
        fila = connection.execute('SELECT id, nombre, comparte, creado_por FROM grupos WHERE id = ?', (grupo_id,)).fetchone()
    return _grupo_a_dict(fila) if fila else None


def miembros_de(grupo_id, estado='miembro'):
    """Usuarios del grupo (con estado None, también los invitados), con su estado en el grupo."""
    filtro, parametros = '', [grupo_id]
    if estado:
        filtro, parametros = ' AND m.estado = ?', [grupo_id, estado]
    with get_db_connection() as connection:
        filas = connection.execute(
            f'SELECT u.id, u.usuario, u.nombre, m.estado FROM grupo_miembros m JOIN usuarios u ON u.id = m.usuario_id '
            f'WHERE m.grupo_id = ?{filtro} ORDER BY m.estado DESC, u.nombre COLLATE NOCASE', parametros).fetchall()
    return [dict(f) for f in filas]


def es_admin_de_grupo(grupo, usuario_id):
    """Quien creó el grupo (o a quien le pasó al salir) es su administrador: el único que invita y retira invitaciones."""
    return grupo is not None and grupo.get('creado_por') == usuario_id


def es_miembro(grupo_id, usuario_id):
    with get_db_connection() as connection:
        return connection.execute(
            "SELECT 1 FROM grupo_miembros WHERE grupo_id = ? AND usuario_id = ? AND estado = 'miembro'",
            (grupo_id, usuario_id)).fetchone() is not None


def _leer_comparte(comparte):
    return ','.join(t for t in TIPOS_GRUPO if t in comparte)


def crear_grupo(nombre, comparte, usuario_id):
    with get_db_connection() as connection:
        cursor = connection.execute('INSERT INTO grupos (nombre, comparte, creado_por) VALUES (?, ?, ?)',
                                    (nombre.strip(), _leer_comparte(comparte), usuario_id))
        connection.execute("INSERT INTO grupo_miembros (grupo_id, usuario_id, estado) VALUES (?, ?, 'miembro')",
                           (cursor.lastrowid, usuario_id))
        connection.commit()
    return cursor.lastrowid


def cambiar_grupo(grupo_id, nombre, comparte):
    with get_db_connection() as connection:
        connection.execute('UPDATE grupos SET nombre = ?, comparte = ? WHERE id = ?',
                           (nombre.strip(), _leer_comparte(comparte), grupo_id))
        connection.commit()


def invitar_a_grupo(grupo_id, usuario_id, invitado_por):
    """Devuelve False si ya estaba invitado o dentro."""
    with get_db_connection() as connection:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO grupo_miembros (grupo_id, usuario_id, estado, invitado_por) VALUES (?, ?, 'invitado', ?)",
            (grupo_id, usuario_id, invitado_por))
        connection.commit()
    return cursor.rowcount > 0


def aceptar_invitacion(grupo_id, usuario_id):
    with get_db_connection() as connection:
        cursor = connection.execute(
            "UPDATE grupo_miembros SET estado = 'miembro' WHERE grupo_id = ? AND usuario_id = ? AND estado = 'invitado'",
            (grupo_id, usuario_id))
        connection.commit()
    return cursor.rowcount > 0


def salir_de_grupo(grupo_id, usuario_id):
    """Quita a alguien del grupo (o rechaza su invitación). Si ya no queda nadie dentro, el grupo se borra
    y lo que estaba compartido vuelve a ser solo de quien lo creó."""
    with get_db_connection() as connection:
        connection.execute('DELETE FROM grupo_miembros WHERE grupo_id = ? AND usuario_id = ?', (grupo_id, usuario_id))
        connection.execute('DELETE FROM grupo_solo_mias WHERE grupo_id = ? AND usuario_id = ?', (grupo_id, usuario_id))
        quedan = connection.execute("SELECT COUNT(*) FROM grupo_miembros WHERE grupo_id = ? AND estado = 'miembro'",
                                    (grupo_id,)).fetchone()[0]
        if quedan:
            connection.execute(_SIN_ADMIN_A_MIEMBRO_MAS_ANTIGUO + ' AND id = ?', (grupo_id,))
        else:
            for tabla in ('tareas', 'eventos', 'recordatorios', 'notas'):
                connection.execute(f'UPDATE {tabla} SET grupo_id = NULL WHERE grupo_id = ?', (grupo_id,))
            connection.execute('UPDATE tareas SET carpeta_compartida = NULL WHERE carpeta_compartida IN '
                               '(SELECT id FROM carpetas WHERE grupo_id = ?)', (grupo_id,))
            connection.execute('DELETE FROM carpetas WHERE grupo_id = ?', (grupo_id,))
            connection.execute('DELETE FROM grupo_miembros WHERE grupo_id = ?', (grupo_id,))
            connection.execute('DELETE FROM grupos WHERE id = ?', (grupo_id,))
        connection.commit()


def contar_invitaciones(usuario_id):
    with get_db_connection() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM grupo_miembros WHERE usuario_id = ? AND estado = 'invitado'", (usuario_id,)).fetchone()[0]


def comprobar_grupo(tipo, grupo_id, existente=None):
    """El grupo con el que se quiere compartir algo (o None, solo para quien lo crea). Lanza DatosNoValidos
    si el usuario actual no está en ese grupo o el grupo no comparte ese tipo de cosas.

    existente: lo que se está modificando (con su grupo_id y usuario_id), si no es nuevo.
    """
    grupo_id = int(grupo_id) if str(grupo_id or '').strip().isdigit() else None
    if existente is not None and grupo_id == existente.get('grupo_id'):
        return grupo_id  # sin cambios
    usuario = _usuario.get()
    if grupo_id is None:
        # Dejar de compartir algo lo esconde a los demás: solo puede hacerlo quien lo creó
        dueno = (existente or {}).get('usuario_id')
        if existente is not None and existente.get('grupo_id') and usuario and dueno not in (None, usuario['id']):
            raise DatosNoValidos('Solo quien lo creó puede dejar de compartirlo')
        return None
    if usuario is None or not es_miembro(grupo_id, usuario['id']):
        raise DatosNoValidos('No estás en ese grupo')
    grupo = obtener_grupo(grupo_id)
    if tipo not in grupo['comparte']:
        raise DatosNoValidos(f'El grupo «{grupo["nombre"]}» no comparte {TIPOS_GRUPO[tipo].lower()}')
    return grupo_id
