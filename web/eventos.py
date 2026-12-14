"""Eventos del calendario (clases, cumpleaños...): validación y cálculo de repeticiones."""
from datetime import date, datetime, timedelta

import db
from db import DatosNoValidos

CATEGORIAS = ['Clase', 'Cumpleaños', 'Reunión', 'Examen', 'Otro']
REPETICIONES = {'': 'No se repite', 'diaria': 'Cada día', 'semanal': 'Cada semana', 'quincenal': 'Cada 2 semanas',
                'mensual': 'Cada mes', 'anual': 'Cada año'}
# Las que pueden tener fecha de fin y partirse en "este y los siguientes" (los cumpleaños no)
CON_FIN = ('diaria', 'semanal', 'quincenal', 'mensual')
EMOJI_CATEGORIA = {'Clase': '📚', 'Cumpleaños': '🎂', 'Reunión': '👥', 'Examen': '📝', 'Otro': '📌'}
# Lo que puede durar como mucho un evento (en días) según cada cuánto se repite: si durase más, se
# montaría sobre su siguiente repetición
DURACION_MAXIMA = {'': 366, 'diaria': 1, 'semanal': 7, 'quincenal': 14, 'mensual': 28, 'anual': 365}
NOMBRE_REPETICION = {'diaria': 'cada día', 'semanal': 'cada semana', 'quincenal': 'cada 2 semanas', 'mensual': 'cada mes',
                     'anual': 'cada año'}
DIAS_CORTOS = ['lun', 'mar', 'mié', 'jue', 'vie', 'sáb', 'dom']


def _hora(valor, campo):
    valor = (valor or '').strip()[:5]
    if valor:
        try:
            datetime.strptime(valor, '%H:%M')
        except ValueError as error:
            raise DatosNoValidos(f'{campo} no válida (usa HH:MM)') from error
    return valor


def validar(datos, existente=None):
    """Normaliza los datos de un evento o lanza DatosNoValidos con un mensaje para el usuario.

    existente: el evento que se modifica (para comprobar si se puede cambiar con quién se comparte).
    """
    titulo = (datos.get('titulo') or '').strip()
    if not titulo:
        raise DatosNoValidos('El evento necesita un título')

    categoria = datos.get('categoria') or 'Otro'
    if categoria not in CATEGORIAS:
        raise DatosNoValidos(f'Categoría no válida. Usa una de: {", ".join(CATEGORIAS)}')

    try:
        fecha = date.fromisoformat(datos.get('fecha') or '')
    except ValueError as error:
        raise DatosNoValidos('Fecha no válida') from error

    hora_inicio = _hora(datos.get('hora_inicio'), 'Hora de inicio')
    hora_fin = _hora(datos.get('hora_fin'), 'Hora de fin')
    if hora_fin and not hora_inicio:
        raise DatosNoValidos('Si pones hora de fin, pon también la de inicio')

    repeticion = datos.get('repeticion') or ''
    if repeticion not in REPETICIONES:
        raise DatosNoValidos('Repetición no válida')

    fecha_fin = _fecha_fin(datos, fecha, existente)
    if fecha_fin is None and hora_fin and hora_fin <= hora_inicio:
        if hora_fin == hora_inicio:
            raise DatosNoValidos('La hora de fin tiene que ser distinta de la de inicio')
        fecha_fin = fecha + timedelta(days=1)  # "de 23:00 a 01:00": termina al día siguiente
    if fecha_fin is not None:
        if hora_inicio and not hora_fin:
            raise DatosNoValidos(f'Pon la hora a la que termina el {fecha_corta(fecha_fin)}')
        _comprobar_duracion(fecha, hora_inicio, fecha_fin, hora_fin, repeticion)

    hasta = (datos.get('hasta') or '') if repeticion in CON_FIN else ''
    if hasta:
        try:
            fin = date.fromisoformat(hasta)
        except ValueError as error:
            raise DatosNoValidos('Fecha de fin no válida') from error
        if fin < fecha:
            raise DatosNoValidos('La fecha de fin de la repetición es anterior al inicio')

    resultado = {'titulo': titulo, 'categoria': categoria, 'fecha': fecha.isoformat(), 'hora_inicio': hora_inicio,
                 'hora_fin': hora_fin, 'repeticion': repeticion, 'hasta': hasta,
                 'fecha_fin': fecha_fin.isoformat() if fecha_fin else ''}
    # Encargado (un miembro del grupo, mencionado con @): solo tiene sentido en los eventos de grupo
    if 'persona' in datos:
        resultado['persona'] = ' '.join(str(datos.get('persona') or '').split())[:60]
    elif existente is not None:
        resultado['persona'] = existente.get('persona') or ''
    if 'grupo_id' in datos:
        resultado['grupo_id'] = db.comprobar_grupo('eventos', datos.get('grupo_id'), existente)
    elif existente is not None:
        resultado['grupo_id'] = existente.get('grupo_id')  # las partes de una serie siguen en su grupo
    return resultado


def fecha_corta(dia):
    """date -> 'dom 30/11'."""
    return f'{DIAS_CORTOS[dia.weekday()]} {dia:%d/%m}'


def dias_que_dura(evento):
    """Cuántos días después de empezar termina (0: el mismo día)."""
    if not evento.get('fecha_fin'):
        return 0
    return max(0, (date.fromisoformat(evento['fecha_fin']) - date.fromisoformat(evento['fecha'])).days)


def _fecha_fin(datos, fecha, existente):
    """La fecha de fin pedida (date), o None si termina el mismo día en que empieza.

    Si se mueve un evento de varios días sin decir dónde termina, sigue durando lo mismo.
    """
    texto = (datos.get('fecha_fin') or '').strip()
    if existente is not None and existente.get('fecha_fin') and texto == existente['fecha_fin'] \
            and fecha.isoformat() != existente['fecha']:
        texto = (fecha + timedelta(days=dias_que_dura(existente))).isoformat()
    if not texto:
        return None
    try:
        fin = date.fromisoformat(texto)
    except ValueError as error:
        raise DatosNoValidos('Fecha de fin no válida') from error
    if fin < fecha:
        raise DatosNoValidos('El evento no puede terminar antes de empezar')
    return fin if fin > fecha else None


def _comprobar_duracion(fecha, hora_inicio, fecha_fin, hora_fin, repeticion):
    if hora_inicio:
        inicio = datetime.combine(fecha, datetime.strptime(hora_inicio, '%H:%M').time())
        fin = datetime.combine(fecha_fin, datetime.strptime(hora_fin, '%H:%M').time())
        if fin <= inicio:
            raise DatosNoValidos('El evento tiene que terminar después de empezar')
        dura = (fin - inicio).total_seconds() / 86400
    else:
        dura = (fecha_fin - fecha).days + 1  # de todo el día: cuenta el último también
    maximo = DURACION_MAXIMA[repeticion]
    if repeticion and dura > maximo or (repeticion == 'diaria' and not hora_inicio):
        raise DatosNoValidos(f'Un evento que se repite {NOMBRE_REPETICION[repeticion]} no puede durar tanto: '
                             'se montaría sobre su siguiente repetición')
    if not repeticion and dura > maximo:
        raise DatosNoValidos('Un evento puede durar como mucho un año')


def _mismo_dia_en(anio, fecha):
    """El 29 de febrero se celebra el 28 en los años no bisiestos."""
    try:
        return fecha.replace(year=anio)
    except ValueError:
        return fecha.replace(year=anio, day=28)


def dia_del_mes(anio, mes, dia):
    """El día «dia» de ese mes; si el mes es más corto (el 31 en abril), su último día."""
    for d in range(dia, 27, -1):
        try:
            return date(anio, mes, d)
        except ValueError:
            continue
    return date(anio, mes, min(dia, 28))


def sumar_meses(fecha, meses, dia=None):
    total = fecha.year * 12 + fecha.month - 1 + meses
    return dia_del_mes(total // 12, total % 12 + 1, dia or fecha.day)


def _fechas(evento, desde, hasta):
    inicio = date.fromisoformat(evento['fecha'])
    if evento['repeticion'] in CON_FIN and evento['hasta']:
        hasta = min(hasta, date.fromisoformat(evento['hasta']))
    if evento['repeticion'] == 'diaria':
        dia = max(inicio, desde)
        while dia <= hasta:
            yield dia
            dia += timedelta(days=1)
    elif evento['repeticion'] == 'mensual':
        # Cada mes el mismo día que el primero (o el último día, si ese mes no lo tiene)
        meses = max(0, (desde.year - inicio.year) * 12 + desde.month - inicio.month)
        dia = sumar_meses(inicio, meses)
        while dia <= hasta:
            if dia >= desde:
                yield dia
            meses += 1
            dia = sumar_meses(inicio, meses)
    elif evento['repeticion'] in ('semanal', 'quincenal'):
        semanas = 2 if evento['repeticion'] == 'quincenal' else 1
        primera = inicio if desde <= inicio else inicio + timedelta(weeks=semanas * -(-(desde - inicio).days // (7 * semanas)))
        while primera <= hasta:
            yield primera
            primera += timedelta(weeks=semanas)
    elif evento['repeticion'] == 'anual':
        for anio in range(max(desde.year, inicio.year), hasta.year + 1):
            dia = _mismo_dia_en(anio, inicio)
            if desde <= dia <= hasta:
                yield dia
    elif desde <= inicio <= hasta:
        yield inicio


def _externos(desde, hasta):
    """Los eventos de los otros calendarios de Google del usuario, con la forma de una ocurrencia.

    Solo para verlos: llevan externo=True, el nombre de su calendario y el enlace para abrirlos en Google.
    """
    import reglas  # aquí, para no cargar el motor de reglas si no hace falta
    lista = []
    for e in db.eventos_externos_en(db.id_dueno(), desde.isoformat(), hasta.isoformat()):
        if e['cumple']:
            categoria = 'Cumpleaños'
        else:
            normal = reglas.normalizar(e['titulo'])
            categoria = next((c for patron, c in reglas.CATEGORIA_EVENTO if patron.search(normal)), 'Otro')
        dias = (date.fromisoformat(e['fecha_fin']) - date.fromisoformat(e['fecha'])).days if e['fecha_fin'] else 0
        lista.append({'id': f'g-{e["cal_id"]}-{e["uid"]}', 'externo': True, 'calendario': e['calendario'],
                      'color': e['color'], 'enlace': e['enlace'], 'titulo': e['titulo'], 'categoria': categoria,
                      'fecha': e['fecha'], 'fecha_inicio': e['fecha'], 'fecha_fin': e['fecha_fin'], 'dias': dias,
                      'hora_inicio': e['hora_inicio'], 'hora_fin': e['hora_fin'], 'repeticion': '', 'hasta': '',
                      'grupo_id': None, 'persona': ''})
    return lista


def en_rango(desde, hasta, externos=False):
    """Ocurrencias de todos los eventos entre dos fechas (incluidas), ordenadas por fecha y hora.

    Cada ocurrencia es el evento con 'fecha' = el día en que empieza esa vez, 'fecha_fin' = el día en que
    termina (vacío si es el mismo), 'dias' = cuántos días después termina y 'fecha_inicio' = la fecha original.
    Con externos=True, también los de los otros calendarios de Google que el usuario ha elegido ver (solo
    para mostrarlos: no se pueden cambiar desde la app).
    """
    ocurrencias = _externos(desde, hasta) if externos else []
    excepciones = db.excepciones_por_evento()
    for evento in db.listar_eventos():
        quitados = excepciones.get(evento['id'], set())
        dura = dias_que_dura(evento)
        # Uno de varios días que empezó antes de 'desde' también está en el rango mientras dure
        for dia in _fechas(evento, desde - timedelta(days=dura), hasta):
            if dia.isoformat() not in quitados:
                fin = (dia + timedelta(days=dura)).isoformat() if dura else ''
                ocurrencias.append(dict(evento, fecha=dia.isoformat(), fecha_inicio=evento['fecha'], fecha_fin=fin,
                                        dias=dura))
    # Los de todo el día (sin hora) van primero en su día
    return sorted(ocurrencias, key=lambda e: (e['fecha'], e['hora_inicio'], e['titulo']))


def horario(evento):
    """'09:00–11:00', '23:00 → dom 30/11 01:00' (si termina otro día), 'hasta el dom 30/11' (de varios días enteros)."""
    if evento.get('fecha_fin'):
        fin = fecha_corta(date.fromisoformat(evento['fecha_fin']))
        if evento['hora_inicio']:
            return f'{evento["hora_inicio"]} → {fin} {evento["hora_fin"]}'
        return f'hasta el {fin}'
    if evento['hora_inicio'] and evento['hora_fin']:
        return f'{evento["hora_inicio"]}–{evento["hora_fin"]}'
    return evento['hora_inicio']


ALCANCES = ('uno', 'siguientes', 'serie')


def ocurre_el(evento, dia):
    """True si el evento (con sus repeticiones) cae ese día."""
    return any(True for _ in _fechas(evento, dia, dia))


def proxima_ocurrencia(evento, desde):
    """Primer día en que cae el evento a partir de `desde` (sin contar los días quitados), o None."""
    quitados = db.excepciones_por_evento().get(evento['id'], set())
    for dia in _fechas(evento, desde, desde + timedelta(days=800)):
        if dia.isoformat() not in quitados:
            return dia
    return None


def borrar(evento, alcance='serie', dia=None):
    """Borra un evento: solo un día ('uno'), ese día y los siguientes ('siguientes') o toda la serie."""
    if alcance == 'serie' or not evento['repeticion']:
        db.borrar_evento(evento['id'])
        return
    if dia is None or not ocurre_el(evento, dia):
        raise DatosNoValidos('Ese día no hay ninguna repetición de este evento')
    if alcance == 'uno':
        db.anadir_excepcion(evento['id'], dia)
    elif alcance == 'siguientes':
        if evento['repeticion'] not in CON_FIN:
            raise DatosNoValidos('«Este y los siguientes» no vale para los que se repiten cada año')
        if dia <= date.fromisoformat(evento['fecha']):
            db.borrar_evento(evento['id'])  # desde el primero: es toda la serie
        else:
            db.guardar_evento(dict(evento, hasta=(dia - timedelta(days=1)).isoformat()), evento['id'])
    else:
        raise DatosNoValidos('Alcance no válido')


def modificar(evento, datos, alcance='serie', dia=None):
    """Guarda los cambios de un evento. Devuelve el id del evento resultante.

    'uno': ese día se quita de la serie y se crea un evento suelto con los cambios.
    'siguientes': la serie termina el día anterior y empieza una nueva desde ese día con los cambios.
    """
    if alcance == 'serie' or not evento['repeticion']:
        return db.guardar_evento(validar(datos, evento), evento['id'])
    if dia is None or not ocurre_el(evento, dia):
        raise DatosNoValidos('Ese día no hay ninguna repetición de este evento')
    if alcance == 'uno':
        nuevo = validar(dict(datos, repeticion='', hasta=''), evento)
        db.anadir_excepcion(evento['id'], dia)
        return db.guardar_evento(nuevo)
    if alcance == 'siguientes':
        if evento['repeticion'] not in CON_FIN:
            raise DatosNoValidos('«Este y los siguientes» no vale para los que se repiten cada año')
        nuevo = validar(dict(datos, fecha=datos.get('fecha') or dia.isoformat()), evento)
        borrar(evento, 'siguientes', dia)
        return db.guardar_evento(nuevo)
    raise DatosNoValidos('Alcance no válido')
