---
name: buscar-empleo
description: Ejecuta el pipeline de búsqueda de empleo (job_hunter.py), revisa los resultados y presenta las mejores ofertas nuevas. Usar cuando el usuario pida buscar trabajo, correr el bot, o ver ofertas nuevas.
---

# Buscar empleo

Ejecuta una corrida completa del job hunter y presenta los resultados.

## Pasos

1. Ejecuta `py job_hunter.py` desde `C:\Users\Administrator\Desktop\traba`. La corrida tarda varios minutos (delays de cortesía con Computrabajo) — usa un timeout amplio (600000 ms) o córrelo en background.
2. Si falla, diagnostica: cambios en el HTML de Computrabajo (selectores `article.box_offer`, `a.js-o-link`), rate-limiting (HTTP 403/429), o API de GetOnBoard caída. Reporta la causa antes de intentar arreglos.
3. Resume al usuario las ofertas nuevas relevantes ordenadas por score: título, empresa, fuente, score/match, link limpio. Si hubo análisis de Gemini, incluye el match score y qué resaltar.
4. Menciona cuántas ofertas se descartaron por filtros (senior/inglés) y cuántas ya se habían visto.
5. Si el usuario quiere profundizar en una oferta concreta, usa la skill `preparar-aplicacion`.

## Reglas

- No borres `seen_jobs.json` ni el caché de Gemini salvo que el usuario lo pida explícitamente (rompe el dedupe y gasta cuota).
- Nunca imprimas valores del `.env`.
- No apliques automáticamente a ninguna oferta ni envíes el CV a portales.
