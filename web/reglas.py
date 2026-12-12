"""Motor de reglas: reconoce las peticiones habituales sin necesidad de un modelo de lenguaje.

`interpretar()` devuelve un diccionario con la intención o None si no está seguro;
en ese caso el mensaje pasa al LLM local.
"""
from datetime import datetime
import re

from fechas import (extraer_fecha, extraer_horario, extraer_momento, extraer_repeticion, normalizar, proximo_dia,
                    proximo_dia_del_mes, rango_periodo)

# Artículos y muletillas que pueden ir delante del nombre de una tarea
_OBJETO = r'(?:(?:la|el|lo|las)\s+)?(?:tarea\s+)?(?:(?:de|del|que)\s+)?'
_PERIODO = (r'(?P<periodo>hoy|manana|pasado\s+manana|esta\s+semana|(?:la\s+)?semana\s+que\s+viene|'
            r'(?:la\s+)?proxima\s+semana|este\s+mes|(?:este|el)\s+(?:fin\s+de\s+semana|finde))')
_FIN = r'[\s?!.¿¡]*$'

SALUDO = re.compile(r'^(?:hola|buenas|buenos\s+dias|buenas\s+(?:tardes|noches)|hey|ey)\b[\s,!.]*(?:que\s+tal)?' + _FIN)
GRACIAS = re.compile(r'^(?:gracias|muchas\s+gracias|perfecto|genial|guay)' + _FIN)
AFIRMACION = re.compile(r'^(?:si|sip|ok|vale|dale|adelante|confirmo|claro|venga|de\s+acuerdo|hazlo|borrala)' + _FIN)
AYUDA = re.compile(r'^(?:ayuda|help|\?|menu|comandos|que\s+puedes\s+hacer|como\s+funcionas)' + _FIN)
# "ayuda calendario", "ayuda con los recordatorios", "ayuda 3": un tema concreto de la ayuda
AYUDA_TEMA = re.compile(r'^(?:ayuda|help|menu)\s+(?:(?:de|con|sobre|para|del|en)\s+)?(?:(?:el|la|los|las|mis)\s+)?'
                        r'(?P<tema>\w+(?:\s+\w+){0,3}?)' + _FIN)
SELECCION = re.compile(r'^(?:la\s+|el\s+|opcion\s+)?(?P<num>[1-9]|primera|segunda|tercera|cuarta|quinta)' + _FIN)
TODOS = re.compile(r'^(?:todos|todas|ambos|ambas|los\s+dos|las\s+dos|todo)' + _FIN)
# "deshaz", "deshazlo", "me he equivocado", "vuelve atrás", "deshaz lo último"...
DESHACER = re.compile(r'^(?:(?:me\s+he\s+equivocado|me\s+equivoque|ups|uy)[\s,.!]*)?'
                      r'(?:(?:deshaz|deshazlo|deshacer|deshace|desaz|desazlo)'
                      r'(?:\s+(?:eso|esto|lo\s+ultimo|el\s+ultimo\s+\w+|lo\s+que\s+(?:has\s+hecho|acabas\s+de\s+hacer)))?'
                      r'|vuelve\s+atras|marcha\s+atras|undo|ctrl\s*\+?\s*z|anula\s+(?:eso|lo\s+ultimo)'
                      r'|revierte(?:lo)?(?:\s+(?:eso|lo\s+ultimo))?|me\s+he\s+equivocado|me\s+equivoque)' + _FIN)
# "correos", "mis correos", "¿tengo correos nuevos?", "¿cuántos correos tengo sin leer?"
_CORREO = r'(?:correos?|emails?|e-mails?|mails?)'
LISTAR_CORREOS = [
    re.compile(r'^(?:(?:mis|ver|ensename|muestrame|dame|leeme)\s+(?:los\s+)?)?' + _CORREO +
               r'(?:\s+(?:sin\s+leer|no\s+leidos|nuevos|pendientes))?' + _FIN),
    re.compile(r'^(?:que|cuantos)\s+' + _CORREO + r'\s+(?:tengo|hay)(?:\s+(?:sin\s+leer|nuevos))?' + _FIN),
    re.compile(r'^(?:tengo|hay)\s+(?:algun\s+)?' + _CORREO + r'(?:\s+(?:nuevos?|sin\s+leer))?' + _FIN),
]
# Tras la lista de correos: "lee 2", "archiva el 1", "borra el correo 3", "marca el 2 como leído"
CORREO_ACCION = re.compile(r'^(?P<verbo>archiva(?:r|lo)?|borra(?:r|lo)?|elimina(?:r|lo)?|leeme|leer|lee|abre(?:me)?|abrir|'
                           r'ensename|muestrame|marca(?:r)?(?:\s+como\s+leido)?)\s+(?:el\s+)?(?:correo\s+|mail\s+|email\s+)?'
                           r'(?:numero\s+)?(?P<n>\d{1,2})(?:\s+como\s+leido)?' + _FIN)
CORREOS_TODOS_LEIDOS = re.compile(r'^marca(?:r|los)?\s+todos(?:\s+los\s+correos)?\s+como\s+leidos' + _FIN)
NEGACION = re.compile(r'^(?:no|ninguna|nada|cancela|cancelar|dejalo|olvidalo)' + _FIN)

LISTAR = [
    re.compile(r'^(?:y\s+)?(?:que|q)\s+(?:tengo|hay|me\s+queda|tengo\s+pendiente)(?:\s+(?:que\s+hacer|pendiente|para))?'
               rf'(?:\s+{_PERIODO})?' + _FIN),
    re.compile(r'^(?:(?:dime|ensename|muestrame|ver|lista(?:\s+de)?)\s+)?(?:(?:mis|las)\s+)?(?:tareas|pendientes|agenda)'
               rf'(?:\s+pendientes)?(?:\s+(?:de|para))?(?:\s+{_PERIODO})?' + _FIN),
    re.compile(r'^(?:(?:que\s+)?tareas\s+(?:tengo\s+)?)?(?P<filtro>atrasadas|vencidas|retrasadas|urgentes|importantes|en\s+curso)' + _FIN),
]

CREAR = re.compile(r'^(?:por\s+favor\s+)?(?:anade(?:me)?|apunta(?:me)?|agrega(?:me)?|crea(?:me)?|nueva\s+tarea|'
                   r'tengo\s+que|hay\s+que|tarea)\s*[:,-]?\s+(?P<resto>.+)$')

_HECHA = r'(?:hecha|hecho|terminada|terminado|completada|completado|acabada|lista)'
COMPLETAR = [
    re.compile(rf'^(?:marca|marcar|pon|poner)\s+(?:como\s+)?{_HECHA}\s+{_OBJETO}(?P<objeto>.+)$'),
    re.compile(rf'^(?:marca|marcar|pon|poner)\s+{_OBJETO}(?P<objeto>.+?)\s+(?:como\s+)?{_HECHA}' + _FIN),
    re.compile(rf'^(?:ya\s+)?(?:he\s+(?:terminado|acabado|hecho|completado)|termine|acabe|hice|complete|completa|termina|terminar|completar)'
               rf'\s+(?:con\s+)?{_OBJETO}(?P<objeto>.+)$'),
    re.compile(rf'^{_OBJETO}(?P<objeto>.+?)\s+(?:ya\s+(?:esta\s+)?|esta\s+){_HECHA}' + _FIN),
]
EMPEZAR = [
    re.compile(rf'^(?:empiezo|empiezo\s+con|empezar|comienzo|me\s+pongo\s+con|estoy\s+con|estoy\s+haciendo)\s+(?:con\s+)?{_OBJETO}(?P<objeto>.+)$'),
    re.compile(rf'^(?:marca|pon)\s+{_OBJETO}(?P<objeto>.+?)\s+(?:como\s+)?en\s+curso' + _FIN),
]
BORRAR = re.compile(rf'^(?:borra|borrar|elimina|eliminar|quita|quitar|cancela|cancelar)\s+{_OBJETO}(?P<objeto>.+)$')
# "mueve X al lunes", "cambia la cena a las 22", "pasa la clase de mates del lunes al martes de 9 a 11"
_VERBO_MOVER = re.compile(r'^(?:mueve|mover|cambia|cambiar|pasa|pasar|aplaza|aplazar|retrasa|retrasar|adelanta|'
                          r'adelantar|pon|poner)\s+')
_CORTE_MOVER = re.compile(r'\s(?=(?:a|al|para|hasta|de)\s)')
_CONECTORES_MOVER = {'a', 'al', 'para', 'el', 'la', 'las', 'hasta', 'de', 'y'}
_QUE_CAMBIAR = re.compile(r'(?:la\s+)?(?:hora|fecha|dia)\s+(?:de\s+(?:la\s+|el\s+|lo\s+de\s+)?|del\s+)')
RENOMBRAR = [
    re.compile(rf'^(?:cambia|cambiar|pon|poner)\s+(?:el\s+)?(?:nombre|titulo)\s+(?:de|del|a|al)\s+{_OBJETO}'
               rf'(?P<objeto>.+?)\s+(?:a|por|como|en)\s+(?P<nuevo>.+?)' + _FIN),
    re.compile(rf'^(?:renombra|renombrar)\s+{_OBJETO}(?P<objeto>.+?)\s+(?:a|como|por)\s+(?P<nuevo>.+?)' + _FIN),
]
# "ponle fecha al libro el domingo", "pon fecha a regar plantas: el martes": para tareas que no tenían fecha
PONER_FECHA = re.compile(r'^(?:ponle|ponerle|pon|poner|anadele|anade|anadir|agregale|agrega|dale|asignale|asigna)\s+'
                         r'(?:una\s+|la\s+)?fecha(?:\s+limite)?\s+(?P<prep>al|a|del|de|para)\s+')
# Debe ir antes que BORRAR: "quita la fecha del informe" no es borrar la tarea
QUITAR_FECHA = re.compile(rf'^(?:quita|quitar|elimina|eliminar|borra|borrar)\s+(?:la\s+)?fecha(?:\s+limite)?\s+'
                          rf'(?:de|del|a|al)\s+{_OBJETO}(?P<objeto>.+)$')

_NIVEL = r'(?P<imp>alta|media|baja|urgente|importante)'
CAMBIAR_IMPORTANCIA = [
    re.compile(rf'^(?:cambia|cambiar|pon|poner|sube|subir|baja|bajar)\s+(?:la\s+)?(?:importancia|prioridad)\s+(?:de\s+|del\s+|a\s+|al\s+)?'
               rf'{_OBJETO}(?P<objeto>.+?)\s+(?:a|en)\s+{_NIVEL}' + _FIN),
    re.compile(rf'^(?:pon|poner|marca|marcar)\s+{_OBJETO}(?P<objeto>.+?)\s+(?:como\s+|con\s+(?:importancia|prioridad)\s+|a\s+|en\s+){_NIVEL}' + _FIN),
    re.compile(rf'^{_OBJETO}(?P<objeto>.+?)\s+es\s+(?:muy\s+)?{_NIVEL}' + _FIN),
]
ASIGNAR = [
    re.compile(rf'^(?:asigna|asignar|asignale|pasale|pasa|pasar|dale|encarga|encargale)\s+{_OBJETO}(?P<objeto>.+?)\s+a\s+'
               r'(?P<persona>[a-z]+(?:\s+(?!(?:a|al|de|del|y|e)\b)[a-z]+){0,2}'
               r'(?:\s*(?:,|\by\b|\be\b)\s*[a-z]+(?:\s+(?!(?:a|al|de|del|y|e)\b)[a-z]+){0,2}){0,4})' + _FIN),  # «a Lucía y Pablo»
    re.compile(rf'^(?P<persona>[a-z]+)\s+se\s+(?:encarga|ocupa)\s+de\s+{_OBJETO}(?P<objeto>.+?)' + _FIN),
]

# "¿qué tengo el viernes?" / "tareas para el 3 de noviembre": cualquier fecha que entienda extraer_fecha
LISTAR_FECHA = re.compile(r'^(?:y\s+)?(?:que\s+(?:tengo|hay)|(?:mis\s+)?tareas)\s+(?:(?:pendientes|para)\s+)?(?P<cuando>.+?)' + _FIN)
AGENDA_DE = re.compile(r'^(?:y\s+)?(?:que\s+(?:tengo|hay|tenemos)|(?:si\s+)?(?:tengo|tenemos|hay)\s+algo)\b.*?'
                       r'(?P<cola>\s+(?:(?:en|de|del|para)\s+(?:el\s+|la\s+|mi\s+)?)?(?P<tipo>grupo|carpeta)\s+(?P<valor>.+?))' + _FIN)
LISTAR_ALGO = re.compile(r'^(?:y\s+)?(?:si\s+)?(?:tengo|tenemos|hay)\s+(?:algo|alguna\s+cosa|planes?|cosas?|mucho|algun\s+evento)'
                         r'(?:\s+(?:para|que\s+hacer))?\s+(?P<cuando>.+?)' + _FIN)
LISTAR_PERSONA = [
    re.compile(r'^(?:y\s+)?(?:que|cuantas)\s+(?:tareas\s+)?(?:tiene|le\s+quedan\s+a)\s+(?:pendiente\s+)?(?P<persona>[a-z]+)' + _FIN),
    re.compile(r'^(?:(?:las|ver)\s+)?tareas\s+(?:de|asignadas\s+a)\s+(?P<persona>[a-z]+)' + _FIN),
]

_NIVELES = r'(alta|media|baja|maxima|normal)'
IMPORTANCIA = [
    # "importancia alta", "con prioridad baja", "importancia: alta", "de prioridad media"
    re.compile(r'(?:,\s*)?(?:(?:con|de)\s+)?(?:importancia|prioridad)\s*:?\s*' + _NIVELES + r'\b'),
    # "alta importancia", "de baja prioridad"
    re.compile(r'(?:,\s*)?(?:(?:con|de)\s+)?' + _NIVELES + r'\s+(?:importancia|prioridad)\b'),
    # "urgente", "es importante", "sin prisa"
    re.compile(r'(?:,\s*)?(?:(?:es|muy)\s+)*\b(urgente|importante|sin\s+prisa|poco\s+importante|no\s+urgente)\b'),
    # ", alta" al final (solo tras coma, para no confundir "persiana baja")
    re.compile(r',\s*' + _NIVELES + r'\s*$'),
]
VALOR_IMPORTANCIA = {'alta': 'Alta', 'maxima': 'Alta', 'urgente': 'Alta', 'importante': 'Alta',
                     'media': 'Media', 'normal': 'Media',
                     'baja': 'Baja', 'sin prisa': 'Baja', 'poco importante': 'Baja', 'no urgente': 'Baja'}
PERSONA = re.compile(r'(?:,\s*)?\b(?:asignad[oa]s?\s+a|asignal[oa]\s+a|encargad[oa]s?(?:\s+(?:a|de))?|responsable|'
                     r'persona(?:\s+encargada)?|que\s+l[oa]\s+haga)\s*:?\s+(\w+)')

# ", para Marta" al final de la frase o entre comas: la persona encargada (no "para el lunes", "para mañana"...)
_NO_PERSONA = (r'el|la|los|las|hoy|manana|pasado|esta|este|esa|ese|antes|despues|cuando|lunes|martes|miercoles|'
               r'jueves|viernes|sabado|domingo|enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|'
               r'octubre|noviembre|diciembre|que|ya|luego')
PERSONA_PARA = re.compile(rf',\s*para\s+(?!(?:{_NO_PERSONA})\b)(\w+(?:\s+\w+){{0,2}}?)\s*(?=,|$)')

# Dónde termina el valor de una carpeta o un grupo dicho en una frase: en una coma, al final o al
# empezar otro dato ("carpeta Universidad para el viernes, importancia alta")
_FIN_VALOR = (r'(?=\s*(?:[,;]|$|\s+(?:para|con|el|la|los|las|a\s+las|hoy|manana|pasado|esta|este|'
              r'importancia|prioridad|asignad[oa]s?|encargad[oa]s?|responsable|persona|grupo|carpeta|compartid[oa]s?|'
              r'urgente|importante|sin\s+prisa|en)\b))')
# El encargado con nombre y apellidos ("encargada Lucía Gómez"), hasta la siguiente coma o dato; si no
# encaja así ("encargado Pedro en 2 semanas"), PERSONA se queda con la primera palabra
_INICIO_PERSONA = PERSONA.pattern[:PERSONA.pattern.rindex('(')]
PERSONA_LARGA = re.compile(_INICIO_PERSONA + r'(\w+(?:\s+\w+){0,2}?)' + _FIN_VALOR)
# "en la carpeta Universidad", "carpeta: Casa", "#uni"
CARPETA = [
    re.compile(r'(?:,\s*)?\b(?:(?:en|a|dentro\s+de)\s+(?:la\s+|mi\s+)?carpeta(?:\s+de)?|carpeta)\s*:?\s+(?P<valor>.+?)' + _FIN_VALOR),
    re.compile(r'(?:^|\s)#(?P<valor>\w+)'),
]
# "compartida con el grupo Familia", "para el grupo Familia", "grupo: Familia"
GRUPO = re.compile(r'(?:,\s*)?\b(?:compartid[oa]s?\s+con(?:\s+el\s+grupo)?|(?:en|para|con|del)\s+el\s+grupo|grupo)'
                   r'\s*:?\s+(?P<valor>.+?)' + _FIN_VALOR)

# Cambiar la carpeta o el grupo de una tarea que ya existe
CARPETA_TAREA = re.compile(rf'^(?:mueve|mover|mete|meter|pon|poner|pasa|pasar|guarda|guardar|anade|agrega)\s+{_OBJETO}'
                           r'(?P<objeto>.+?)\s+(?:a|en|dentro\s+de)\s+(?:la\s+|mi\s+)?carpeta\s+(?:de\s+)?(?P<carpeta>.+?)' + _FIN)
SACAR_CARPETA = re.compile(rf'^(?:saca|sacar|quita|quitar)\s+{_OBJETO}(?P<objeto>.+?)\s+de\s+(?:la\s+|su\s+)?carpeta(?:\s+.+?)?' + _FIN)
COMPARTIR = re.compile(rf'^(?:comparte|compartir|compartela|compartelo)\s+(?:{_OBJETO}(?P<objeto>.+?)\s+)?con\s+'
                       r'(?:el\s+grupo\s+|el\s+|la\s+|los\s+|mi\s+)?(?P<grupo>.+?)' + _FIN)
DEJAR_COMPARTIR = re.compile(rf'^(?:deja\s+de\s+compartir|no\s+compartas|descomparte)\s+{_OBJETO}(?P<objeto>.+?)'
                             r'(?:\s+con\s+.+?)?' + _FIN)

# Preguntas por el formato: "formato", "¿cómo creo una tarea?", "plantilla", "ejemplo de tarea"
AYUDA_TAREAS = re.compile(r'^(?:(?:dame\s+|dime\s+|ver\s+|el\s+|la\s+|un\s+|una\s+)?(?:formato|plantilla|ficha|ejemplos?)'
                          r'(?:\s+(?:de|para)\s+(?:una\s+|las\s+)?tareas?)?|ayuda\s+(?:con\s+|de\s+|para\s+)?(?:las\s+)?tareas?|'
                          r'(?:como|que)\s+(?:creo|crear|apunto|apuntar|anado|anadir|hago|escribo|pongo|te\s+(?:escribo|digo|pido))'
                          r'\s+(?:una\s+|las\s+)?tareas?(?:\s+(?:bien|completa|correctamente|con\s+todo))?|'
                          r'como\s+se\s+(?:crea|apunta|escribe)\s+una\s+tarea|que\s+formato\s+.*|'
                          r'como\s+tengo\s+que\s+(?:escribir|poner|mandar)(?:te)?\s+.*tareas?.*)' + _FIN)
LISTAR_CARPETAS = re.compile(r'^(?:(?:que|mis|ver|las|lista\s+de)\s+)*carpetas(?:\s+(?:tengo|hay))?' + _FIN)
LISTAR_GRUPOS = re.compile(r'^(?:(?:que|en\s+que|mis|ver|los|lista\s+de)\s+)*grupos(?:\s+(?:tengo|hay|estoy))?' + _FIN)

# Ficha: una línea por dato. "tarea: …" es obligatoria; las demás, opcionales
CAMPOS_FICHA = {
    'tarea': 'nombre', 'nombre': 'nombre', 'titulo': 'nombre', 'que': 'nombre',
    'fecha': 'fecha', 'dia': 'fecha', 'cuando': 'fecha', 'fecha limite': 'fecha',
    'hora': 'hora', 'hora limite': 'hora',
    'importancia': 'importancia', 'prioridad': 'importancia',
    'carpeta': 'carpeta',
    'persona': 'persona', 'encargado': 'persona', 'encargada': 'persona', 'responsable': 'persona', 'quien': 'persona',
    'grupo': 'grupo', 'compartir': 'grupo', 'compartir con': 'grupo', 'compartida con': 'grupo',
}
_LINEA_FICHA = re.compile(r'^\s*[-•*]?\s*(?P<campo>' + '|'.join(sorted(CAMPOS_FICHA, key=len, reverse=True)) +
                          r')\s*[:=]\s*(?P<valor>.*?)\s*$')

RECORDATORIO = re.compile(r'^(?:por\s+favor\s+)?(?:recuerda(?:me)?|avisa(?:me)?|'
                          r'pon(?:me)?\s+un\s+(?:recordatorio|aviso)|recordatorio|aviso)\b\s*[:,-]?\s*(?P<resto>.+)$')
LISTAR_RECORDATORIOS = re.compile(r'^(?:(?:que|mis|ver|los|lista\s+de)\s+)?(?:recordatorios|avisos)'
                                  r'(?:\s+(?:tengo|pendientes|hay|tengo\s+pendientes))?' + _FIN)
CANCELAR_RECORDATORIO = re.compile(r'^(?:borra|borrar|elimina|eliminar|quita|quitar|cancela|cancelar|anula|anular)\s+'
                                   r'(?:el\s+|ese\s+)?(?:recordatorio|aviso)\s*(?:de\s+(?:la\s+|el\s+|lo\s+de\s+)?|del\s+|que\s+)?'
                                   r'(?P<objeto>.*?)' + _FIN)
# Separa "cuándo" de "qué": "mañana a las 10 que…", "a las 8: tomar pastilla". Una coma o unos dos
# puntos entre números son parte de la hora ("11:00", "9,30"), no un separador
_SEPARADOR = re.compile(r'\s+(?:de\s+que|que|para\s+que)\s+|\s*(?<!\d)[,:;]\s*|\s*[,:;](?!\d)\s*')

LISTAR_EVENTOS = re.compile(r'^(?:y\s+)?(?:(?:que|mis|los|las|ver)\s+)?(?P<tipo>eventos|clases|cumpleanos|cumples|examenes)'
                            r'(?:\s+(?:tengo|hay))?(?:\s+(?:de|para))?(?:\s+' + _PERIODO + r')?' + _FIN)
CATEGORIA_POR_PALABRA = {'clases': 'Clase', 'cumpleanos': 'Cumpleaños', 'cumples': 'Cumpleaños', 'examenes': 'Examen'}

# Eventos del calendario
EVENTO_EXPLICITO = re.compile(
    r'^(?:por\s+favor\s+)?(?:(?:anade|apunta|pon|mete|agrega|guarda)(?:me)?\s+(?:en\s+el|al)\s+calendario|'
    r'(?:crea|anade|apunta|pon|agrega)(?:me)?\s+(?:un\s+)?evento|nuevo\s+evento|evento|'
    r'reserva(?:r|me|nos)?(?:\s+en\s+el\s+calendario)?)\s*[:,-]?\s*(?:que\s+)?(?P<resto>.+)$')
EVENTO_CUMPLE = re.compile(r'^(?:el\s+|mi\s+)?(?P<resto>(?:cumple|cumpleanos)\s+(?:de|del)\s+.+)$')
EVENTO_TENGO = re.compile(r'^(?:tengo|tenemos|hay)\s+(?!que\b)(?P<resto>.+)$')
BORRAR_EVENTO = [
    re.compile(r'^(?:borra|borrar|elimina|eliminar|quita|quitar|cancela|cancelar)\s+(?:el\s+)?evento\s+'
               r'(?:de\s+(?:la\s+|el\s+|lo\s+de\s+)?|del\s+)?(?P<objeto>.+?)' + _FIN),
    re.compile(r'^(?:borra|borrar|elimina|eliminar|quita|quitar)\s+(?:la\s+|el\s+|lo\s+de\s+)?(?P<objeto>.+?)\s+del\s+calendario' + _FIN),
]
CATEGORIA_EVENTO = [
    (re.compile(r'\b(?:clase|clases)\b'), 'Clase'),
    (re.compile(r'\b(?:cumple|cumpleanos)\b'), 'Cumpleaños'),
    (re.compile(r'\b(?:examen|parcial|recuperacion)\b'), 'Examen'),
    (re.compile(r'\b(?:reunion|tutoria|quedada|cita)\b'), 'Reunión'),
]

# "la tarde del jueves", "el viernes por la mañana": tramo del día cuando no se da una hora exacta
_FRANJA_EVENTO = re.compile(r'\b(?:(?:por|durante|toda)\s+)?la\s+(?P<franja>manana|tarde|noche)\b(?:\s+del?\b)?')
TRAMO_FRANJA = {'manana': ('09:00', '14:00'), 'tarde': ('16:00', '20:00'), 'noche': ('20:00', '23:00')}
# "2 horas", "una hora", "media hora", "hora y media", "90 minutos"
_DURACION = re.compile(r'\b(?:(?:durante|por)\s+)?(?:(?P<n>\d+|una|un)\s+(?P<unidad>horas?|minutos?)(?P<ymedia>\s+y\s+media)?'
                       r'|(?P<media>media\s+hora)|(?P<horaymedia>hora\s+y\s+media))\b')
# Relleno típico al reservar: "resérvame un hueco el viernes..."
_RELLENO_RESERVA = re.compile(r'\b(?:un\s+|el\s+)?(?:hueco|rato|ratito|tiempo|espacio|bloque)\b')

ORDINALES = {'primera': 1, 'segunda': 2, 'tercera': 3, 'cuarta': 4, 'quinta': 5}


def _recortar(original, inicio, fin):
    """Devuelve el trozo del texto original equivalente a normal[inicio:fin]."""
    return original[inicio:fin].strip(' ,.;:-')


def _persona(texto):
    """Nombre de persona tal como se guarda: "a mí", "yo"... es quien escribe (su nombre)."""
    if normalizar(texto).strip() in ('yo', 'mi', 'me', 'mio', 'mia', 'nosotros'):
        import db  # se importa aquí: el motor de reglas no necesita la base de datos para nada más
        return db.persona_por_defecto()
    # "lucía gómez" -> "Lucía Gómez" (capitalize() dejaría "Lucía gómez"); "lucía y pablo" -> "Lucía y Pablo"
    return ' '.join(palabra.lower() if palabra.lower() in ('y', 'e') else palabra[:1].upper() + palabra[1:].lower()
                    for palabra in texto.split())


def _palabra(original, m, grupo):
    return _persona(original[m.start(grupo):m.end(grupo)])


def _es_solo_fecha(texto, hoy):
    """True si el texto es una fecha y nada más ('el viernes', 'el 3 de noviembre')."""
    fecha, sobrante = extraer_fecha(texto, hoy)
    return fecha is not None and not sobrante.strip(' .!?')


def _quitar(original, m):
    return (original[:m.start()] + ' ' + original[m.end():]).strip()


def _interpretar_edicion(original, normal, hoy, ahora):
    """'mueve X al lunes a las 10' -> qué (X) y a cuándo; vale para tareas y para eventos.

    Se prueba a cortar por cada "a / al / para / hasta / de" y se queda el primer corte cuya parte
    derecha es solo una fecha y/o una hora: así "la clase de mates de 10 a 12" no corta en "de mates".
    """
    m = _VERBO_MOVER.match(normal)
    if not m:
        return None
    for corte in _CORTE_MOVER.finditer(normal, m.end()):
        derecha = original[corte.end():]
        separador = normal[corte.end():].split()[0]
        # "a los martes": toda la serie pasa a ese día de la semana
        semanal = re.match(r'(?:a\s+)?los\s+(?=(?:lunes|martes|miercoles|jueves|viernes|sabados?|domingos?)\b)',
                           normalizar(derecha))
        if semanal:
            derecha = 'el ' + re.sub(r'(?i)^(s[aá]bado|domingo)s\b', r'\1', derecha[semanal.end():])
        hora_inicio, hora_fin, resto = extraer_horario(derecha)
        fecha, resto = extraer_fecha(resto, hoy)
        if not (fecha or hora_inicio) or set(re.findall(r'\w+', normalizar(resto))) - _CONECTORES_MOVER:
            continue
        if separador == 'de' and not hora_fin:
            continue  # "de" solo vale para un horario: "de 10 a 12"

        inicio = m.end()
        que = _QUE_CAMBIAR.match(normal, inicio, corte.start())  # "cambia la hora de la cena..."
        if que:
            inicio = que.end()
        inicio = re.compile(_OBJETO).match(normal, inicio, corte.start()).end()
        objeto = _recortar(original, inicio, corte.start())
        if not objeto:
            return None

        accion = {'intencion': 'mover', 'objeto': objeto, 'fecha': fecha.isoformat() if fecha else '',
                  'hora_inicio': hora_inicio, 'hora_fin': hora_fin, 'todas': bool(semanal)}
        if fecha:
            accion['fecha_limite'] = fecha.isoformat()
        else:
            # Solo la hora: una tarea sin fecha se pone para la próxima vez que llegue esa hora
            momento, _ = extraer_momento(derecha, ahora)
            accion['fecha_si_no_hay'] = (momento.date() if momento else hoy).isoformat()
        if hora_inicio:
            accion['hora_limite'] = hora_inicio
        return accion
    return None


def _interpretar_poner_fecha(original, normal, hoy, ahora):
    """'ponle fecha al libro el domingo' -> como 'mueve el libro para el domingo'.

    Se corta en el primer hueco (espacio, coma o dos puntos) tras el que solo queda una fecha y/o hora.
    """
    m = PONER_FECHA.match(normal)
    if not m:
        return None
    articulo = 'el ' if m.group('prep') in ('al', 'del') else ''
    resto = original[m.end():].strip()
    for hueco in re.finditer(r'\s*[:,]\s*|\s+', resto):
        objeto, derecha = resto[:hueco.start()].strip(), resto[hueco.end():].strip()
        hora_inicio, _, sobra = extraer_horario(derecha)
        fecha, sobra = extraer_fecha(sobra, hoy)
        if objeto and (fecha or hora_inicio) and not set(re.findall(r'\w+', normalizar(sobra))) - _CONECTORES_MOVER:
            texto = f'mueve {articulo}{objeto} para {derecha}'
            return _interpretar_edicion(texto, normalizar(texto), hoy, ahora)
    # Sin día: el bot pregunta para cuándo («al libro», tal como lo ha escrito)
    return {'intencion': 'poner_fecha_sin_fecha', 'objeto': original[m.start('prep'):].strip()} if resto else None


def _sacar_valor(texto, patron):
    """Busca el patrón (sin tildes) y devuelve (valor tal como se escribió, texto sin esa parte)."""
    m = patron.search(normalizar(texto))
    if not m:
        return '', texto
    valor = texto[m.start('valor'):m.end('valor')].strip(' ,.;:«»"\'')
    return valor, _quitar(texto, m)


def _interpretar_creacion(original, hoy, ahora):
    """Saca nombre, fecha, hora, importancia, persona, carpeta y grupo de
    'entregar la práctica el viernes a las 14, urgente, carpeta Universidad, grupo Clase'."""
    texto = original
    importancia = 'Media'
    persona = ''

    # Primero carpeta y grupo: sus nombres pueden tener varias palabras
    carpeta = grupo = ''
    for patron in CARPETA:
        carpeta, texto = _sacar_valor(texto, patron)
        if carpeta:
            break
    grupo, texto = _sacar_valor(texto, GRUPO)

    for patron in IMPORTANCIA:
        m = patron.search(normalizar(texto))
        if m:
            importancia = VALOR_IMPORTANCIA[re.sub(r'\s+', ' ', m.group(1))]
            texto = _quitar(texto, m)
            break

    normal = normalizar(texto)
    m = PERSONA_LARGA.search(normal) or PERSONA.search(normal) or PERSONA_PARA.search(normal)
    if m:
        persona = _persona(texto[m.start(1):m.end(1)])
        texto = _quitar(texto, m)

    hora = ''
    momento, resto = extraer_momento(texto, ahora)
    if momento:
        fecha, hora, texto = momento.date(), f'{momento:%H:%M}', resto
    else:
        fecha, texto = extraer_fecha(texto, hoy)

    nombre = re.sub(r'\s{2,}', ' ', texto).strip(' ,.;:-')
    nombre = re.sub(r'(?i)\s+(?:para|el|de|y)$', '', nombre)
    if not nombre:
        return None

    return {
        'nombre': nombre[0].upper() + nombre[1:],
        'importancia': importancia,
        'fecha_limite': fecha.isoformat() if fecha else '',
        'hora_limite': hora,
        'persona': persona,
        'carpeta': carpeta,
        'grupo': grupo,
    }


def es_ficha(texto):
    """True si el mensaje es una ficha de tarea: varias líneas «campo: valor», con la de «tarea:»."""
    lineas = [normal for _, normal in _lineas(texto)]
    campos = [CAMPOS_FICHA[re.sub(r'\s+', ' ', m.group('campo'))] for m in map(_LINEA_FICHA.match, lineas) if m]
    return len(lineas) > 1 and 'nombre' in campos and len(campos) >= 2


def _lineas(texto):
    """Las líneas del texto original con su versión sin tildes (normalizar quita los saltos de línea)."""
    return [(linea, normalizar(linea)) for linea in texto.split('\n')]


def interpretar_ficha(texto, hoy, ahora):
    """'tarea: X / fecha: viernes / hora: 14:00 / importancia: alta / carpeta: Uni / persona: Marta / grupo: Familia'.

    Lo que no se entiende se devuelve en 'avisos' para decírselo al usuario en vez de inventárselo.
    """
    datos, avisos = {}, []
    for linea, normal in _lineas(texto):
        m = _LINEA_FICHA.match(normal)
        if not m:
            if normal.strip():
                avisos.append(f'No sé qué es la línea «{linea.strip()}»')
            continue
        campo = CAMPOS_FICHA[re.sub(r'\s+', ' ', m.group('campo'))]
        datos[campo] = linea[m.start('valor'):m.end('valor')].strip(' «»"\'')

    nombre = datos.get('nombre', '')
    accion = {'intencion': 'crear', 'nombre': nombre[:1].upper() + nombre[1:], 'importancia': 'Media',
              'fecha_limite': '', 'hora_limite': '', 'persona': '', 'carpeta': datos.get('carpeta', ''),
              'grupo': datos.get('grupo', ''), 'avisos': avisos}
    if not nombre:
        return {'intencion': 'ficha_sin_nombre'}

    if datos.get('importancia'):
        valor = re.sub(r'\s+', ' ', normalizar(datos['importancia'])).strip(' .')
        if valor in VALOR_IMPORTANCIA:
            accion['importancia'] = VALOR_IMPORTANCIA[valor]
        else:
            avisos.append(f'Importancia «{datos["importancia"]}» no válida (usa alta, media o baja): pongo media')

    fecha_texto, hora_texto = datos.get('fecha', ''), datos.get('hora', '')
    if hora_texto and re.fullmatch(r'\d{1,2}(?:[:.h]\d{2})?(?:\s*h)?', hora_texto.strip()):
        hora_texto = 'a las ' + hora_texto.strip().replace('.', ':').rstrip('h ')
    if fecha_texto or hora_texto:
        momento, sobrante = extraer_momento(f'{fecha_texto} {hora_texto}'.strip(), ahora)
        if momento and not sobrante.strip(' ,.'):
            accion['fecha_limite'], accion['hora_limite'] = momento.date().isoformat(), f'{momento:%H:%M}'
        else:
            fecha, sobrante = extraer_fecha(fecha_texto, hoy) if fecha_texto else (None, '')
            if fecha and not sobrante.strip(' ,.'):
                accion['fecha_limite'] = fecha.isoformat()
            elif fecha_texto:
                avisos.append(f'No entiendo la fecha «{fecha_texto}» (prueba con «viernes», «mañana» o «28/11»): '
                              'la dejo sin fecha')
            if hora_texto:
                avisos.append(f'No entiendo la hora «{datos["hora"]}» (usa 14:00): la dejo sin hora'
                              if fecha else 'Para poner hora hace falta una fecha: la dejo sin hora')

    if datos.get('persona'):
        accion['persona'] = _persona(datos['persona'])
    return accion


def _quitar_patron(texto, patron):
    """Quita la primera coincidencia del patrón (buscada sin tildes) y devuelve (coincidencia, texto)."""
    m = patron.search(normalizar(texto))
    if not m:
        return None, texto
    return m, re.sub(r'\s{2,}', ' ', texto[:m.start()] + ' ' + texto[m.end():]).strip()


def _limpiar_titulo(texto):
    """'para la reunión con Juan' -> 'reunión con Juan' (sin conectores al principio ni al final)."""
    titulo = re.sub(r'\s{2,}', ' ', texto).strip(' ,.;:-')
    titulo = re.sub(r'(?i)^(?:para|por)\s+', '', titulo)
    titulo = re.sub(r'(?i)^(?:un|una|el|la|los|las|que)\s+', '', titulo)
    return re.sub(r'(?i)\s+(?:es|son|sera|será|para|el|de|y|a)$', '', titulo).strip(' ,.;:-')


def _sumar_minutos(hora, minutos):
    """'23:00' + 180 -> '02:00': si pasa de medianoche, el evento termina al día siguiente."""
    total = (int(hora[:2]) * 60 + int(hora[3:]) + minutos) % (24 * 60)
    return f'{total // 60:02d}:{total % 60:02d}'


def _interpretar_evento(original, hoy, explicito=True):
    """'clase de Cálculo los lunes y miércoles de 9 a 11' -> intención crear_evento, o None si no hay fecha."""
    normal = normalizar(original)
    categoria = next((c for patron, c in CATEGORIA_EVENTO if patron.search(normal)), 'Otro')

    _, texto = _quitar_patron(original, _RELLENO_RESERVA)
    dias, repeticion, hasta, texto, dia_mes = extraer_repeticion(texto, hoy)
    duracion, texto = _quitar_patron(texto, _DURACION)
    inicio, fin, texto = extraer_horario(texto)
    if not inicio:
        franja, texto = _quitar_patron(texto, _FRANJA_EVENTO)
        if franja:
            inicio, fin = TRAMO_FRANJA[franja.group('franja')]
    if inicio and not fin and duracion:
        if duracion.group('media'):
            minutos = 30
        elif duracion.group('horaymedia'):
            minutos = 90
        else:
            n = 1 if duracion.group('n') in ('una', 'un') else int(duracion.group('n'))
            minutos = n * (60 if duracion.group('unidad').startswith('hora') else 1)
            if duracion.group('ymedia'):
                minutos += 30
        fin = _sumar_minutos(inicio, minutos)
    fecha, texto = extraer_fecha(texto, hoy)
    if fecha is None and dia_mes:
        fecha = proximo_dia_del_mes(hoy, dia_mes)
    elif fecha is None and repeticion == 'diaria':
        fecha = hoy  # "el gimnasio todos los días a las 7": desde hoy
    if fecha is None and not dias:
        if explicito or categoria != 'Otro':
            return {'intencion': 'evento_sin_fecha', 'titulo': _limpiar_titulo(texto)}
        return None

    if categoria == 'Cumpleaños' and not repeticion:
        repeticion = 'anual'
    if dias:
        fechas = [proximo_dia(fecha or hoy, d) for d in dias]
    else:
        fechas = [fecha]

    titulo = _limpiar_titulo(texto)
    if not titulo:
        return None

    return {
        'intencion': 'crear_evento',
        'eventos': [{
            'titulo': titulo[0].upper() + titulo[1:],
            'categoria': categoria,
            'fecha': f.isoformat(),
            'hora_inicio': inicio,
            'hora_fin': fin,
            'repeticion': repeticion,
            'hasta': hasta.isoformat() if hasta and repeticion in ('diaria', 'semanal', 'quincenal', 'mensual') else '',
        } for f in fechas],
    }


def _interpretar_recordatorio(resto, ahora):
    """'mañana a las 10 que tengo reunión' -> (momento, 'Tengo reunión'), o None si no hay hora."""
    normal = normalizar(resto)

    # Forma "<cuándo> que <mensaje>": la hora se busca solo antes del "que",
    # así "a las 11" en "que tengo una reunión a las 11" se queda en el mensaje
    m = _SEPARADOR.search(normal)
    if m and m.start() > 0:
        momento, sobrante = extraer_momento(resto[:m.start()], ahora)
        if momento and not sobrante.strip(' ,.'):
            return momento, resto[m.end():].strip(' ,.:;-')

    # Forma libre: "llamar a Juan en 20 minutos", "que saque la ropa a las 6"
    momento, sobrante = extraer_momento(resto, ahora)
    if momento is None:
        return None
    mensaje = re.sub(r'^(?:de\s+que|que|de)\s+', '', sobrante.strip(' ,.:;-'), flags=re.IGNORECASE)
    return momento, mensaje


def interpretar(texto, hoy=None, ahora=None):
    original = texto.strip().lstrip('¿¡ ')
    normal = normalizar(original)
    if ahora is None:
        ahora = datetime.combine(hoy, datetime.now().time()) if hoy else datetime.now()
    hoy = hoy or ahora.date()

    if es_ficha(original):
        return interpretar_ficha(original, hoy, ahora)

    if SALUDO.match(normal):
        return {'intencion': 'saludo'}
    if GRACIAS.match(normal):
        return {'intencion': 'gracias'}
    if AFIRMACION.match(normal):
        return {'intencion': 'afirmacion'}
    if AYUDA.match(normal):
        return {'intencion': 'ayuda'}
    m = AYUDA_TEMA.match(normal)
    if m:
        return {'intencion': 'ayuda', 'tema': m.group('tema')}
    if AYUDA_TAREAS.match(normal):
        # «formato», «plantilla», «ficha»: la ficha; «cómo creo una tarea», «ejemplos»: crear en una frase
        return {'intencion': 'ayuda_tareas', 'tema': 'ficha' if re.search(r'formato|plantilla|ficha', normal) else 'crear'}
    if LISTAR_CARPETAS.match(normal):
        return {'intencion': 'listar_carpetas'}
    if LISTAR_GRUPOS.match(normal):
        return {'intencion': 'listar_grupos'}

    m = SELECCION.match(normal)
    if m:
        num = m.group('num')
        return {'intencion': 'seleccion', 'numero': ORDINALES.get(num) or int(num)}
    if TODOS.match(normal):
        return {'intencion': 'seleccion_todos'}
    if NEGACION.match(normal):
        return {'intencion': 'negacion'}

    if LISTAR_RECORDATORIOS.match(normal):
        return {'intencion': 'listar_recordatorios'}

    if any(patron.match(normal) for patron in LISTAR_CORREOS):
        return {'intencion': 'listar_correos'}
    if CORREOS_TODOS_LEIDOS.match(normal):
        return {'intencion': 'correo_accion', 'accion': 'leido', 'todos': True}
    m = CORREO_ACCION.match(normal)
    if m:
        verbo = m.group('verbo')
        accion = 'archivar' if verbo.startswith('archiva') else 'borrar' if verbo.startswith(('borra', 'elimina'))             else 'leido' if verbo.startswith('marca') else 'abrir'
        return {'intencion': 'correo_accion', 'accion': accion, 'numero': int(m.group('n'))}

    m = CANCELAR_RECORDATORIO.match(normal)
    if m:
        return {'intencion': 'cancelar_recordatorio', 'objeto': _recortar(original, *m.span('objeto'))}

    m = RECORDATORIO.match(normal)
    if m:
        resultado = _interpretar_recordatorio(original[m.start('resto'):], ahora)
        if resultado:
            momento, mensaje = resultado
            if not mensaje:
                return None
            return {'intencion': 'recordatorio', 'cuando': momento.strftime('%Y-%m-%d %H:%M'),
                    'texto': mensaje[0].upper() + mensaje[1:]}

        # Sin hora: con día, se avisa ese día a las 9:00; sin día, el bot pregunta cuándo
        fecha, mensaje = extraer_fecha(original[m.start('resto'):], hoy)
        mensaje = re.sub(r'(?i)^(?:de\s+que|que|de|para)\s+', '', mensaje.strip(' ,.:;-'))
        if not mensaje:
            return None
        mensaje = mensaje[0].upper() + mensaje[1:]
        if fecha and fecha > hoy:
            return {'intencion': 'recordatorio', 'cuando': f'{fecha.isoformat()} 09:00', 'texto': mensaje,
                    'hora_por_defecto': True}
        return {'intencion': 'recordatorio_sin_hora', 'texto': mensaje, 'fecha': fecha.isoformat() if fecha else ''}

    m = LISTAR_EVENTOS.match(normal)
    if m:
        return {'intencion': 'listar_eventos', 'periodo': m.group('periodo') or '',
                'categoria': CATEGORIA_POR_PALABRA.get(m.group('tipo'))}

    filtro_tareas = _interpretar_filtro_tareas(original, normal)
    if filtro_tareas:
        return filtro_tareas

    # "qué tengo hoy en el grupo Familia", "qué tengo esta semana de la carpeta Uni": la agenda de ahí
    m = AGENDA_DE.match(normal)
    if m:
        accion = interpretar(original[:m.start('cola')], hoy, ahora)
        if accion and accion.get('intencion') == 'listar' and not accion.get('persona') and not accion.get('filtro'):
            accion[m.group('tipo')] = _recortar(original, *m.span('valor')).strip(' «»"\'')
            return accion

    # "qué tengo esta semana" -> agenda completa (eventos, tareas y recordatorios);
    # "tareas de esta semana" -> solo tareas
    solo_tareas = bool(re.search(r'\btareas\b', normal))
    for patron in LISTAR:
        m = patron.match(normal)
        if m:
            grupos = m.groupdict()
            return {'intencion': 'listar', 'periodo': grupos.get('periodo') or '',
                    'filtro': grupos.get('filtro') or '', 'persona': '', 'solo_tareas': solo_tareas}

    m = LISTAR_FECHA.match(normal)
    if m and _es_solo_fecha(original[m.start('cuando'):m.end('cuando')], hoy):
        return {'intencion': 'listar', 'periodo': normal[m.start('cuando'):m.end('cuando')], 'filtro': '',
                'persona': '', 'solo_tareas': solo_tareas}

    m = LISTAR_ALGO.match(normal)
    if m:
        periodo = normal[m.start('cuando'):m.end('cuando')]
        if _es_solo_fecha(original[m.start('cuando'):m.end('cuando')], hoy) or rango_periodo(periodo, hoy)[0]:
            return {'intencion': 'listar', 'periodo': periodo, 'filtro': '', 'persona': '', 'solo_tareas': False}

    for patron in LISTAR_PERSONA:
        m = patron.match(normal)
        if m:
            return {'intencion': 'listar', 'periodo': '', 'filtro': '', 'persona': _palabra(original, m, 'persona')}

    for patron in BORRAR_EVENTO:
        m = patron.match(normal)
        if m:
            return {'intencion': 'borrar_evento', 'objeto': _recortar(original, *m.span('objeto'))}

    for patron in (EVENTO_EXPLICITO, EVENTO_CUMPLE):
        m = patron.match(normal)
        if m:
            return _interpretar_evento(original[m.start('resto'):], hoy)

    m = CREAR.match(normal)
    if m:
        resto = original[m.start('resto'):]
        # "apunta el cumple de Marta el 23/10" es un evento, no una tarea
        if EVENTO_CUMPLE.match(normalizar(resto)):
            evento = _interpretar_evento(re.sub(r'(?i)^(?:el|mi)\s+', '', resto), hoy)
            if evento:
                return evento
        datos = _interpretar_creacion(resto, hoy, ahora)
        return dict(datos, intencion='crear') if datos else None

    # "tengo clase de Cálculo los lunes de 9 a 11", "tengo examen el jueves a las 16"
    m = EVENTO_TENGO.match(normal)
    if m:
        evento = _interpretar_evento(original[m.start('resto'):], hoy, explicito=False)
        if evento:
            return evento

    # Carpeta y grupo de una tarea: antes que mover ("mueve X a la carpeta Y") y que borrar ("quita X de la carpeta")
    m = CARPETA_TAREA.match(normal)
    if m:
        return {'intencion': 'carpeta', 'objeto': _recortar(original, *m.span('objeto')),
                'carpeta': _recortar(original, *m.span('carpeta')).strip('«»"\'')}
    m = SACAR_CARPETA.match(normal)
    if m:
        return {'intencion': 'carpeta', 'objeto': _recortar(original, *m.span('objeto')), 'carpeta': ''}
    m = DEJAR_COMPARTIR.match(normal)
    if m:
        return {'intencion': 'compartir', 'objeto': _recortar(original, *m.span('objeto')), 'grupo': ''}
    m = COMPARTIR.match(normal)
    if m and m.group('objeto'):
        return {'intencion': 'compartir', 'objeto': _recortar(original, *m.span('objeto')),
                'grupo': _recortar(original, *m.span('grupo')).strip('«»"\'')}

    # El orden importa: "cambia la importancia de X a alta" o "quita la fecha de X"
    # no deben confundirse con mover ni borrar
    for patron in CAMBIAR_IMPORTANCIA:
        m = patron.match(normal)
        if m:
            nivel = {'alta': 'Alta', 'media': 'Media', 'baja': 'Baja'}.get(m.group('imp'), 'Alta')
            return {'intencion': 'importancia', 'objeto': _recortar(original, *m.span('objeto')), 'importancia': nivel}

    for patron in RENOMBRAR:
        m = patron.match(normal)
        if m:
            nuevo = _recortar(original, *m.span('nuevo')).strip('«»"\'')
            return {'intencion': 'renombrar', 'objeto': _recortar(original, *m.span('objeto')),
                    'nombre': nuevo[:1].upper() + nuevo[1:]}

    accion = _interpretar_poner_fecha(original, normal, hoy, ahora) or _interpretar_edicion(original, normal, hoy, ahora)
    if accion:
        return accion

    m = QUITAR_FECHA.match(normal)
    if m:
        return {'intencion': 'mover', 'objeto': _recortar(original, *m.span('objeto')), 'fecha_limite': '',
                'hora_limite': ''}

    for patron in ASIGNAR:
        m = patron.match(normal)
        if m:
            return {'intencion': 'asignar', 'objeto': _recortar(original, *m.span('objeto')),
                    'persona': _palabra(original, m, 'persona')}

    for intencion, patrones in (('completar', COMPLETAR), ('empezar', EMPEZAR), ('borrar', [BORRAR])):
        for patron in patrones:
            m = patron.match(normal)
            if m:
                objeto = _recortar(original, *m.span('objeto'))
                return {'intencion': intencion, 'objeto': objeto} if objeto else None


    return None


# --- Listas de tareas en un mensaje ---------------------------------------------------------
# "Apunta:\n- pan\n- llamar a Marta mañana", "- X\n- Y", varias fichas separadas por una línea en blanco
# o una petición por línea. Los datos de la cabecera ("Apunta para el viernes, carpeta Uni:") valen
# para todas las tareas de la lista que no digan otra cosa.

MAX_LISTA = 30
_VINETA = re.compile(r'^\s*(?:[-•*·–—▪◦►>✓✔☐□]|\d{1,2}\s*[.)º-]|\[\s?[xX]?\s?\])\s*')
CABECERA_LISTA = re.compile(r'^(?:por\s+favor\s+)?(?:apunta(?:me)?|anade(?:me)?|agrega(?:me)?|crea(?:me)?|mete(?:me)?|'
                            r'nuevas?\s+tareas?|tareas?|tengo\s+que|hay\s+que|pendientes?|to\s*-?\s*do|'
                            r'lista(?:\s+de\s+(?:tareas|cosas|pendientes))?)\b(?P<resto>.*)$')
_RELLENO_CABECERA = re.compile(r'^\s*(?:(?:estas|las\s+siguientes|siguientes|lo\s+siguiente|unas|las|varias|todo\s+esto|esto)\s*)?'
                               r'(?:tareas|cosas)?\b\s*')
# Una línea de la lista que ya dice qué es ("recuérdame…", "añade al calendario…") se respeta tal cual
_ORDEN_EXPLICITA = (CREAR, RECORDATORIO, EVENTO_EXPLICITO, EVENTO_CUMPLE)
_COMUNES = ('fecha_limite', 'hora_limite', 'importancia', 'persona', 'carpeta', 'grupo')


class ListaDemasiadoLarga(ValueError):
    pass


def _campos_cabecera(resto, hoy, ahora):
    """Datos comunes de la cabecera: 'para el viernes, carpeta Universidad' -> {fecha_limite, carpeta…}."""
    resto = resto.strip(' :.-,')
    if not resto:
        return {}
    datos = _interpretar_creacion('Tarea ' + resto, hoy, ahora) or {}
    return {k: v for k, v in datos.items() if k in _COMUNES and v and not (k == 'importancia' and v == 'Media')}


def _como_peticion(linea):
    """'comprar pan' -> 'apunta comprar pan'; 'recuérdame…' o 'añade al calendario…' se dejan como están."""
    texto = _VINETA.sub('', linea, count=1).strip()
    if any(patron.match(normalizar(texto)) for patron in _ORDEN_EXPLICITA):
        return texto
    return f'apunta {texto}'


def dividir_lista(texto, hoy=None, ahora=None):
    """Si el mensaje es una lista, devuelve (peticiones, datos comunes de la cabecera); si no, None.

    Lanza ListaDemasiadoLarga si trae más de MAX_LISTA cosas.
    """
    if ahora is None:
        ahora = datetime.combine(hoy, datetime.now().time()) if hoy else datetime.now()
    hoy = hoy or ahora.date()

    # Varias fichas separadas por líneas en blanco
    bloques = [b.strip() for b in re.split(r'\n\s*\n', texto) if b.strip()]
    if len(bloques) > 1 and all(es_ficha(b) for b in bloques):
        return _comprobar_tamano(bloques), {}
    if es_ficha(texto):
        return None

    lineas = [linea.strip() for linea in texto.split('\n') if linea.strip()]
    if len(lineas) < 2:
        return None

    # Cabecera: "Apunta:", "Tareas para mañana:", "Apunta estas tareas" (sin nada más que datos)
    primera = normalizar(lineas[0])
    m = CABECERA_LISTA.match(primera) if not _VINETA.match(lineas[0]) else None
    if m:
        resto = _RELLENO_CABECERA.sub('', primera[m.start('resto'):], count=1)
        tiene_dos_puntos = lineas[0].rstrip().endswith(':')
        if tiene_dos_puntos or not resto.strip(' .'):
            # Del original (con mayúsculas y tildes) para los nombres de carpeta y grupo; normalizar
            # no cambia la longitud del texto, así que las posiciones valen en los dos
            resto_original = lineas[0][m.start('resto'):]
            relleno = _RELLENO_CABECERA.match(normalizar(resto_original))
            comunes = _campos_cabecera(resto_original[relleno.end():] if relleno else resto_original, hoy, ahora)
            return _comprobar_tamano([_como_peticion(linea) for linea in lineas[1:]]), comunes

    # Sin cabecera: todas las líneas con viñeta o número
    if all(_VINETA.match(linea) for linea in lineas):
        return _comprobar_tamano([_como_peticion(linea) for linea in lineas]), {}

    # Una petición por línea, solo si cada línea se entiende por sí sola
    if all(interpretar(linea, hoy, ahora) for linea in lineas):
        return _comprobar_tamano(lineas), {}
    return None


def _comprobar_tamano(peticiones):
    if len(peticiones) > MAX_LISTA:
        raise ListaDemasiadoLarga(f'Como mucho {MAX_LISTA} cosas por mensaje (me has mandado {len(peticiones)}). '
                                  'Pártelo en varios mensajes.')
    return peticiones


def aplicar_comunes(accion, comunes, texto='', hoy=None):
    """Rellena una tarea de la lista con los datos de la cabecera que ella no diga.

    texto: la línea de la tarea. Si solo dice la hora ("entregar a las 14:00"), el día es el de la cabecera.
    """
    if not comunes or not accion or accion.get('intencion') != 'crear':
        return accion
    accion = dict(accion)
    solo_hora = accion.get('hora_limite') and extraer_fecha(texto, hoy or datetime.now().date())[0] is None
    if comunes.get('fecha_limite') and (not accion.get('fecha_limite') or solo_hora):
        accion['fecha_limite'] = comunes['fecha_limite']
        accion['hora_limite'] = accion.get('hora_limite') or comunes.get('hora_limite', '')
    if accion.get('importancia', 'Media') == 'Media' and comunes.get('importancia'):
        accion['importancia'] = comunes['importancia']
    for campo in ('persona', 'carpeta', 'grupo'):
        if not accion.get(campo) and comunes.get(campo):
            accion[campo] = comunes[campo]
    return accion


# --- Varias peticiones en un mismo mensaje (sobre todo en audios) ------------------------

# Palabras con las que empieza una petición nueva
_INICIO_PETICION = (r'(?:apunta(?:me)?|anade(?:me)?|agrega(?:me)?|crea(?:me)?|pon(?:me)?|mete|recuerda(?:me)?|'
                    r'avisa(?:me)?|tengo|tenemos|hay\s+que|(?:el|mi)\s+cumple|nueva\s+tarea|nuevo\s+evento|'
                    r'borra|elimina|cancela|mueve|marca|he\s+terminado|ya\s+he\s+terminado|reserva(?:r|me|nos)?)\b')
# Solo se corta si la petición nueva va detrás de un conector: así "recuérdame que tengo que llamar" no se parte
_CORTE = re.compile(
    r'(?:\s*[,.;]\s*|\s+)(?:y\s+(?:luego|despues|tambien|ademas)|y|tambien|ademas|luego|despues|otra\s+cosa|'
    r'por\s+otro\s+lado)?\s*(?:,\s*)?(?=' + _INICIO_PETICION + ')'
)
_CONECTOR_FINAL = re.compile(r'(?:\s*[,.;]|\s+(?:y|tambien|ademas|luego|despues|vale|eh|pues))+\s*$')


def dividir_peticiones(texto):
    """'apunta X y recuérdame Y y tengo Z' -> ['apunta X', 'recuérdame Y', 'tengo Z'].

    Un mensaje con una sola petición se devuelve tal cual (en una lista de un elemento).
    """
    normal = normalizar(texto)
    cortes = []
    for m in _CORTE.finditer(normal):
        antes = normal[:m.start()]
        # Hace falta un conector explícito (o puntuación), salvo al principio del mensaje
        conector = normal[m.start():m.end()].strip(' ')
        if m.start() == 0 or not conector:
            continue
        cortes.append((m.start(), m.end()))
    if not cortes:
        return [texto]

    partes, inicio = [], 0
    for corte_inicio, corte_fin in cortes:
        partes.append(texto[inicio:corte_inicio])
        inicio = corte_fin
    partes.append(texto[inicio:])

    limpias = []
    for parte in partes:
        parte = _CONECTOR_FINAL.sub('', parte.strip()).strip(' ,.;')
        if parte:
            limpias.append(parte)
    return limpias or [texto]


# --- Filtro de tareas: "tareas importantes sin fecha", "tareas en curso de Marta"... ----------

_INICIO_TAREAS = re.compile(r'^(?:y\s+)?(?:(?:que|cuales|dime|ensename|muestrame|ver|lista\s+de|mis|las|todas\s+las)\s+)*tareas\b')
_FILTROS_TAREA = [
    ('ignorar', re.compile(r'(?:pendientes|que\s+tengo|que\s+hay|tengo|hay|que\s+son|que\s+esten|y|con\s+fecha\s+o\s+sin\s+ella)\b')),
    ('sin_fecha', re.compile(r'sin\s+(?:fecha(?:\s+limite)?|plazo|dia)\b')),
    ('con_fecha', re.compile(r'con\s+(?:fecha(?:\s+limite)?|plazo)\b')),
    ('importancia', re.compile(r'(?:de\s+|con\s+)?(?:importancia|prioridad)\s+(?P<valor>alta|media|baja)\b')),
    ('importancia', re.compile(r'(?:de\s+|con\s+)?(?P<valor>alta|media|baja)\s+(?:importancia|prioridad)\b')),
    ('importancia', re.compile(r'(?P<valor>importantes|urgentes|poco\s+importantes)\b')),
    ('status', re.compile(r'(?P<valor>en\s+curso|empezadas|sin\s+empezar|terminadas|hechas|completadas|acabadas)\b')),
    ('atrasadas', re.compile(r'(?:atrasadas|vencidas|retrasadas)\b')),
    ('periodo', re.compile(r'(?:(?:de|para|del|que\s+vencen)\s+)?' + _PERIODO + r'\b')),
    # Carpeta y grupo van antes que persona ("de la carpeta X" no es de la persona "la") y llegan hasta el final
    ('carpeta', re.compile(r'(?:(?:de|en)\s+(?:la\s+|mi\s+)?)?carpeta\s+(?P<valor>.+?)\s*[?!.]*$')),
    ('grupo', re.compile(r'(?:(?:del|de|en\s+el)\s+)?grupo\s+(?P<valor>.+?)\s*[?!.]*$')),
    ('personales', re.compile(r'(?:personales|sin\s+grupo|(?:que\s+no\s+son\s+)?de\s+ningun\s+grupo|solo\s+para\s+mi)\b')),
    ('persona', re.compile(r'(?:de|asignadas\s+a|para)\s+(?P<valor>[a-z]+)\b')),
]
_VALOR_FILTRO = {'alta': 'Alta', 'importantes': 'Alta', 'urgentes': 'Alta', 'media': 'Media', 'baja': 'Baja',
                 'poco importantes': 'Baja', 'en curso': 'En Curso', 'empezadas': 'En Curso',
                 'sin empezar': 'Sin Empezar', 'terminadas': 'Terminado', 'hechas': 'Terminado',
                 'completadas': 'Terminado', 'acabadas': 'Terminado'}


def _interpretar_filtro_tareas(original, normal):
    """'tareas importantes sin fecha' -> intención listar_tareas con sus filtros; None si sobra algo."""
    m = _INICIO_TAREAS.match(normal)
    if not m:
        return None
    filtros = {}
    posicion = m.end()
    while True:
        resto = normal[posicion:]
        espacios = len(resto) - len(resto.lstrip(' ,'))
        posicion += espacios
        if not normal[posicion:].strip(' ?!.¿¡'):
            break
        for nombre, patron in _FILTROS_TAREA:
            f = patron.match(normal, posicion)
            if f:
                if nombre == 'persona':
                    filtros['persona'] = original[f.start('valor'):f.end('valor')].capitalize()
                elif nombre in ('carpeta', 'grupo'):
                    filtros[nombre] = original[f.start('valor'):f.end('valor')].strip(' «»"\'')
                elif nombre == 'periodo':
                    filtros['periodo'] = f.group('periodo')
                elif nombre in ('importancia', 'status'):
                    filtros[nombre] = _VALOR_FILTRO[re.sub(r'\s+', ' ', f.group('valor'))]
                elif nombre != 'ignorar':
                    filtros[nombre] = True
                posicion = f.end()
                break
        else:
            return None  # hay algo que no es un filtro: que lo intenten las demás reglas
    return {'intencion': 'listar_tareas', 'filtros': filtros}


# --- Llamar al bot por su nombre: "Jarvis, dime qué tengo hoy" ------------------------------

def _nombres_bot():
    """'Jarvis' y cómo lo suele escribir el reconocedor de voz; NOMBRE_BOT en el .env añade otro."""
    import os
    nombres = ['jarvis', 'yarvis', 'llarvis', 'jarbis', 'yarbis', 'harvis', 'jarvi', 'yarvi']
    extra = normalizar(os.getenv('NOMBRE_BOT', '')).strip()
    return nombres + ([extra] if extra else [])


_MULETILLAS = r'oye|hey|ey|ok|okay|dime|porfa|por\s+favor|a\s+ver|eh|bueno|venga|hola|buenas|que\s+tal|como\s+estas|bot'
_SIGNOS = r'[\s,.;:!¡]*'


def quitar_llamada(texto):
    """Quita el nombre del bot y las muletillas del principio y del final.

    'Jarvis, dime qué tengo hoy' -> 'qué tengo hoy'; 'Oye Jarvis' -> 'hola' (un saludo);
    'ok' o 'vale' se dejan tal cual (son respuestas a una pregunta del bot).
    """
    nombres = '|'.join(_nombres_bot())
    inicio = re.compile(rf'{_SIGNOS}(?:{nombres}|{_MULETILLAS})\b{_SIGNOS}')
    final = re.compile(rf'{_SIGNOS}(?:{nombres}|por\s+favor|porfa|gracias)\b[\s.!?]*$')

    resto = texto.strip()
    llamado = False
    while True:
        m = inicio.match(normalizar(resto))
        if not m or m.end() == 0:
            break
        llamado = llamado or bool(re.search(rf'\b(?:{nombres}|hola|buenas|hey|oye|dime)\b', normalizar(resto[:m.end()])))
        resto = resto[m.end():]
    while True:
        m = final.search(normalizar(resto))
        if not m or m.start() == 0:
            break
        resto = resto[:m.start()]
    resto = resto.strip()

    if not resto:
        # Solo "Jarvis", "hola Jarvis"... es un saludo; "ok", "vale"... se respeta tal cual
        return 'hola' if llamado else texto.strip()
    return resto


def es_deshacer(texto):
    return bool(DESHACER.match(normalizar(texto.strip().lstrip('¿¡ '))))
