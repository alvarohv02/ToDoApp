"""Ayuda del bot en dos niveles: un menú de temas y, dentro de los temas grandes, subtemas concretos.

En Telegram los temas y subtemas salen como botones (y hay botones para volver atrás); en WhatsApp, como una
lista desplegable. En los dos también se pueden pedir escribiendo («ayuda asignar», «ayuda calendario») o con
el número que sale junto a cada uno justo después de verlos.
"""
from fechas import normalizar


class ConBotones(str):
    """Texto de respuesta que, además, lleva botones (Telegram) o una lista para elegir (WhatsApp).

    botones: lista de (id, título, descripción) para elegir. atras: lista de (id, título) para volver.
    Quien no sepa mostrar botones lo usa como texto normal.
    """

    def __new__(cls, texto, botones=(), atras=()):
        respuesta = super().__new__(cls, texto)
        respuesta.botones = list(botones)
        respuesta.atras = list(atras)
        return respuesta


MENU = ('ayuda:menu', '🏠 Menú de ayuda')
CON_MIS_DATOS = ('crear', 'ficha')  # subtemas que enseñan las carpetas y grupos del usuario

# --- Tareas -----------------------------------------------------------------------------

_CREAR = """➕ *Crear una tarea*

Empieza por *apunta*, *añade* o *tengo que* y, detrás, lo que hay que hacer. El resto de datos son opcionales: van separados por comas y en el orden que quieras.
_Apunta entregar la práctica el viernes a las 14:00, importancia alta, carpeta Universidad, encargado Marta, grupo Clase_

*Cada dato*
- *Fecha*: hoy, mañana, el viernes, 28/11, 3 de diciembre, en 2 semanas…
- *Hora*: a las 14:00, a las 9 y media, esta tarde
- *Importancia*: alta, media o baja (también «urgente» o «sin prisa»). Si no la dices: media
- *Carpeta*: «carpeta Universidad», «en la carpeta Casa» o «#casa»
- *Persona*: «encargado Marta», «asignada a Pedro», «para Lucía». Si no la dices: tú
- *Grupo*: «grupo Familia» o «compartida con Familia». Si no lo dices: solo para ti. Si la carpeta es de un grupo, la tarea va a ese grupo.
{mis_datos}
*Más ejemplos*
_tengo que comprar pan mañana_
_añade llamar al banco el lunes, urgente_

Si prefieres rellenar los datos uno a uno, mira *ayuda ficha*; para apuntar muchas de golpe, *ayuda varias*."""

_FICHA = """🧾 *Crear con una ficha*

Un dato por línea. Copia esta, cámbiala y borra las líneas que no quieras: solo *Tarea* es obligatoria.
```
Tarea: Entregar la práctica
Fecha: viernes
Hora: 14:00
Importancia: alta
Carpeta: Universidad
Persona: Marta
Grupo: Clase
```
- Los valores se escriben igual que en una frase: _mañana_, _3 de diciembre_, _urgente_…
- En lugar de *Persona* vale *Encargado* o *Responsable*; en lugar de *Grupo*, *Compartida con*; en lugar de *Importancia*, *Prioridad*.
- Para varias tareas, pon varias fichas separadas por una línea en blanco.
{mis_datos}"""

_VARIAS = """📋 *Varias tareas a la vez*

Una por línea debajo de *Apunta:*. Lo que pongas en esa primera línea vale para todas, salvo que una diga otra cosa:
```
Apunta para el viernes, carpeta Universidad:
- Repasar el tema 3
- Entregar la práctica a las 14:00
- Imprimir apuntes, importancia baja
```
También vale:
- Una lista con guiones o números, sin cabecera.
- Varias fichas separadas por una línea en blanco.

Como mucho 30 tareas por mensaje. Si alguna sale mal, *deshaz* quita todas las del mensaje."""

_FECHAS = """📅 *Cambiar la fecha o la hora*

- *Mueve* la compra al lunes
- *Mueve* la compra al viernes a las 18:00
- *Pon* el informe para mañana a las 9
- *Aplaza*, *retrasa* o *adelanta* la reunión al jueves
- *Ponle fecha* al libro el domingo (para una tarea que no tenía)
- *Quita la fecha* de la compra

Nombra la tarea con alguna palabra suya; si encajan varias, te pregunto cuál."""

_DATOS = """✏️ *Cambiar el nombre, la importancia o la carpeta*

- *Cambia el nombre* de la compra a compra semanal
- *Cambia la importancia* del informe a alta
- *Pon* el informe *como urgente* / *sube la prioridad* del informe a alta
- *Mueve* el informe *a la carpeta* Trabajo
- *Saca* el informe *de la carpeta*
- *Comparte* la compra *con* Familia / *deja de compartir* la compra

Para la fecha, mira *ayuda fechas*; para la persona, *ayuda asignar*."""

_ESTADO = """✅ *Empezar y terminar*

*Terminar*
- *He terminado* lo del dentista
- *He hecho* la compra / *ya he acabado* el informe
- *Marca* el informe *como hecho*

*Empezar* (pasa a «En curso»)
- *Empiezo con* el informe
- *Me pongo con* la práctica
- *Marca* la práctica *en curso*

Para ver lo que tienes a medias: *tareas en curso*."""

_ASIGNAR = """👤 *Asignar a alguien*

- *Asigna* el informe a Marta
- *Pásale* la compra a Pedro
- Marta *se encarga de* la compra
- Al crearla: _apunta regar las plantas, encargada Lucía_

Pueden ser varias personas: _asigna la mudanza a Lucía y Pablo_.

En un grupo, a quien le asignas una tarea le llega un aviso y ya puede verla.

Para ver lo de alguien: *¿qué tiene* Marta?"""

_BORRAR = """🗑️ *Borrar y deshacer*

- *Borra* la tarea del gimnasio
- *Elimina* lo del dentista

Siempre te pido confirmación: contesta *sí* o *no*. Si encajan varias tareas, te las numero y eliges con el número (o *todas*).

*Deshaz* (o «me he equivocado») vuelve atrás lo último que hice por aquí, aunque fuera borrar, hasta 24 horas después. Repítelo para ir más atrás."""

# --- Consultar --------------------------------------------------------------------------

_AGENDA = """📆 *Qué tengo*

- *¿Qué tengo* hoy / mañana / pasado mañana?
- *¿Qué tengo* esta semana / la semana que viene / este finde?
- *¿Qué tengo* el viernes / el 23 de diciembre?
- *¿Tengo algo* mañana?

Te digo los eventos, las tareas que vencen y tus recordatorios de esos días. Hoy, también lo atrasado."""

_FILTROS = """🔍 *Buscar tareas*

- *Tareas*: todas las pendientes
- *Tareas* sin fecha / con fecha
- *Tareas* importantes / urgentes / de importancia baja
- *Tareas* en curso / sin empezar / terminadas
- *Tareas* atrasadas
- *Tareas* para esta semana

Se pueden combinar: _tareas importantes sin fecha_, _tareas en curso para esta semana_."""

_PERSONAS = """👥 *Lo de otra persona*

- *¿Qué tiene* Marta?
- *Tareas de* Marta
- *¿Cuántas tareas le quedan a* Pedro?

Solo salen las tareas que puedes ver tú."""

_DONDE = """📁 *Por carpeta o por grupo*

- *Tareas de la carpeta* Universidad
- *Tareas del grupo* Familia
- *Tareas personales*: las que no son de ningún grupo
- Se combinan con lo demás: _tareas del grupo Familia sin fecha_

La agenda de un grupo o una carpeta:
- *¿Qué tengo* esta semana *en el grupo* Familia? (sus eventos y tareas)
- *¿Qué tengo* hoy *en la carpeta* Universidad?"""

# --- Calendario -------------------------------------------------------------------------

_EVENTO = """➕ *Añadir un evento*

- *Añade al calendario* la cena el sábado a las 21
- *Resérvame* el viernes de 9 a 11 para la reunión con Juan
- *Tengo* dentista el martes a las 17:30
- *Añade al calendario* la excursión del 3 al 5 de mayo

Si no dices la hora, el evento dura todo el día."""

_REPETIR = """🔁 *Eventos que se repiten*

- *Añade al calendario* el gimnasio todos los días a las 7
- *Tengo clase* de Cálculo los lunes y miércoles de 9 a 11 hasta el 18/12
- *Añade al calendario* la limpieza cada dos semanas el sábado a las 10
- *Añade al calendario* pagar el alquiler el día 1 de cada mes

Con *hasta* el día que acaba; si no, se repite siempre."""

_CUMPLES = """🎂 *Cumpleaños*

- *El cumple de* Marta es el 23 de octubre
- *Cumpleaños* este mes
- *Cumples* de la semana que viene

Se repiten cada año solos."""

_VER_CAL = """👀 *Ver el calendario*

- *Eventos*: los próximos
- *Mis clases* / *exámenes* / *cumpleaños*
- *Eventos* esta semana
- *¿Qué tengo* mañana? (eventos, tareas y recordatorios juntos)"""

_EDITAR_EVENTO = """✏️ *Cambiar o borrar un evento*

- *Cambia* la cena al sábado a las 22
- *Cambia* la clase de mates *de 10 a 12*
- *Pasa* la clase del lunes al martes
- *Cambia el nombre* de la cena a cena familiar
- *Borra el evento* de la cena

Si el evento se repite, te pregunto si es solo ese día, ese y los siguientes, o todos."""

# --- Recordatorios ----------------------------------------------------------------------

_AVISAR = """⏰ *Crear un recordatorio*

Te escribo por aquí a la hora que digas.
- *Recuérdame* mañana a las 10 que tengo reunión
- *Avísame* en 20 minutos de sacar la ropa
- *Recuérdame* el viernes llamar a Marta (sin hora, te aviso a las 9:00)
- *Recuérdame* llamar a Marta (sin día ni hora, te pregunto cuándo)"""

_GESTIONAR = """📋 *Ver y cancelar recordatorios*

- *Mis recordatorios*: los que faltan por llegar
- *Cancela el recordatorio* de la reunión

Desde la web, en *Recordatorios*, también puedes cambiarles la hora o compartirlos con un grupo."""

_RESUMEN = """☀️ *Resumen de cada mañana*

Cada mañana te puedo mandar lo que tienes ese día: eventos, tareas, recordatorios, lo atrasado y los correos sin leer.

Si lo quieres y a qué hora (una para entre semana y otra para el fin de semana) se elige en la web, en *Recordatorios* → *Resumen de cada mañana*."""

# --- Carpetas y grupos ------------------------------------------------------------------

_CARPETA = """📁 *Carpetas*

- *Mis carpetas*
- Apuntar en una: _apunta repasar el tema 3, carpeta Universidad_ (o _#universidad_)
- *Mueve* el informe *a la carpeta* Trabajo
- *Saca* el informe *de la carpeta*
- *Tareas de la carpeta* Universidad

Las carpetas se crean, se renombran y se borran en la web, en *Tareas*."""

_GRUPO = """👨‍👩‍👧 *Grupos*

- *Mis grupos*: en cuáles estás y qué comparte cada uno
- Apuntar para el grupo: _apunta comprar pan, grupo Familia_
- *Comparte* la compra *con* Familia / *deja de compartir* la compra
- *Tareas del grupo* Familia / *tareas personales*
- *¿Qué tengo* esta semana *en el grupo* Familia?

Los grupos se crean y se invita a gente en la web, en *Cuenta* → *Grupos*. Solo el administrador (quien lo creó) puede invitar."""

_QUIEN_VE = """🔒 *Quién ve cada tarea de un grupo*

- El *administrador* del grupo y quien *creó la carpeta* ven todas.
- Los demás ven las que les tocan, las que han creado y las que les han dejado ver.

En la web se elige, al crear o editar una tarea, quién más la ve («Quién más la ve»).
El administrador puede elegir ver solo sus tareas en el grupo o en una carpeta (en la web, *Tareas* → *Ver*); el bot respeta lo que elija."""

# --- Temas sin subtemas -----------------------------------------------------------------

_CORREO = """📧 *Correo*

- *Correos*: los no leídos de todas tus cuentas, numerados
- Después: *lee 2*, *archiva 1*, *borra 3*
- *Marca todos como leídos*

Las cuentas se conectan en la web, en *Conexiones* → *Correo*."""

_TRUCOS = """💡 *Trucos*

🎙️ *Notas de voz*: háblame como me escribirías, incluso con varias cosas a la vez:
_«apunta comprar pan y recuérdame a las cinco llamar a Marta»_

*Varias cosas en un mensaje*: sepáralas con «y» o pon una por línea.

*Elegir de una lista*: cuando te pregunto «¿cuál?», contesta con el número; *no* lo cancela.

*Deshaz* (o «me he equivocado»): vuelve atrás lo último que hice por aquí, hasta 24 horas después. Repítelo para ir más atrás."""


def _sub(id_, titulo, descripcion, texto, claves):
    return {'id': id_, 'titulo': titulo, 'descripcion': descripcion, 'texto': texto, 'claves': set(claves.split())}


# Temas: (id, título, descripción, palabras para pedirlo) y sus subtemas, o su texto si no tiene
SECCIONES = [
    {'id': 'tareas', 'titulo': '📝 Tareas', 'descripcion': 'Crear, cambiar, asignar, borrar…',
     'claves': {'tareas', 'tarea'},
     'subtemas': [
         _sub('crear', '➕ Crear una tarea', 'En una frase, con todos sus datos', _CREAR,
              'crear crea apuntar apunta anadir nueva nuevas formato datos ejemplos'),
         _sub('ficha', '🧾 Con una ficha', 'Un dato por línea', _FICHA, 'ficha fichas plantilla'),
         _sub('varias', '📋 Varias a la vez', 'Una lista de tareas en un mensaje', _VARIAS,
              'varias lista listas muchas'),
         _sub('fechas', '📅 Fecha y hora', 'Mover, poner o quitar la fecha', _FECHAS,
              'fecha fechas hora mover mueve aplazar retrasar adelantar plazo'),
         _sub('datos', '✏️ Nombre e importancia', 'Renombrar, importancia, carpeta', _DATOS,
              'nombre renombrar importancia prioridad editar modificar cambiar'),
         _sub('estado', '✅ Empezar y terminar', 'Marcar en curso o hecha', _ESTADO,
              'terminar terminada hecha completar acabar empezar estado curso'),
         _sub('asignar', '👤 Asignar', 'Encargar una tarea a alguien', _ASIGNAR,
              'asignar asigna encargado encargar persona responsable'),
         _sub('borrar', '🗑️ Borrar y deshacer', 'Borrar tareas y volver atrás', _BORRAR,
              'borrar borra eliminar quitar deshacer deshaz'),
     ]},
    {'id': 'consultar', 'titulo': '🔎 Consultar', 'descripcion': 'Qué tengo hoy, buscar tareas',
     'claves': {'consultar', 'consulta', 'consultas', 'buscar', 'listar'},
     'subtemas': [
         _sub('agenda', '📆 Qué tengo', 'Hoy, mañana, esta semana…', _AGENDA,
              'agenda hoy manana semana tengo dia'),
         _sub('filtros', '🔍 Buscar tareas', 'Sin fecha, importantes, en curso…', _FILTROS,
              'filtros filtrar pendientes atrasadas importantes'),
         _sub('personas', '👥 De otra persona', 'Lo que tiene asignado alguien', _PERSONAS,
              'personas otra otros alguien'),
         _sub('donde', '📁 Por carpeta o grupo', 'Las tareas de una carpeta o un grupo', _DONDE,
              'personales donde'),
     ]},
    {'id': 'calendario', 'titulo': '📅 Calendario', 'descripcion': 'Eventos, clases, cumpleaños',
     'claves': {'calendario', 'eventos', 'evento', 'citas', 'cita'},
     'subtemas': [
         _sub('evento', '➕ Añadir un evento', 'Una cita, una reunión, unos días', _EVENTO,
              'anadir reservar reserva'),
         _sub('repetir', '🔁 Que se repiten', 'Clases, cada semana, cada mes', _REPETIR,
              'repetir repite repiten clases clase semanal mensual diario'),
         _sub('cumples', '🎂 Cumpleaños', 'Apuntarlos y verlos', _CUMPLES, 'cumpleanos cumple cumples'),
         _sub('vercal', '👀 Ver el calendario', 'Eventos, clases, exámenes', _VER_CAL, 'examenes'),
         _sub('editar_evento', '✏️ Cambiar o borrar', 'Mover, renombrar o borrar eventos', _EDITAR_EVENTO,
              'cambiar mover borrar editar'),
     ]},
    {'id': 'recordatorios', 'titulo': '⏰ Recordatorios', 'descripcion': 'Que te avise a una hora',
     'claves': {'recordatorios', 'recordatorio', 'avisos', 'aviso'},
     'subtemas': [
         _sub('avisar', '⏰ Crear uno', 'Que te escriba a una hora', _AVISAR,
              'crear avisame recuerdame recordar alarma alarmas'),
         _sub('gestionar', '📋 Ver y cancelar', 'Los que faltan por llegar', _GESTIONAR,
              'cancelar anular borrar'),
         _sub('resumen', '☀️ Resumen de la mañana', 'Lo del día, cada mañana', _RESUMEN,
              'resumen manana mananas diario'),
     ]},
    {'id': 'carpetas', 'titulo': '📁 Carpetas y grupos', 'descripcion': 'Ordenar y compartir tareas',
     'claves': set(),
     'subtemas': [
         _sub('carpeta', '📁 Carpetas', 'Ordenar tus tareas', _CARPETA, 'carpetas carpeta'),
         _sub('grupo', '👨‍👩‍👧 Grupos', 'Compartir con otras personas', _GRUPO,
              'grupos grupo compartir compartidas familia'),
         _sub('quienve', '🔒 Quién ve qué', 'Las tareas de un grupo', _QUIEN_VE,
              'quien permisos privacidad administrador admin'),
     ]},
    {'id': 'correo', 'titulo': '📧 Correo', 'descripcion': 'Leer, archivar y borrar correos',
     'claves': {'correo', 'correos', 'email', 'emails', 'mail', 'mails', 'gmail'}, 'texto': _CORREO},
    {'id': 'trucos', 'titulo': '💡 Trucos', 'descripcion': 'Notas de voz, varias cosas, deshacer',
     'claves': {'trucos', 'truco', 'voz', 'audio', 'audios', 'notas', 'otros'}, 'texto': _TRUCOS},
]

_SECCION = {s['id']: s for s in SECCIONES}
_SUBTEMA = {sub['id']: sub for s in SECCIONES for sub in s.get('subtemas', [])}
_PADRE = {sub['id']: s['id'] for s in SECCIONES for sub in s.get('subtemas', [])}


def _minuscula(texto):
    return texto[0].lower() + texto[1:]


def _lista(elementos):
    return '\n'.join(f'{i}. {e["titulo"]}: {_minuscula(e["descripcion"])}' for i, e in enumerate(elementos, 1))


def _botones(elementos):
    return [(f'ayuda:{e["id"]}', e['titulo'], e['descripcion']) for e in elementos]


def menu(aviso=''):
    """El menú de temas, numerado para poder elegir también escribiendo."""
    texto = ((aviso + '\n\n') if aviso else '') + '🤖 *¿Con qué te ayudo?* Elige un tema:\n\n' + _lista(SECCIONES)
    texto += '\n\nPulsa un tema o escribe su número (también vale, por ejemplo, *ayuda calendario*).'
    return ConBotones(texto, _botones(SECCIONES))


def es_tema_con_subtemas(id_):
    return bool(_SECCION.get(id_, {}).get('subtemas'))


def padre(id_):
    """El tema al que pertenece un subtema (None si es un tema)."""
    return _PADRE.get(id_)


def buscar(tema, dentro=None):
    """Id del tema o subtema que pide «tema» (un número o unas palabras), o None.

    dentro: el tema cuyos subtemas se acaban de enseñar; entonces un número elige uno de ellos.
    """
    tema = normalizar(tema or '').strip(' .?!¿¡')
    if tema in ('menu', 'inicio', 'principal'):
        return 'menu'
    if tema.isdigit():
        opciones = _SECCION[dentro]['subtemas'] if dentro in _SECCION and es_tema_con_subtemas(dentro) else SECCIONES
        numero = int(tema)
        return opciones[numero - 1]['id'] if 1 <= numero <= len(opciones) else None
    if tema in _SECCION or tema in _SUBTEMA:
        return tema
    # Lo que tenga más palabras en común. El nombre del tema suma también a sus subtemas («crear tareas» es
    # crear, «borrar evento» es del calendario); a igualdad, gana el tema
    palabras = set(tema.split())
    candidatos = []
    for i, seccion in enumerate(SECCIONES):
        candidatos.append((len(palabras & seccion['claves']), 1, -i, seccion['id']))
        for j, sub in enumerate(seccion.get('subtemas', [])):
            aciertos = len(palabras & sub['claves'])
            if aciertos:
                aciertos += len(palabras & seccion['claves'])
            candidatos.append((aciertos, 0, -i * 100 - j, sub['id']))
    mejor = max(candidatos)
    return mejor[3] if mejor[0] else None


def mostrar(id_, mis_datos=''):
    """Lo que se enseña al elegir un tema (su texto, o sus subtemas para elegir) o un subtema."""
    if id_ in _SUBTEMA:
        sub, seccion = _SUBTEMA[id_], _SECCION[_PADRE[id_]]
        texto = sub['texto'].format(mis_datos=mis_datos) if id_ in CON_MIS_DATOS else sub['texto']
        texto = texto.rstrip() + f'\n\n↩️ *ayuda {seccion["id"]}*: más sobre {_minuscula(seccion["titulo"][2:].strip())} · *ayuda*: menú'
        return ConBotones(texto, atras=[(f'ayuda:{seccion["id"]}', f'↩️ {seccion["titulo"][2:].strip()}'), MENU])
    seccion = _SECCION[id_]
    if not es_tema_con_subtemas(id_):
        return ConBotones(seccion['texto'].rstrip() + '\n\n↩️ Escribe *ayuda* para volver al menú.', atras=[MENU])
    subtemas = seccion['subtemas']
    texto = (f'*{seccion["titulo"]}*: ¿qué quieres saber?\n\n' + _lista(subtemas) +
             '\n\nPulsa uno o escribe su número. ↩️ *ayuda*: menú')
    return ConBotones(texto, _botones(subtemas), atras=[MENU])
