# Proyecto: Job Hunter (asistente de búsqueda de empleo)

Asistente en Python que busca ofertas junior (GetOnBoard + Computrabajo), las filtra contra el perfil de Erik, las analiza con Gemini y notifica las mejores por Telegram. **Nunca aplica automáticamente** a las ofertas — solo prepara todo para aplicar manualmente.

## Reglas de seguridad (CRÍTICO)
- NUNCA commitear `.env` (contiene GEMINI_API_KEY, GROQ_API_KEY, TELEGRAM_TOKEN). Ya está en `.gitignore`.
- NUNCA imprimir keys en consola, logs ni código. Para inspeccionar `.env`, listar solo nombres de variables.
- Cargar secretos con `python-dotenv`.
- NO hacer commits sin aprobación explícita del usuario.

## Entorno
- Windows 11. Python se invoca con `py` (no `python`). Versión 3.14.
- Deps instaladas: requests, beautifulsoup4, python-dotenv, pypdf.
- Ejecutar: `py job_hunter.py`

## Reglas de negocio
- Perfil para matching: `perfil.md` (gitignored, datos personales).
- Descartar SIEMPRE: inglés B2/C1/avanzado/bilingüe, senior/sr/lead/arquitecto, 5+ años de experiencia. Los filtros deben funcionar con y sin tildes, en título Y descripción.
- Computrabajo: delay de 5-8s entre requests, manejar errores sin romper la corrida.
- URLs de Computrabajo: quitar el fragmento `#lc=...` antes de deduplicar; deduplicar también por (título normalizado + empresa).
- Gemini: cachear análisis por oferta (no re-analizar ni gastar cuota).
- Salidas al usuario (párrafos de presentación, mensajes de Telegram) en español, tono humano.
