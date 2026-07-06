#!/usr/bin/env python3
"""
Bot de Telegram para el Job Hunter — long polling, sin dominio ni webhook.
- Comandos: /buscar, /estado, /umbral N, /ayuda
- Lenguaje natural: responde con Gemini, restringido a búsqueda de empleo
- Acepta PDFs de hoja de vida y actualiza perfil.md (con respaldo)
Uso:  py bot_listener.py
"""

import io
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv, set_key

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
PERFIL_FILE = BASE_DIR / "perfil.md"
PERFIL_BACKUP = BASE_DIR / "perfil_backup.md"
STATE_FILE = BASE_DIR / "seen_jobs.json"
CACHE_FILE = BASE_DIR / "gemini_cache.json"

load_dotenv(ENV_FILE)
TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-2.5-flash"
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = "llama-3.3-70b-versatile"  # respaldo gratis si Gemini falla

API = f"https://api.telegram.org/bot{TOKEN}"
FILE_API = f"https://api.telegram.org/file/bot{TOKEN}"

# n8n: registro de aplicaciones + recordatorios de seguimiento (URL en .env
# para no exponerla en el repo)
N8N_WEBHOOK_APLICACION = os.getenv("N8N_WEBHOOK_APLICACION", "")

# Búsqueda automática si la última corrida tiene más de N horas (0 = apagada)
AUTO_SEARCH_HOURS = float(os.getenv("AUTO_SEARCH_HOURS", "8"))

AYUDA = (
    "🤖 <b>Job Hunter Bot</b>\n\n"
    "Puedes escribirme en lenguaje normal sobre tu búsqueda de empleo "
    "(ofertas, cómo aplicar, tu perfil, entrevistas) y también:\n\n"
    "🔎 /buscar — corre la búsqueda de ofertas ahora\n"
    "📈 /estado — última corrida, ofertas vistas y umbral actual\n"
    "🎚 /umbral 70 — solo notificar ofertas con match ≥ 70 (calidad)\n"
    "🔝 /top 5 — máximo 5 ofertas por búsqueda, las mejores (cantidad)\n"
    "⏸ /pausa — dejo de mandarte ofertas hasta que digas /reanudar\n"
    "📌 Responde cualquier cosa al mensaje de una oferta cuando apliques "
    "(o usa /aplique) y te recuerdo hacer seguimiento en 5 días\n"
    "📄 Envíame tu hoja de vida en PDF y actualizo tu perfil de matching\n"
    "❓ /ayuda — este mensaje"
)

SYSTEM_PROMPT_BASE = (
    "Eres el asistente personal de búsqueda de empleo de Erik Gil, "
    "estudiante en Bogotá que busca su primer empleo o prácticas como "
    "desarrollador junior. Respondes por Telegram: mensajes CORTOS "
    "(máximo ~150 palabras), en español, tono cercano y práctico, sin "
    "formato markdown (texto plano, puedes usar emojis con moderación).\n\n"
    "SOLO hablas de temas relacionados con su búsqueda de empleo: ofertas, "
    "su perfil y hoja de vida, cómo aplicar, cartas de presentación, "
    "preparación de entrevistas, salarios del mercado colombiano, LinkedIn. "
    "Si te preguntan cualquier otra cosa, redirige con amabilidad y humor "
    "breve a la búsqueda de empleo.\n\n"
    "NUNCA inventes experiencia que Erik no tenga. Su inglés es A2: si una "
    "oferta pide B2+ o bilingüe, dile honestamente que no aplica.\n\n"
    "Contexto del sistema: existe un script que busca ofertas en GetOnBoard "
    "y Computrabajo, las filtra y se las manda por este chat. Los comandos "
    "son: /buscar (corre la búsqueda), /estado, /umbral N (CALIDAD: match "
    "mínimo de 0 a 100 para notificar una oferta; NO es cantidad de "
    "ofertas), /top N (CANTIDAD: máximo N ofertas por búsqueda, las de "
    "mejor match), /pausa y /reanudar (pausan/reactivan las notificaciones) "
    "y /aplique (registra una aplicación para recordarle hacer seguimiento "
    "a los 5 días; también puede simplemente responder al mensaje de la "
    "oferta). Si pide buscar ofertas, recuérdale /buscar; si pide que le "
    "lleguen solo las N mejores, el comando correcto es /top N (¡no "
    "/umbral!); si pide que pares de mandarle ofertas, /pausa.\n\n"
    f"=== PERFIL DE ERIK ===\n"
)

historial = []  # memoria corta de conversación (se reinicia al reiniciar)


# ============ UTILIDADES ============

def redact(text: str) -> str:
    for secret in (TOKEN, GEMINI_API_KEY, GROQ_API_KEY):
        if secret:
            text = text.replace(secret, "***")
    return text


def log(msg: str):
    print(f"[{datetime.now():%H:%M:%S}] {redact(msg)}")


def send(text: str, parse_mode: str = "HTML") -> bool:
    payload = {"chat_id": CHAT_ID, "text": text[:4096],
               "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        r = requests.post(f"{API}/sendMessage", json=payload, timeout=15)
        if r.status_code == 400 and parse_mode:
            return send(re.sub(r"</?[a-z]+>", "", text), parse_mode="")
        return r.ok
    except Exception as e:
        log(f"error enviando: {e}")
        return False


def perfil_actual() -> str:
    if PERFIL_FILE.exists():
        return PERFIL_FILE.read_text(encoding="utf-8")
    return "Perfil no disponible."


# ============ GEMINI ============

def gemini(contents: list, system_prompt: str, as_json: bool = False):
    body = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7},
    }
    if as_json:
        body["generationConfig"]["response_mime_type"] = "application/json"
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent")
    for intento in range(3):
        r = requests.post(url, json=body, timeout=60,
                          headers={"x-goog-api-key": GEMINI_API_KEY})
        # 429 = rate limit, 5xx = sobrecarga temporal de Google: reintentar
        if r.status_code == 429 or r.status_code >= 500:
            if intento < 2:
                log(f"Gemini HTTP {r.status_code}, reintento en "
                    f"{5 * (intento + 1)}s...")
                time.sleep(5 * (intento + 1))
                continue
        r.raise_for_status()
        return r.json()["candidates"][0]["content"]["parts"][0]["text"]
    r.raise_for_status()


def groq_chat(contents: list, system_prompt: str) -> str:
    """Respaldo gratuito: mismo historial (formato Gemini) contra Groq."""
    messages = [{"role": "system", "content": system_prompt}]
    for turno in contents:
        rol = "assistant" if turno["role"] == "model" else "user"
        messages.append({"role": rol,
                         "content": turno["parts"][0]["text"]})
    r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                      json={"model": GROQ_MODEL, "messages": messages,
                            "temperature": 0.7},
                      timeout=60,
                      headers={"Authorization": f"Bearer {GROQ_API_KEY}"})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def charla(texto_usuario: str) -> str:
    """Conversación en lenguaje natural, con memoria corta.
    Gemini primero; si falla (cuota/sobrecarga), Groq de respaldo."""
    historial.append({"role": "user", "parts": [{"text": texto_usuario}]})
    del historial[:-12]  # conserva solo los últimos 12 turnos
    respuesta = None
    try:
        respuesta = gemini(historial, SYSTEM_PROMPT_BASE + perfil_actual())
    except Exception as e:
        log(f"error Gemini: {e}")
    if respuesta is None and GROQ_API_KEY:
        try:
            respuesta = groq_chat(historial,
                                  SYSTEM_PROMPT_BASE + perfil_actual())
            log("respuesta generada con Groq (respaldo)")
        except Exception as e:
            log(f"error Groq: {e}")
    if respuesta is None:
        return ("😓 No pude pensar la respuesta (fallaron Gemini y Groq). "
                "Intenta de nuevo en un momento.")
    historial.append({"role": "model", "parts": [{"text": respuesta}]})
    # Los modelos a veces meten markdown pese al prompt; en texto plano de
    # Telegram se verían los asteriscos
    return re.sub(r"\*{1,2}([^*]+)\*{1,2}", r"\1", respuesta)


# ============ COMANDOS ============

def pausado() -> bool:
    return os.getenv("PAUSA_NOTIFICACIONES", "0") == "1"


def cmd_pausa():
    set_key(str(ENV_FILE), "PAUSA_NOTIFICACIONES", "1")
    os.environ["PAUSA_NOTIFICACIONES"] = "1"
    send("⏸ Listo, pauso las búsquedas y notificaciones de ofertas. "
         "No te mando nada más hasta que digas /reanudar. "
         "El resto del bot (chat, /aplique, /estado) sigue funcionando.")


def cmd_reanudar():
    set_key(str(ENV_FILE), "PAUSA_NOTIFICACIONES", "0")
    os.environ["PAUSA_NOTIFICACIONES"] = "0"
    send("▶️ ¡De vuelta! Reactivo las búsquedas automáticas. "
         "Si quieres una ya mismo: /buscar")


def cmd_buscar(forzada: bool = False):
    if pausado() and not forzada:
        send("⏸ Las notificaciones están en pausa. Usa /reanudar para "
             "reactivarlas, o /buscar ya para forzar una búsqueda puntual.")
        return
    send("🔎 Buscando ofertas... esto toma unos minutos "
         "(voy con calma para no molestar a los portales). "
         "Te van llegando las que valgan la pena.")
    try:
        r = subprocess.run(
            ["py", str(BASE_DIR / "job_hunter.py")],
            cwd=BASE_DIR, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=1800,
        )
        resumen = (r.stdout or "").strip().splitlines()
        cola = "\n".join(resumen[-3:]) if resumen else "sin salida"
        estado = "✅ Búsqueda terminada." if r.returncode == 0 \
            else f"⚠️ La búsqueda terminó con errores (código {r.returncode})."
        send(f"{estado}\n<pre>{cola[:1000]}</pre>")
    except subprocess.TimeoutExpired:
        send("⚠️ La búsqueda tardó demasiado y la corté. Revisa la consola.")
    except Exception as e:
        log(f"error en /buscar: {e}")
        send("⚠️ No pude ejecutar la búsqueda. Revisa la consola.")


def cmd_estado():
    vistas = 0
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        vistas = len(data.get("ids", data if isinstance(data, list) else []))
        ultima = datetime.fromtimestamp(STATE_FILE.stat().st_mtime)
        hace = f"{ultima:%d/%m %H:%M}"
    else:
        hace = "nunca"
    analizadas = 0
    if CACHE_FILE.exists():
        analizadas = len(json.loads(CACHE_FILE.read_text(encoding="utf-8")))
    load_dotenv(ENV_FILE, override=True)
    umbral = os.getenv("MIN_MATCH", "0")
    send(f"📈 <b>Estado</b>\n"
         f"Última corrida: {hace}\n"
         f"Ofertas vistas: {vistas}\n"
         f"Analizadas con Gemini: {analizadas}\n"
         f"Umbral de match: {umbral} "
         f"{'(modo calibración: llega todo)' if umbral == '0' else ''}")


def cmd_umbral(arg: str):
    try:
        n = int(arg)
        assert 0 <= n <= 100
    except (ValueError, AssertionError):
        send("Usa: /umbral 70  (un número entre 0 y 100; 0 = llega todo)")
        return
    set_key(str(ENV_FILE), "MIN_MATCH", str(n))
    os.environ["MIN_MATCH"] = str(n)
    send(f"🎚 Listo: solo te notificaré ofertas con match ≥ {n}."
         if n else "🎚 Listo: modo calibración, te llega todo con su match.")


def cmd_top(arg: str):
    try:
        n = int(arg)
        assert 0 <= n <= 50
    except (ValueError, AssertionError):
        send("Usa: /top 5  (máximo de ofertas por búsqueda, las de mejor "
             "match; 0 = sin límite)")
        return
    set_key(str(ENV_FILE), "MAX_ENVIOS", str(n))
    os.environ["MAX_ENVIOS"] = str(n)
    send(f"🔝 Listo: máximo {n} ofertas por búsqueda, las de mejor match. "
         "Las que queden por fuera pueden llegarte en la siguiente corrida."
         if n else "🔝 Listo: sin límite de ofertas por búsqueda.")


def cmd_aplique(arg: str, msg: dict):
    """Registra una aplicación en Supabase (vía n8n) para el recordatorio.
    Uso: responder /aplique al mensaje de una oferta, o /aplique <url>."""
    url = titulo = empresa = ""
    origen = (msg.get("reply_to_message") or {}).get("text", "")
    if origen:
        for linea in origen.splitlines():
            linea = linea.strip()
            if linea.startswith("🎯"):
                titulo = linea.lstrip("🎯 ").strip()
            elif linea.startswith("🏢"):
                empresa = linea.lstrip("🏢 ").split("·")[0].strip()
            elif linea.startswith("🔗"):
                url = linea.lstrip("🔗 ").strip()
        if not url:
            m = re.search(r"https?://\S+", origen)
            url = m.group(0) if m else ""
    if not url and arg:
        partes = arg.split(maxsplit=1)
        if partes[0].startswith("http"):
            url = partes[0]
            titulo = partes[1] if len(partes) > 1 else ""
    if not url:
        send("📌 Para registrar una aplicación: responde /aplique al mensaje "
             "de la oferta, o escribe /aplique <link de la oferta>")
        return
    if not N8N_WEBHOOK_APLICACION:
        send("⚠️ Falta N8N_WEBHOOK_APLICACION en el .env — no puedo "
             "registrar la aplicación.")
        return
    try:
        r = requests.post(N8N_WEBHOOK_APLICACION,
                          json={"url": url, "titulo": titulo,
                                "empresa": empresa},
                          timeout=20)
        if r.ok:
            send(f"📌 Anotada: <b>{titulo or url}</b>\n"
                 "Si en 5 días no te han respondido, te recuerdo hacer "
                 "seguimiento. ¡Éxitos! 🍀")
        else:
            log(f"n8n respondió HTTP {r.status_code}: {r.text[:200]}")
            send("⚠️ No pude registrarla en el sistema de seguimiento "
                 f"(n8n respondió {r.status_code}). ¿Está la tabla creada?")
    except Exception as e:
        log(f"error llamando n8n: {e}")
        send("⚠️ No pude conectar con n8n para registrar la aplicación.")


# ============ HOJA DE VIDA (PDF) ============

def handle_cv(document: dict):
    nombre = document.get("file_name", "documento")
    if not nombre.lower().endswith(".pdf"):
        send("📄 Por ahora solo leo hojas de vida en PDF.")
        return
    if document.get("file_size", 0) > 10 * 1024 * 1024:
        send("📄 Ese PDF pesa mucho (>10 MB). ¿Me lo mandas más liviano?")
        return
    send(f"📄 Recibí <b>{nombre}</b>, déjame leerla...")
    try:
        info = requests.get(f"{API}/getFile",
                            params={"file_id": document["file_id"]},
                            timeout=15).json()
        path = info["result"]["file_path"]
        pdf = requests.get(f"{FILE_API}/{path}", timeout=30).content
        from pypdf import PdfReader
        texto = "\n".join(p.extract_text() or ""
                          for p in PdfReader(io.BytesIO(pdf)).pages)[:15000]
        if len(texto.strip()) < 100:
            send("⚠️ El PDF no tiene texto extraíble (¿es un escaneo/imagen?). "
                 "Mándame una versión exportada como texto.")
            return
    except Exception as e:
        log(f"error leyendo PDF: {e}")
        send("⚠️ No pude descargar o leer el PDF. Intenta de nuevo.")
        return
    try:
        prompt = (
            "Este es el perfil actual del candidato (markdown):\n\n"
            f"{perfil_actual()}\n\n"
            "Y este es el texto extraído de su NUEVA hoja de vida:\n\n"
            f"{texto}\n\n"
            "Genera el perfil actualizado en el MISMO formato markdown del "
            "actual (secciones: Stack técnico, Experiencia, Formación, "
            "Restricciones para el matching). Conserva las restricciones "
            "(inglés A2, junior, Bogotá/remoto). Integra lo nuevo sin "
            "inventar nada. Responde SOLO con el markdown del perfil."
        )
        nuevo = gemini([{"role": "user", "parts": [{"text": prompt}]}],
                       "Eres un asistente que mantiene el perfil profesional "
                       "de un candidato para matching de ofertas de empleo.")
        nuevo = re.sub(r"^```(markdown)?\n?|\n?```$", "", nuevo.strip())
        if PERFIL_FILE.exists():
            PERFIL_BACKUP.write_text(perfil_actual(), encoding="utf-8")
        PERFIL_FILE.write_text(nuevo, encoding="utf-8")
        send("✅ Perfil actualizado con tu nueva hoja de vida "
             "(guardé respaldo del anterior). Las próximas búsquedas y "
             "análisis usarán esta versión. Resumen de lo que quedó:")
        resumen = charla("Acabo de actualizar mi hoja de vida. Resume en 5 "
                         "líneas qué dice ahora mi perfil.")
        send(resumen, parse_mode="")
    except Exception as e:
        log(f"error actualizando perfil: {e}")
        send("⚠️ Leí el PDF pero no pude actualizar el perfil. "
             "Tu perfil anterior sigue intacto.")


# ============ LOOP PRINCIPAL ============

def registrar_comandos():
    requests.post(f"{API}/setMyCommands", json={"commands": [
        {"command": "buscar", "description": "Buscar ofertas ahora"},
        {"command": "estado", "description": "Última corrida y umbral"},
        {"command": "umbral", "description": "Fijar match mínimo (0-100)"},
        {"command": "top", "description": "Máximo de ofertas por búsqueda"},
        {"command": "pausa", "description": "Pausar búsquedas y notificaciones"},
        {"command": "reanudar", "description": "Reactivar las notificaciones"},
        {"command": "aplique", "description": "Registrar que apliqué a una oferta"},
        {"command": "ayuda", "description": "Qué sé hacer"},
    ]}, timeout=10)


def handle_message(msg: dict):
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if chat_id != str(CHAT_ID):
        log(f"mensaje ignorado de chat desconocido {chat_id}")
        return
    if "document" in msg:
        handle_cv(msg["document"])
        return
    texto = (msg.get("text") or "").strip()
    if not texto:
        send("Por ahora entiendo texto y PDFs de tu hoja de vida 🙂")
        return
    log(f"<< {texto[:80]}")
    if texto.startswith("/"):
        partes = texto.split(maxsplit=1)
        cmd = partes[0].lower().split("@")[0]
        arg = partes[1] if len(partes) > 1 else ""
        if cmd == "/buscar":
            cmd_buscar(forzada=arg.strip().lower() == "ya")
        elif cmd == "/pausa":
            cmd_pausa()
        elif cmd == "/reanudar":
            cmd_reanudar()
        elif cmd == "/estado":
            cmd_estado()
        elif cmd == "/umbral":
            cmd_umbral(arg)
        elif cmd == "/top":
            cmd_top(arg)
        elif cmd == "/aplique":
            cmd_aplique(arg, msg)
        elif cmd in ("/start", "/ayuda", "/help"):
            send(AYUDA)
        else:
            send("No conozco ese comando 🤔\n\n" + AYUDA)
    elif (msg.get("reply_to_message") or {}).get("text", "").startswith("🎯"):
        # Responder al mensaje de una oferta (con cualquier texto) la marca
        # como aplicada, sin necesidad del comando /aplique
        cmd_aplique("", msg)
    else:
        send(charla(texto), parse_mode="")


def main():
    if not TOKEN or not CHAT_ID:
        print("Faltan TELEGRAM_TOKEN o TELEGRAM_CHAT_ID en .env")
        sys.exit(1)
    registrar_comandos()
    # Descarta el backlog acumulado mientras el bot estuvo apagado, para no
    # responder mensajes viejos en ráfaga al arrancar.
    try:
        pendientes = requests.get(f"{API}/getUpdates",
                                  params={"offset": -1}, timeout=15).json()
        result = pendientes.get("result", [])
        offset = result[-1]["update_id"] + 1 if result else 0
        if result:
            log(f"backlog descartado (hasta update {offset - 1})")
    except Exception:
        offset = 0
    log("bot escuchando (long polling)... Ctrl+C para salir")
    ultimo_intento_auto = 0.0
    while True:
        try:
            r = requests.get(f"{API}/getUpdates",
                             params={"offset": offset, "timeout": 50},
                             timeout=60).json()
            for update in r.get("result", []):
                offset = update["update_id"] + 1
                if "message" in update:
                    try:
                        handle_message(update["message"])
                    except Exception as e:
                        log(f"error manejando mensaje: {e}")
            # Búsqueda automática si la última corrida ya está vieja.
            # ultimo_intento_auto evita reintentar en ráfaga si algo falla.
            if AUTO_SEARCH_HOURS > 0 and not pausado() \
                    and 7 <= datetime.now().hour <= 22 \
                    and time.time() - ultimo_intento_auto > 3600:
                mtime = STATE_FILE.stat().st_mtime if STATE_FILE.exists() else 0
                if time.time() - mtime > AUTO_SEARCH_HOURS * 3600:
                    ultimo_intento_auto = time.time()
                    log("búsqueda automática programada")
                    send(f"⏰ Búsqueda automática (la última fue hace más de "
                         f"{AUTO_SEARCH_HOURS:g} horas):")
                    cmd_buscar()
        except KeyboardInterrupt:
            log("bot detenido")
            break
        except Exception as e:
            log(f"error de polling: {e}; reintento en 10s")
            time.sleep(10)


if __name__ == "__main__":
    main()
