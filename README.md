# ToDoApp

Aplicación web tipo Notion para organizar tareas (tablero y tabla, con carpetas), calendario, recordatorios,
notas y el correo sin leer, con cuentas de usuario y grupos para compartir. Se usa desde la web (también
instalable como app en el móvil) y desde un asistente por WhatsApp y Telegram.

## Asistente por WhatsApp y Telegram

Puedes gestionar las tareas escribiendo en lenguaje natural por WhatsApp o por Telegram
(los dos a la vez, sobre las mismas tareas). Todo el procesamiento se hace en tu servidor:
no se usa ningún servicio de IA externo. Lo único externo son las propias plataformas de
mensajería (WhatsApp Cloud API de Meta y Bot API de Telegram), que entregan los mensajes.

Escribe *ayuda* en el chat para ver un menú de temas, y dentro de cada tema, subtemas más concretos
(botones en Telegram, lista en WhatsApp; también vale escribir *ayuda calendario*, *ayuda asignar* o el
número que sale al lado). Entiende, entre otras:

- Crear: "apunta llamar al dentista el viernes, urgente", "tengo que comprar pan mañana",
  "añade informe para el día 15 asignada a Marta"
- Consultar: "¿qué tengo hoy?", "qué tengo el viernes", "tareas esta semana",
  "tareas atrasadas / importantes / en curso", "¿qué tiene Marta?"
- Cambiar: "he terminado lo del dentista", "empiezo con el informe", "mueve la compra al lunes",
  "quita la fecha del informe", "cambia la importancia del informe a alta", "asigna el informe a Marta"
- Borrar: "borra la tarea del gimnasio" (siempre pide confirmación)
- Recordatorios: "recuérdame mañana a las 10 que tengo una reunión a las 11", "avísame en 20 minutos
  de sacar la ropa", "mis recordatorios", "cancela el recordatorio de la reunión". Llegan por el mismo
  canal (Telegram o WhatsApp) en el que se pidieron; en WhatsApp ver el límite de 24 h en `deploy/INSTALAR.md`.

Notas de voz: el bot las transcribe en el propio servidor con [Vosk](https://alphacephei.com/vosk/)
(modelo pequeño en español, sin servicios externos) y puede separar varias peticiones de un mismo
audio o mensaje: "apunta comprar pan y recuérdame a las cinco llamar a Marta y tengo examen el jueves".

Fechas en español: "mañana", "pasado mañana", "el viernes", "el lunes que viene", "25/10",
"3 de enero", "el día 15", "dentro de dos semanas", "el fin de semana"...
Las tareas se buscan por parecido ("lo del dentista" → "Llamar al dentista"); si hay varias, pregunta cuál.

### Cómo funciona

- `web/reglas.py` + `web/fechas.py`: motor de reglas que convierte la frase en una acción.
- `web/asistente.py`: ejecuta la acción, redacta la respuesta y gestiona las preguntas ("¿cuál?", "¿lo borro?").
- `web/whatsapp.py`: webhook de WhatsApp Cloud API (Meta llama a tu servidor: necesita dominio y HTTPS).
- `web/telegram_bot.py`: bot de Telegram por long polling (tu servidor pregunta a Telegram:
  no necesita dominio, HTTPS ni abrir puertos). Se arranca solo junto a la web si hay `TELEGRAM_TOKEN`.
  Comandos de menú: /hoy, /semana, /tareas, /sinfecha, /atrasadas, /recordatorios, /correos, /deshacer, /ayuda.
- `web/herramientas.py` y `web/db.py`: operaciones sobre las tareas en el SQLite que comparte con la web.
- `web/llm_local.py` (opcional, desactivado por defecto): pasa a un LLM local con [Ollama](https://ollama.com)
  lo que las reglas no entienden. Solo merece la pena con >= 8 GB de RAM y CPU con AVX2 o GPU
  (`OLLAMA_ENABLED=true` en el `.env`).

### Crear el bot de Telegram

1. En Telegram, abre @BotFather → `/newbot` → elige nombre y usuario del bot.
2. Copia el token en `TELEGRAM_TOKEN` del `.env` y reinicia el servicio.
3. Cada usuario conecta su Telegram desde la web, en *Conexiones* → *Conectar con Telegram* (se abre el bot
   y basta con pulsar *Iniciar*). No hace falta tocar el `.env` para cada persona; `TELEGRAM_ALLOWED_USERS`
   solo sirve para usar el bot antes de crear usuarios.

### Despliegue en el servidor con Docker

Todo corre en un contenedor (`Dockerfile` + `docker-compose.yml`). La base de datos se guarda
fuera, en la carpeta `data/`, así que reconstruir o actualizar el contenedor no borra las tareas.
El contenedor se reinicia solo si falla o si se reinicia el servidor.

Se ejecuta con el usuario `notion_bot` y Docker en modo *rootless*: el usuario no tiene sudo
ni pertenece al grupo `docker` (que equivale a ser root), así que el contenedor no tiene ningún
privilegio sobre el servidor. Los pasos completos de instalación están en `deploy/INSTALAR.md`.

Uso diario:

| Acción | Comando |
|---|---|
| Ver estado | `docker compose ps` |
| Ver logs | `docker compose logs -f` |
| Reiniciar (p. ej. tras cambiar el `.env`) | `docker compose up -d --force-recreate` |
| Actualizar tras cambiar el código | `docker compose up -d --build` |
| Parar | `docker compose down` |
| Copia de seguridad | `cp data/tareas.sqlite3 ~/tareas-$(date +%F).sqlite3` |

El contenedor solo escucha en `127.0.0.1:5000`; nginx lo publica (`deploy/nginx-notion.conf`, instrucciones
dentro y en `deploy/INSTALAR.md`):

1. HTTPS con certbot para la web y el webhook de WhatsApp. Necesitas el registro DNS `bot` → tu IP pública
   y los puertos 80/443 redirigidos en el router. La web pide usuario y contraseña en todas las páginas
   (salvo entrar, registrarse y las páginas legales) y nginx limita los intentos de entrar.
2. En developers.facebook.com → tu app → WhatsApp → Configuración: URL de callback
   `https://bot.tudominio.es/webhook/`, verify token = `WHATSAPP_VERIFY_TOKEN`, y suscríbete a `messages`.

Telegram no necesita nada de esto: funciona en cuanto el contenedor arranca.

El bot solo contesta a los usuarios aprobados en la web (con su Telegram conectado o el WhatsApp que les
active el administrador) y a los chats de `WHATSAPP_ALLOWED_NUMBERS` / `TELEGRAM_ALLOWED_USERS` del `.env`.

## Estructura del proyecto

```
/web
 ├── app.py                 servidor Flask (páginas y API)
 ├── db.py                  base de datos SQLite (data/tareas.sqlite3)
 ├── sesiones.py, usuarios.py, grupos.py, conexiones.py   cuentas, grupos y conexiones de cada usuario
 ├── asistente.py, reglas.py, fechas.py, herramientas.py, ayuda.py   el asistente del bot
 ├── whatsapp.py, telegram_bot.py, transcripcion.py       mensajería y notas de voz
 ├── google_cal.py, correo.py, avisos.py, resumen.py, copias.py, ...   tareas en segundo plano
 ├── templates/             páginas (Jinja); tareas.html usa Vue 3 desde CDN, sin compilar nada
 └── static/                css/app.css (todo el diseño), js/app.js, js/sw.js (app instalable)
/deploy                     instalación en el servidor (INSTALAR.md) y configuración de nginx
```

## Ejecutar en local

```powershell
pip install -r requirements.txt
copy .env.example .env      # y rellena lo que vayas a usar (todo es opcional salvo para el bot)
cd web
python app.py               # http://localhost:5000
```

La primera vez, crea el administrador con `python usuarios.py crear` (dentro de `web/`).
