# Get A Job 🎯

Asistente personal de búsqueda de empleo: encuentra ofertas junior, las filtra contra tu perfil, las analiza con Gemini y te prepara todo por Telegram para aplicar manualmente en 1-2 minutos.

**No aplica automáticamente a nada** — respeta los términos de los portales; tú tienes la última palabra.

## Componentes

- **`job_hunter.py`** — pipeline de búsqueda: GetOnBoard (API) + Computrabajo (scraping respetuoso, delay 5-8s), dedupe por URL limpio y por título+empresa, filtros duros (senior, inglés B2+), enriquecimiento con la descripción completa, análisis con Gemini (match 0-100, habilidades a resaltar, párrafo de presentación) con caché, y notificación por Telegram.
- **`bot_listener.py`** — bot de Telegram por long polling (sin webhook ni dominio): conversación en lenguaje natural restringida a búsqueda de empleo, comandos `/buscar` `/estado` `/umbral` `/aplique`, recepción de hoja de vida en PDF para actualizar el perfil, y búsqueda automática cada N horas.
- **n8n** (opcional) — registro de aplicaciones en Supabase vía webhook y recordatorios de seguimiento a los 5 días por Telegram.

## Configuración

```
pip install -r requirements.txt
```

Crear `.env` (nunca se commitea):

```
GEMINI_API_KEY=...
TELEGRAM_TOKEN=...
TELEGRAM_CHAT_ID=...        # el bot lo detecta solo si le envías /start
MIN_MATCH=0                 # match mínimo de Gemini para notificar
AUTO_SEARCH_HOURS=8         # búsqueda automática (0 = apagada)
N8N_WEBHOOK_APLICACION=...  # opcional, para /aplique
```

Crear `perfil.md` con tu perfil profesional (se usa como contexto de Gemini; tampoco se commitea).

## Uso

```
py job_hunter.py      # una corrida de búsqueda
py -u bot_listener.py # bot interactivo + búsquedas automáticas
```
