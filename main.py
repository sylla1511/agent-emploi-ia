"""
╔══════════════════════════════════════════════════════════════════════╗
║     SYSTÈME MULTI-AGENTS — VEILLE EMPLOI DATA SCIENCE  v3.0         ║
║     Corrections v3 :                                                 ║
║       ✅ Prompt rédacteur non contradictoire                         ║
║       ✅ Nettoyage JSON robuste (gère ```json)                       ║
║       ✅ CHUNK = 5 (évite troncature LLM)                           ║
║       ✅ max_tokens = 4000 pour le rédacteur                        ║
║       ✅ asyncio.get_running_loop() (Python 3.10+)                  ║
║       ✅ Score métier Python déterministe                            ║
║       ✅ SQLite enrichi (entreprise, contrat, localisation, skills)  ║
║       ✅ Filtre profils LinkedIn (/in/ /profile/)                    ║
╚══════════════════════════════════════════════════════════════════════╝

Architecture v3 :
  Tavily (parallel) → Dédup URL+SQLite → Analyste LLM → Score Python
  → Rédacteur LLM (synthèse uniquement) → Jinja2 HTML → Gmail SMTP

Pré-requis :
  pip install -r requirements.txt

Variables .env :
  GROQ_API_KEY, TAVILY_API_KEY, GMAIL_USER, GMAIL_TO , GMAIL_APP_PASSWORD
"""

import os
import asyncio
import json
import smtplib
import sqlite3
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime
from jinja2 import Template

from dotenv import load_dotenv
from tavily import TavilyClient
from openai import AsyncOpenAI

# ── Chargement des variables d'environnement ──────────────────────────
load_dotenv(override=True)

GROQ_API_KEY   = os.getenv("GROQ_API_KEY")
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY")
GMAIL_USER     = os.getenv("GMAIL_USER")
GMAIL_TO       = os.getenv("GMAIL_TO")
GMAIL_PASSWORD = os.getenv("GMAIL_APP_PASSWORD")

groq_client = AsyncOpenAI(
    base_url="https://api.groq.com/openai/v1",
    api_key=GROQ_API_KEY
)

MODEL          = "openai/gpt-oss-120b"   # principal
MODEL_FALLBACK = "openai/gpt-oss-20b"      # secours si rate limit

# ── Année dynamique ───────────────────────────────────────────────────
ANNEE = datetime.now().year

SEARCH_QUERIES = [
    f"CDI data scientist Paris Île-de-France junior {ANNEE}",
    f"CDI data scientist France {ANNEE}",
    f"alternance data analyst France master  {ANNEE}",
    f"apprenti data analyst France master  {ANNEE}",
    f"apprenti data scientist France master  {ANNEE}",
    f"alternance data scientist France master  {ANNEE}",
    f"alternance Business analyst France master  {ANNEE}",
    f"apprenti Business analyst France master  {ANNEE}",
    f"chargé études statistiques CDI Paris {ANNEE}",
    f"chargé études statistiques CDI France {ANNEE}",
    f"data engineer junior offre emploi IDF {ANNEE}",
    f"alternance data science master  France {ANNEE}",
    f"apprenti data science master  France {ANNEE}",
    f"CDI NLP machine learning Paris junior {ANNEE}",
]

DB_PATH = "historique_offres.db"


# ══════════════════════════════════════════════════════════════════════
#  MÉMOIRE HISTORIQUE SQLite — enrichie v3
# ══════════════════════════════════════════════════════════════════════

def init_db():
    """Crée la table enrichie si elle n'existe pas encore."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS offres_vues (
            url             TEXT PRIMARY KEY,
            titre           TEXT,
            entreprise      TEXT,
            contrat         TEXT,
            localisation    TEXT,
            competences     TEXT,
            date_detection  TEXT
        )
    """)
    conn.commit()
    conn.close()


def is_nouvelle_offre(url: str) -> bool:
    """Retourne True si l'URL n'a pas été vue dans les 30 derniers jours."""
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT 1 FROM offres_vues WHERE url = ? AND date_detection >= date('now', '-30 days')",
        (url,)
    ).fetchone()
    conn.close()
    return row is None


def marquer_vue(url: str, offre: dict):
    """Enregistre l'offre complète dans l'historique SQLite."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """INSERT OR IGNORE INTO offres_vues
           (url, titre, entreprise, contrat, localisation, competences, date_detection)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            url,
            offre.get("titre", ""),
            offre.get("entreprise", ""),
            offre.get("contrat", ""),
            offre.get("localisation", ""),
            json.dumps(offre.get("competences", []), ensure_ascii=False),
            datetime.now().strftime("%Y-%m-%d")
        )
    )
    conn.commit()
    conn.close()


# ══════════════════════════════════════════════════════════════════════
#  SCORE MÉTIER PYTHON — déterministe, remplace le tri LLM
# ══════════════════════════════════════════════════════════════════════

def scorer_offre(offre: dict) -> int:
    """
    Score déterministe basé sur les critères métier.
    Plus le score est élevé, plus l'offre est pertinente.
    """
    score = 0

    # Type de contrat
    contrat = offre.get("contrat", "").lower()
    if contrat == "cdi":        score += 3
    if contrat == "alternance": score += 2
    if contrat == "stage":      score += 1

    # Localisation
    loc = offre.get("localisation", "").lower()
    if any(x in loc for x in ["paris", "idf", "île-de-france", "ile-de-france"]):
        score += 2

    # Compétences prioritaires
    comps = [c.lower() for c in offre.get("competences", [])]
    prioritaires = [
        "python", "machine learning", "deep learning",
        "nlp", "pytorch", "tensorflow", "llm", "generative ai",
        "data science", "spark", "sql", "data analyst", "bisiness analyst"
    ]
    score += sum(1 for c in prioritaires if c in comps)

    return score


# ══════════════════════════════════════════════════════════════════════
#  OUTIL CHERCHEUR — Tavily
# ══════════════════════════════════════════════════════════════════════

def search_jobs(query: str) -> list[dict]:
    """Recherche les offres via Tavily. Retourne une liste de dicts bruts."""
    print(f"  🔍 {query}")
    client = TavilyClient(api_key=TAVILY_API_KEY)
    try:
        response = client.search(
            query=query,
            search_depth="advanced",
            max_results=5,
            include_domains=[
                "linkedin.com/jobs", 
                "indeed.fr", "apec.fr",
                "welcometothejungle.com", 
                "pole-emploi.fr",
                "cadremploi.fr", "jobteaser.com", "meteojob.com",
                "service-public.fr","francetravail.fr", "place-emploi-public.gouv.fr"
            ]
        )
        return [
            {
                "title":   r.get("title", ""),
                "url":     r.get("url", ""),
                "content": r.get("content", "")[:1200],
                "score":   round(r.get("score", 0), 3)
            }
            for r in response.get("results", [])
            if r.get("url")
        ]
    except Exception as e:
        print(f"    ⚠️  Erreur Tavily : {e}")
        return []


def deduplicate(results: list[dict]) -> list[dict]:
    """Déduplication par URL — session + historique SQLite 30 jours."""
    seen_urls      = set()
    uniques        = []
    doublons_session    = 0
    doublons_historique = 0

    for r in results:
        url = r.get("url", "")
        if not url:
            continue
        if url in seen_urls:
            doublons_session += 1
            continue
        if not is_nouvelle_offre(url):
            doublons_historique += 1
            continue
        seen_urls.add(url)
        uniques.append(r)

    print(f"  🧹 Dédup : {len(results)} résultats → {len(uniques)} uniques "
          f"({doublons_session} doublons session, {doublons_historique} déjà vus)")
    return uniques


# ══════════════════════════════════════════════════════════════════════
#  LLM HELPER — avec fallback automatique
# ══════════════════════════════════════════════════════════════════════

async def call_llm(system_prompt: str, user_content: str,
                   max_tokens: int = 2500) -> str:
    """Appel LLM avec bascule automatique sur le modèle fallback si rate limit."""
    for model in [MODEL, MODEL_FALLBACK]:
        try:
            response = await groq_client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user",   "content": user_content}
                ],
                temperature=0.2,
                max_tokens=max_tokens,
            )
            if model == MODEL_FALLBACK:
                print(f"  ⚠️  Fallback sur {MODEL_FALLBACK}")
            return response.choices[0].message.content.strip()
        except Exception as e:
            if "429" in str(e) or "rate_limit" in str(e).lower():
                print(f"  ⚠️  Rate limit sur {model} — bascule fallback...")
                continue
            raise
    raise Exception("Rate limit atteint sur tous les modèles. Réessaie demain.")


def nettoyer_json(raw: str) -> str:
    """Nettoie les backticks markdown autour du JSON — gère ```json et ```."""
    raw = raw.strip()
    if "```" in raw:
        parties = raw.split("```")
        # parties[1] contient soit "json\n[...]" soit "[...]"
        contenu = parties[1]
        if contenu.startswith("json"):
            contenu = contenu[4:]
        raw = contenu.strip()
    return raw


# ══════════════════════════════════════════════════════════════════════
#  AGENT ANALYSTE (LLM #1)
# ══════════════════════════════════════════════════════════════════════

async def agent_analyste(resultats: list[dict]) -> list[dict]:
    """
    Reçoit les résultats bruts Tavily (max 5 par chunk).
    Retourne une liste de dicts structurés en JSON.
    """
    if not resultats:
        return []

    system = """Tu es un analyste RH expert en recrutement data science.
On te donne une liste de résultats de recherche web (titre, url, contenu).
Tu dois extraire les offres d'emploi réelles et retourner un JSON valide.

FORMAT DE RÉPONSE — retourne UNIQUEMENT ce JSON, rien d'autre :
[
  {
    "titre": "...",
    "entreprise": "... ou N/A",
    "localisation": "... ou N/A",
    "contrat": "CDI | Alternance | Stage | N/A",
    "competences": ["Python", "SQL", ...],
    "url": "..."
  }
]

RÈGLES STRICTES :
- Si une information n'est pas clairement mentionnée dans le contenu → écris N/A ou pas d'information
- Ne jamais inventer une entreprise, une localisation ou un contrat
- Garde UNIQUEMENT les offres qui mentionnent au moins un de ces mots :
  Python, SQL, NoSQL, Machine Learning, Data Science, Data Analyst, NLP,
  statistiques, R, Spark, Deep Learning, Data Engineer, MongoDB,
  Scikit-learn, TensorFlow, PyTorch, Artificial Intelligence, Airflow,
  GitHub, PostgreSQL, NumPy, Data Processing, Feature Engineering,
  Large Language Models, Generative AI, FastAPI, Pandas, Matplotlib,
  HuggingFace, Docker, MLOps,business analyst 
- Rejette tout ce qui ne mentionne aucun de ces mots-clés techniques
- Rejette les articles de blog, news, listes génériques
- Rejette toute URL contenant "/in/" ou "/profile/" (profils LinkedIn, pas des offres)
- Garde uniquement les URLs contenant "/jobs/", "/offre", "/emploi", "/job"
- Maximum 5 offres par réponse"""

    user = json.dumps(resultats, ensure_ascii=False, indent=2)
    raw  = await call_llm(system, user, max_tokens=2500)
    raw  = nettoyer_json(raw)

    try:
        offres = json.loads(raw)
        if not isinstance(offres, list):
            offres = []
    except json.JSONDecodeError:
        print("  ⚠️  JSON invalide retourné par l'analyste — chunk ignoré")
        offres = []

    return offres


# ══════════════════════════════════════════════════════════════════════
#  AGENT RÉDACTEUR (LLM #2) — synthèse uniquement, pas de tri
# ══════════════════════════════════════════════════════════════════════

async def agent_redacteur(offres: list[dict], date_str: str) -> dict:
    """
    Reçoit la liste triée par score métier.
    Produit UNIQUEMENT une synthèse textuelle des tendances.
    Ne modifie pas la liste des offres.
    """
    if not offres:
        return {"top_offres": [], "synthese": "Aucune offre trouvée cette semaine."}

    system = """Tu es un consultant RH spécialisé en recrutement data science en France.
On te donne une liste d'offres d'emploi en JSON.

Tu dois retourner ce JSON EXACT :
{
  "top_offres": COPIE_EXACTE_DE_LA_LISTE_RECUE,
  "synthese": "3 à 4 phrases factuelles sur les tendances : secteurs qui recrutent, compétences demandées, types de contrats dominants,quel est le site ou il y'a plus d'offre  ."
}

RÈGLES ABSOLUES :
- "top_offres" doit être la COPIE EXACTE et COMPLÈTE de la liste reçue, sans rien modifier, supprimer ou réordonner
- Ne jamais tronquer la liste
- La synthèse est factuelle, pas de formules de politesse
- Retourne UNIQUEMENT ce JSON, sans texte autour"""

    user = f"Date : {date_str}\n\nOffres :\n{json.dumps(offres, ensure_ascii=False, indent=2)}"

    # max_tokens=4000 car le rédacteur doit recopier toute la liste
    raw = await call_llm(system, user, max_tokens=4000)
    raw = nettoyer_json(raw)

    try:
        result = json.loads(raw)
        # Sécurité : si le LLM a quand même tronqué, on remet la liste complète
        if "top_offres" not in result or not result["top_offres"]:
            result["top_offres"] = offres
        if "synthese" not in result:
            result["synthese"] = ""
    except json.JSONDecodeError:
        print("  ⚠️  JSON invalide retourné par le rédacteur — fallback liste brute")
        result = {"top_offres": offres, "synthese": ""}

    return result


# ══════════════════════════════════════════════════════════════════════
#  TEMPLATE EMAIL HTML — Jinja2
# ══════════════════════════════════════════════════════════════════════

EMAIL_TEMPLATE = """<!DOCTYPE html>
<html lang="fr">
<head><meta charset="utf-8"><title>Veille Emploi Data Science</title></head>
<body style="margin:0;padding:0;background:#f4f7fb;font-family:Arial,sans-serif;">

  <table width="100%" cellpadding="0" cellspacing="0">
    <tr>
      <td align="center" style="padding:30px 20px;">

        <!-- HEADER -->
        <table width="650" cellpadding="0" cellspacing="0"
               style="background:#1F5C99;border-radius:8px 8px 0 0;">
          <tr>
            <td style="padding:30px 35px;">
              <p style="margin:0;color:#ffffff;font-size:13px;opacity:0.8;">
                🤖 Agent IA de Veille Emploi — v3
              </p>
              <h1 style="margin:8px 0 4px;color:#ffffff;font-size:24px;font-weight:700;">
                🎯 Veille Emploi Data Science
              </h1>
              <p style="margin:0;color:#cce0f5;font-size:13px;">
                {{ date_str }} · {{ nb_offres }} offre{{ 's' if nb_offres > 1 else '' }}
              </p>
            </td>
          </tr>
        </table>

        <!-- SYNTHÈSE -->
        <table width="650" cellpadding="0" cellspacing="0"
               style="background:#e8f0fb;border-left:4px solid #1F5C99;">
          <tr>
            <td style="padding:18px 35px;">
              <p style="margin:0;font-size:13px;color:#1F5C99;font-weight:700;">
                📌 SYNTHÈSE DE LA SEMAINE
              </p>
              <p style="margin:8px 0 0;font-size:13px;color:#333;line-height:1.6;">
                {{ synthese }}
              </p>
            </td>
          </tr>
        </table>

        <!-- OFFRES -->
        <table width="650" cellpadding="0" cellspacing="0"
               style="background:#ffffff;">
          <tr>
            <td style="padding:25px 35px 10px;">
              <p style="margin:0;font-size:13px;font-weight:700;color:#555;
                         text-transform:uppercase;letter-spacing:1px;">
                🏆 Offres — triées par pertinence
              </p>
            </td>
          </tr>

          {% for offre in top_offres %}
          <tr>
            <td style="padding:10px 35px;">
              <table width="100%" cellpadding="0" cellspacing="0"
                     style="background:#f9fbff;border-left:4px solid #2E75B6;
                            border-radius:0 6px 6px 0;">
                <tr>
                  <td style="padding:16px 20px;">

                    <p style="margin:0 0 6px;font-size:15px;font-weight:700;color:#1F5C99;">
                      {{ loop.index }}. {{ offre.titre }}
                    </p>

                    <p style="margin:0 0 8px;font-size:12px;color:#666;">
                      {% if offre.entreprise and offre.entreprise != 'N/A' %}
                        🏢 {{ offre.entreprise }} &nbsp;|&nbsp;
                      {% endif %}
                      {% if offre.localisation and offre.localisation != 'N/A' %}
                        📍 {{ offre.localisation }} &nbsp;|&nbsp;
                      {% endif %}
                      {% if offre.contrat and offre.contrat != 'N/A' %}
                        📋 <strong>{{ offre.contrat }}</strong>
                      {% endif %}
                    </p>

                    {% if offre.competences %}
                    <p style="margin:0 0 10px;font-size:12px;color:#555;">
                      🔧
                      {% for comp in offre.competences %}
                        <span style="background:#e8f0fb;color:#1F5C99;padding:2px 8px;
                                     border-radius:10px;margin-right:4px;font-size:11px;">
                          {{ comp }}
                        </span>
                      {% endfor %}
                    </p>
                    {% endif %}

                    <a href="{{ offre.url }}"
                       style="display:inline-block;background:#1F5C99;color:#ffffff;
                              font-size:12px;font-weight:600;padding:7px 16px;
                              border-radius:4px;text-decoration:none;">
                      Voir l'offre →
                    </a>

                  </td>
                </tr>
              </table>
            </td>
          </tr>
          {% endfor %}

          <tr><td style="padding:20px 35px 30px;"></td></tr>
        </table>

        <!-- FOOTER -->
        <table width="650" cellpadding="0" cellspacing="0"
               style="background:#2c3e50;border-radius:0 0 8px 8px;">
          <tr>
            <td style="padding:18px 35px;text-align:center;">
              <p style="margin:0;color:#aaa;font-size:11px;">
                Email généré automatiquement par ton Agent IA de Veille Emploi v3<br>
                M2 Data Science · {{ date_str }}
              </p>
            </td>
          </tr>
        </table>

      </td>
    </tr>
  </table>
</body>
</html>"""


def generer_html(top_offres: list, synthese: str, date_str: str) -> str:
    """Génère l'email HTML via Jinja2 — zéro LLM."""
    template = Template(EMAIL_TEMPLATE)
    return template.render(
        top_offres=top_offres,
        synthese=synthese if synthese else "Analyse des offres de la semaine de notre systeme de veille Abdou production.",
        date_str=date_str,
        nb_offres=len(top_offres)
    )


# ══════════════════════════════════════════════════════════════════════
#  ENVOI EMAIL — Gmail SMTP
# ══════════════════════════════════════════════════════════════════════

def send_email(subject: str, html_body: str) -> dict:
    if not all([GMAIL_USER, GMAIL_TO, GMAIL_PASSWORD]):
        return {"status": "error", "message": "Variables email manquantes dans .env"}
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"]    = GMAIL_USER
        msg["To"]      = GMAIL_TO
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        with smtplib.SMTP("smtp.gmail.com", 587) as server:
            server.ehlo()
            server.starttls()
            server.login(GMAIL_USER, GMAIL_PASSWORD)
            server.sendmail(GMAIL_USER, GMAIL_TO, msg.as_string())

        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ══════════════════════════════════════════════════════════════════════
#  AGENT COORDINATEUR
# ══════════════════════════════════════════════════════════════════════

async def agent_coordinateur():
    date_str = datetime.now().strftime("%d/%m/%Y")

    print("\n" + "═" * 60)
    print(f"  🤖 AGENT COORDINATEUR v3.0 — {date_str}")
    print("═" * 60)

    init_db()

    # ── ÉTAPE 1 : Recherche Tavily — parallèle ────────────────────────
    print("\n[1/4] 🕵️  Agent Chercheur — Recherche parallèle...")
    loop = asyncio.get_running_loop()
    tasks = [
        loop.run_in_executor(None, search_jobs, query)
        for query in SEARCH_QUERIES
    ]
    resultats_par_query = await asyncio.gather(*tasks)
    tous_resultats = [r for batch in resultats_par_query for r in batch]
    print(f"  📦 {len(tous_resultats)} résultats bruts collectés.")

    # ── ÉTAPE 2 : Déduplication ───────────────────────────────────────
    print("\n[2/4] 🧹 Déduplication...")
    resultats_uniques = deduplicate(tous_resultats)

    if not resultats_uniques:
        print("  ℹ️  Aucune nouvelle offre cette semaine. Arrêt.")
        return

    # ── ÉTAPE 3 : Agent Analyste (LLM #1) — chunks de 5 ─────────────
    print("\n[3/4] 📊 Agent Analyste — Extraction structurée (LLM)...")
    CHUNK = 5
    offres_extraites = []
    for i in range(0, len(resultats_uniques), CHUNK):
        chunk  = resultats_uniques[i:i+CHUNK]
        offres = await agent_analyste(chunk)
        offres_extraites.extend(offres)
        await asyncio.sleep(0.3)

    print(f"  ✅ {len(offres_extraites)} offres structurées extraites.")

    if not offres_extraites:
        print("  ℹ️  Aucune offre pertinente trouvée. Arrêt.")
        return

    # ── Score métier Python — tri déterministe ────────────────────────
    offres_extraites.sort(key=scorer_offre, reverse=True)
    print(f"  📊 Offres triées par score métier (CDI > Alternance > Stage / IDF / compétences).")

    # ── ÉTAPE 4 : Agent Rédacteur (LLM #2) — synthèse uniquement ─────
    print("\n[4/4] ✍️  Agent Rédacteur — Synthèse des tendances (LLM)...")
    rapport    = await agent_redacteur(offres_extraites, date_str)
    top_offres = rapport.get("top_offres", offres_extraites)
    synthese   = rapport.get("synthese", "")
    print(f"  ✅ {len(top_offres)} offres prêtes pour l'email.")
    print(f"\n  📌 Synthèse : {synthese[:200]}...")

    # ── HTML Jinja2 — zéro LLM ───────────────────────────────────────
    html_body = generer_html(top_offres, synthese, date_str)

    # ── Envoi email ───────────────────────────────────────────────────
    subject = f"🎯 Veille Emploi Data Science — {date_str} ({len(top_offres)} offres)"
    print(f"\n[📧] Envoi email à {GMAIL_TO}...")
    result = send_email(subject, html_body)

    if result["status"] == "success":
        print(f"  ✅ Email envoyé avec succès !")
        for offre in top_offres:
            marquer_vue(offre.get("url", ""), offre)
        print(f"  💾 {len(top_offres)} offres enregistrées dans SQLite.")
    else:
        backup = f"rapport_{datetime.now().strftime('%Y%m%d_%H%M')}.html"
        with open(backup, "w", encoding="utf-8") as f:
            f.write(html_body)
        print(f"  ❌ Erreur email : {result['message']}")
        print(f"  💾 Rapport sauvegardé localement : {backup}")

    print("\n" + "═" * 60)
    print("  🏁 Workflow terminé.")
    print("═" * 60 + "\n")


# ══════════════════════════════════════════════════════════════════════
#  POINT D'ENTRÉE
# ══════════════════════════════════════════════════════════════════════

def check_env():
    vars_requises = {
        "GROQ_API_KEY":       GROQ_API_KEY,
        "TAVILY_API_KEY":     TAVILY_API_KEY,
        "GMAIL_USER":         GMAIL_USER,
        "GMAIL_TO":           GMAIL_TO,
        "GMAIL_APP_PASSWORD": GMAIL_PASSWORD,
    }
    manquantes = [k for k, v in vars_requises.items() if not v]
    if manquantes:
        print("❌ Variables manquantes dans .env :")
        for v in manquantes:
            print(f"   - {v}")
        return False
    print("✅ Variables d'environnement : OK")
    return True


if __name__ == "__main__":
    if check_env():
        asyncio.run(agent_coordinateur())
    else:
        print("\n👉 Remplis .env avec tes clés API, puis relance : python main.py")
        