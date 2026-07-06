#!/usr/bin/env python3
"""
Job Hunter - Buscador de ofertas junior en Bogotá/remoto
Fuentes: GetOnBoard (API oficial) + Computrabajo (scraping ligero)
Uso:  py job_hunter.py
Deps: pip install requests beautifulsoup4 python-dotenv
"""

import html
import json
import os
import random
import re
import sys
import time
import unicodedata

# La consola de Windows usa cp1252 y crashea con emojis/tildes
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv, set_key

# ============ CONFIGURACIÓN ============

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
STATE_FILE = BASE_DIR / "seen_jobs.json"

load_dotenv(ENV_FILE)
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

GEMINI_MODEL = "gemini-2.5-flash"
# Respaldo gratuito cuando Gemini falla o se queda sin cuota
GROQ_MODEL = "llama-3.3-70b-versatile"
GEMINI_CACHE_FILE = BASE_DIR / "gemini_cache.json"
PERFIL_FILE = BASE_DIR / "perfil.md"

# Umbral de match de Gemini para notificar (configurable desde el bot con
# /umbral). En 0 para las primeras corridas: se envía todo lo que pase el
# score básico, con el match visible, para ver dónde cae el corte natural.
MIN_MATCH = int(os.getenv("MIN_MATCH", "0"))

# Máximo de ofertas a enviar por corrida, las N de mejor match (configurable
# desde el bot con /top). 0 = sin límite. Las que queden por fuera NO se
# marcan como vistas: pueden llegar en la siguiente corrida.
MAX_ENVIOS = int(os.getenv("MAX_ENVIOS", "0"))

# Keywords de tu stack -> puntos. Ajusta pesos a tu gusto.
KEYWORDS = {
    "junior": 5, "trainee": 5, "practicante": 4, "aprendiz": 3,
    "angular": 4, "ionic": 4, "typescript": 3, "javascript": 3,
    "react": 3, "next": 3, "python": 3, "fastapi": 3,
    "supabase": 3, "sql": 2, "n8n": 4, "automatizacion": 2,
    "soporte": 2, "desarrollador": 2, "developer": 2,
    "remoto": 2, "bogota": 2, "hibrido": 1,
}

# Patrones que descartan la oferta de una vez. Se aplican sobre texto ya
# normalizado (minúsculas, sin tildes: "años"->"anos", "inglés"->"ingles").
BLACKLIST_PATTERNS = [
    r"\bsenior\b", r"\bsemi[- ]?senior\b", r"\bssr\b", r"\bsr\b",
    r"\blead\b", r"\btech lead\b", r"\barquitecto\b",
    r"\bb2\b", r"\bc1\b", r"\bc2\b", r"\bbilingue\b",
    r"ingles (avanzado|fluido|conversacional|intermedio[- ]?alto)",
    r"(advanced|fluent) english", r"english (advanced|fluent)",
    r"\b([5-9]|10|cinco|seis|siete|ocho|nueve|diez)\+? anos\b",
]
BLACKLIST_RE = re.compile("|".join(BLACKLIST_PATTERNS))

MIN_SCORE = 4          # score mínimo para notificar

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                         "AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/125.0 Safari/537.36"}


# ============ UTILIDADES ============

def normalize(text: str) -> str:
    """Minúsculas, sin tildes/diéresis (ñ -> n), espacios colapsados."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text).strip()


def clean_url(url: str) -> str:
    """Quita fragmento (#lc=...) y query string; es lo que rompe el dedupe."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def title_key(title: str, company: str) -> str:
    """Clave secundaria de dedupe: misma oferta publicada con distinto código."""
    t = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", normalize(title))).strip()
    c = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", normalize(company))).strip()
    return f"{t}|{c}"


def redact(text: str) -> str:
    """Evita que las keys se filtren en mensajes de error."""
    for secret in (TELEGRAM_TOKEN, GEMINI_API_KEY, GROQ_API_KEY):
        if secret:
            text = text.replace(secret, "***")
    return text


def blacklisted(title: str, description: str = "") -> str | None:
    """Devuelve el término que dispara el descarte, o None si pasa."""
    m = BLACKLIST_RE.search(normalize(f"{title} {description}"))
    return m.group(0) if m else None


def score_job(title: str, description: str = "") -> int:
    if blacklisted(title, description):
        return -1
    text = normalize(f"{title} {description}")
    return sum(pts for kw, pts in KEYWORDS.items() if kw in text)


# ============ ESTADO (dedupe entre ejecuciones) ============

def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"ids": set(), "title_keys": set()}
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if isinstance(data, list):
        # Formato v1 (lista de IDs con URL sucio): migrar quitando #fragment
        # y ?query para que lo ya visto no vuelva a notificarse.
        ids = set()
        for old in data:
            if old.startswith("ct-"):
                path = old[3:].split("#")[0].split("?")[0]
                ids.add(f"ct-{path}")
            else:
                ids.add(old)
        print(f"[estado] migradas {len(data)} entradas v1 -> {len(ids)} IDs limpios")
        return {"ids": ids, "title_keys": set()}
    return {"ids": set(data.get("ids", [])),
            "title_keys": set(data.get("title_keys", []))}


def save_state(state: dict):
    payload = {"version": 2,
               "ids": sorted(state["ids"]),
               "title_keys": sorted(state["title_keys"])}
    STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                          encoding="utf-8")


def mark_seen(state: dict, job: dict):
    state["ids"].add(job["id"])
    state["title_keys"].add(job["title_key"])


# ============ GEMINI ============

def load_gemini_cache() -> dict:
    if GEMINI_CACHE_FILE.exists():
        return json.loads(GEMINI_CACHE_FILE.read_text(encoding="utf-8"))
    return {}


def save_gemini_cache(cache: dict):
    GEMINI_CACHE_FILE.write_text(
        json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")


def load_perfil() -> str:
    if PERFIL_FILE.exists():
        return PERFIL_FILE.read_text(encoding="utf-8")
    print("[Gemini] aviso: no existe perfil.md; el análisis será genérico")
    return "Estudiante de Ingeniería de Sistemas en Bogotá buscando primer empleo junior."


def build_analysis_prompt(job: dict, perfil: str) -> str:
    return (
        "Eres un asesor laboral experto en el mercado tech colombiano. "
        "Evalúa el encaje entre este candidato y la oferta.\n\n"
        f"=== PERFIL DEL CANDIDATO ===\n{perfil}\n\n"
        f"=== OFERTA ===\nTítulo: {job['title']}\n"
        f"Empresa: {job['company']}\n"
        f"Descripción: {job['desc'][:3000]}\n\n"
        "Responde SOLO con JSON válido con estas claves:\n"
        '{"resumen": "<2-3 frases: qué es el trabajo, modalidad '
        "(remoto/híbrido/presencial), tipo de contrato si se menciona, y los "
        'requisitos clave>", '
        '"match": <0-100, sé honesto: si piden algo que el candidato no '
        "cumple (inglés alto, seniority, años de experiencia) baja el match>, "
        '"justificacion": "<1-2 frases>", '
        '"resaltar": ["<3-4 habilidades DEL CANDIDATO relevantes para ESTA '
        'oferta>"], '
        '"presentacion": "<párrafo de 60-100 palabras en primera persona, '
        "español, tono humano y natural (no robótico), listo para pegar al "
        "aplicar; conecta la experiencia real del candidato con la oferta "
        'sin inventar experiencia>"}'
    )


def call_gemini_json(prompt: str) -> dict:
    """Una llamada a Gemini pidiendo JSON. Lanza excepción si falla."""
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"response_mime_type": "application/json",
                             "temperature": 0.7},
    }
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent")
    for intento in (1, 2):
        r = requests.post(url, json=body, timeout=60,
                          headers={"x-goog-api-key": GEMINI_API_KEY})
        if (r.status_code == 429 or r.status_code >= 500) and intento == 1:
            print(f"[Gemini] HTTP {r.status_code}, espero 20s y reintento...")
            time.sleep(20)
            continue
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(text)
    raise RuntimeError("Gemini no respondió tras los reintentos")


def call_groq_json(prompt: str) -> dict:
    """Una llamada a Groq (gratis) pidiendo JSON. Lanza excepción si falla."""
    body = {
        "model": GROQ_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
        "temperature": 0.7,
    }
    r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                      json=body, timeout=60,
                      headers={"Authorization": f"Bearer {GROQ_API_KEY}"})
    r.raise_for_status()
    return json.loads(r.json()["choices"][0]["message"]["content"])


def analyze_with_gemini(job: dict, perfil: str, cache: dict) -> dict | None:
    """Match 0-100 + habilidades a resaltar + párrafo de presentación.
    Gemini primero, Groq de respaldo. Cachea por ID de oferta para no
    gastar cuota. None si ambos fallan."""
    if job["id"] in cache:
        return cache[job["id"]]
    prompt = build_analysis_prompt(job, perfil)
    result = None
    if GEMINI_API_KEY:
        try:
            result = call_gemini_json(prompt)
        except Exception as e:
            print(f"[Gemini] error en '{job['title'][:40]}': {redact(str(e))}")
    if result is None and GROQ_API_KEY:
        try:
            result = call_groq_json(prompt)
            print(f"[Groq] analizada de respaldo: {job['title'][:40]}")
        except Exception as e:
            print(f"[Groq] error en '{job['title'][:40]}': {redact(str(e))}")
    if result is None:
        return None
    cache[job["id"]] = result
    save_gemini_cache(cache)  # crash-safe: se guarda tras cada llamada
    return result


# ============ TELEGRAM ============

def detect_chat_id():
    """Si falta TELEGRAM_CHAT_ID, lo busca en getUpdates y lo persiste en .env."""
    global TELEGRAM_CHAT_ID
    if TELEGRAM_CHAT_ID or not TELEGRAM_TOKEN:
        return
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates",
            timeout=10).json()
        chats = {u["message"]["chat"]["id"]
                 for u in r.get("result", []) if "message" in u}
        if len(chats) == 1:
            TELEGRAM_CHAT_ID = str(chats.pop())
            set_key(str(ENV_FILE), "TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID)
            print("[Telegram] chat_id detectado y guardado en .env")
        elif not chats:
            print("[Telegram] chat_id pendiente: envía /start a tu bot "
                  "@BuscadorJob_BOt y vuelve a ejecutar")
        else:
            print(f"[Telegram] hay {len(chats)} chats en getUpdates; "
                  "pon TELEGRAM_CHAT_ID manualmente en .env")
    except Exception as e:
        print(f"[Telegram] error detectando chat_id: {redact(str(e))}")


def notify_telegram(msg: str, parse_mode: str = "") -> bool:
    """True si el mensaje se entregó (o si Telegram no está configurado y
    la consola es la entrega). Solo entonces se marca la oferta como vista."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return True
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": msg[:4096],
               "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json=payload, timeout=15,
        )
        if r.status_code == 400 and parse_mode:
            # HTML mal formado: reintenta en texto plano antes de rendirse
            return notify_telegram(re.sub(r"</?[a-z]+>", "", msg))
        ok = r.ok and r.json().get("ok", False)
        if not ok:
            print(f"[Telegram] fallo al enviar: HTTP {r.status_code}")
        return ok
    except Exception as e:
        print(f"[Telegram] error enviando: {redact(str(e))}")
        return False


def build_message(job: dict) -> str:
    """Mensaje HTML legible en el celular."""
    t = html.escape(job["title"])
    c = html.escape(job["company"])
    a = job.get("analysis")
    lines = [f"🎯 <b>{t}</b>", f"🏢 {c} · {job['source']}"]
    if a:
        lines.append(f"📊 Match IA: <b>{a.get('match', '?')}/100</b> "
                     f"(score básico: {job['score']})")
        if a.get("resumen"):
            lines.append(f"📝 {html.escape(str(a['resumen']))}")
        if a.get("justificacion"):
            lines.append(f"💡 {html.escape(str(a['justificacion']))}")
        if a.get("resaltar"):
            skills = ", ".join(str(s) for s in a["resaltar"])
            lines.append(f"⭐ Resaltar: {html.escape(skills)}")
        if a.get("presentacion"):
            lines.append(f"\n✍️ <i>{html.escape(str(a['presentacion']))}</i>")
    else:
        lines.append(f"📊 Score básico: {job['score']} (sin análisis Gemini)")
    lines.append(f"\n🔗 {job['url']}")
    return "\n".join(lines)


# ============ FUENTE 1: GETONBOARD (API oficial) ============

def fetch_getonboard() -> list:
    """API pública, sin key. Docs: api.getonbrd.com"""
    jobs = []
    url = "https://www.getonbrd.com/api/v0/categories/programming/jobs"
    params = {"per_page": 50, "page": 1, "expand": '["company"]'}
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=15)
        r.raise_for_status()
        for item in r.json().get("data", []):
            attrs = item.get("attributes", {})
            # Filtra: remoto global/LATAM o Colombia
            remote = attrs.get("remote", False)
            countries = str(attrs.get("countries", ""))
            if not remote and "Colombia" not in countries:
                continue
            title = attrs.get("title", "")
            company = ((attrs.get("company", {}) or {}).get("data", {})
                       .get("attributes", {}).get("name", "?"))
            jobs.append({
                "id": f"gob-{item['id']}",
                "title": title,
                "company": company,
                "title_key": title_key(title, company),
                "url": f"https://www.getonbrd.com/jobs/{item['id']}",
                "desc": attrs.get("description", "")[:1500],
                "source": "GetOnBoard",
            })
    except Exception as e:
        print(f"[GetOnBoard] error: {e}")
    return jobs


# ============ FUENTE 2: COMPUTRABAJO (scraping) ============

def fetch_computrabajo(queries=("desarrollador junior", "desarrollador web",
                                "soporte tecnico sistemas")) -> list:
    jobs = []
    for q in queries:
        slug = q.replace(" ", "-")
        url = f"https://co.computrabajo.com/trabajo-de-{slug}-en-bogota-dc"
        try:
            r = requests.get(url, headers=HEADERS, timeout=15)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")
            for card in soup.select("article.box_offer"):
                a = card.select_one("a.js-o-link, h2 a")
                if not a:
                    continue
                href = clean_url(f"https://co.computrabajo.com{a.get('href', '')}")
                path = urlsplit(href).path
                title = a.get_text(strip=True)
                company_el = card.select_one("p.dFlex a, .fs16")
                company = company_el.get_text(strip=True) if company_el else "?"
                jobs.append({
                    "id": f"ct-{path}",
                    "title": title,
                    "company": company,
                    "title_key": title_key(title, company),
                    "url": href,
                    "desc": card.get_text(" ", strip=True)[:800],
                    "source": "Computrabajo",
                })
        except Exception as e:
            print(f"[Computrabajo:{q}] error: {e}")
        time.sleep(6)  # sé respetuoso con el sitio
    return jobs


def fetch_computrabajo_detail(url: str) -> str:
    """Descripción completa de la oferta desde su página de detalle."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        parts = [el.get_text(" ", strip=True)
                 for el in soup.select("div.box_detail p.mbB, "
                                       "div.box_detail ul.disc")]
        return " ".join(parts)[:4000]
    except Exception as e:
        print(f"[detalle] error: {e}")
        return ""


def enrich_jobs(candidatas: list, state: dict) -> tuple:
    """Para candidatas de Computrabajo, trae la descripción real y re-puntúa.
    Devuelve (candidatas_finales, descartadas_por_descripcion)."""
    finales, descartadas = [], 0
    pendientes = [j for j in candidatas if j["source"] == "Computrabajo"]
    if pendientes:
        print(f"Enriqueciendo {len(pendientes)} ofertas de Computrabajo "
              f"(delay 5-8s c/u)...")
    for job in candidatas:
        if job["source"] != "Computrabajo":
            finales.append(job)
            continue
        time.sleep(random.uniform(5, 8))  # sé respetuoso con el sitio
        desc = fetch_computrabajo_detail(job["url"])
        if desc:
            job["desc"] = desc
            s = score_job(job["title"], desc)
            if s < 0:
                # La descripción destapó un descarte (senior/inglés): fuera.
                mark_seen(state, job)
                descartadas += 1
                print(f"  ✗ descartada por descripción: {job['title'][:60]}")
                continue
            job["score"] = s
        # sin descripción (error de red): conserva el score básico
        finales.append(job)
    return finales, descartadas


# ============ MAIN ============

def main():
    state = load_state()
    detect_chat_id()
    all_jobs = fetch_getonboard() + fetch_computrabajo()
    print(f"Ofertas encontradas: {len(all_jobs)}")

    candidatas = []
    run_ids, run_keys = set(), set()  # dedupe dentro de la misma corrida
    duplicadas = descartadas = 0
    for job in all_jobs:
        if (job["id"] in state["ids"] or job["title_key"] in state["title_keys"]
                or job["id"] in run_ids or job["title_key"] in run_keys):
            duplicadas += 1
            continue
        run_ids.add(job["id"])
        run_keys.add(job["title_key"])
        s = score_job(job["title"], job["desc"])
        if s >= MIN_SCORE:
            job["score"] = s
            candidatas.append(job)
        else:
            # Descartada (blacklist o score bajo): no se notifica, se puede
            # marcar como vista de una vez.
            mark_seen(state, job)
            descartadas += 1

    candidatas, desc_desc = enrich_jobs(candidatas, state)
    descartadas += desc_desc

    # Análisis con Gemini (cacheado por oferta)
    perfil = load_perfil()
    cache = load_gemini_cache()
    llamadas = 0
    for job in candidatas:
        en_cache = job["id"] in cache
        job["analysis"] = analyze_with_gemini(job, perfil, cache)
        if not en_cache and job["analysis"] is not None:
            llamadas += 1
            time.sleep(4)  # cuota gratuita: ~10 requests/min
    if candidatas:
        print(f"[Gemini] llamadas nuevas: {llamadas} | "
              f"desde caché: {len(candidatas) - llamadas}")

    def match_de(job):
        return job["analysis"].get("match", 0) if job["analysis"] else -1

    candidatas.sort(key=lambda j: (-match_de(j), -j["score"]))
    enviadas = 0
    try:
        for job in candidatas:
            if MAX_ENVIOS and enviadas >= MAX_ENVIOS:
                print(f"[top] límite de {MAX_ENVIOS} envíos alcanzado; "
                      "el resto queda para la próxima corrida")
                break
            # Sin análisis (m == -1) se envía igual, con el score básico
            m = match_de(job)
            if 0 <= m < MIN_MATCH:
                mark_seen(state, job)  # analizada pero bajo el umbral
                continue
            msg = build_message(job)
            print("\n" + re.sub(r"</?[a-z]+>", "", msg))
            if notify_telegram(msg, parse_mode="HTML"):
                mark_seen(state, job)  # vista solo tras entrega exitosa
                enviadas += 1
            time.sleep(1.5)
    finally:
        save_state(state)

    print(f"\nNuevas relevantes: {len(candidatas)} | enviadas: {enviadas} | "
          f"descartadas: {descartadas} | ya vistas/duplicadas: {duplicadas} | "
          f"total en estado: {len(state['ids'])}")


if __name__ == "__main__":
    main()
