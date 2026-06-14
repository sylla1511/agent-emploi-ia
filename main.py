"""
╔══════════════════════════════════════════════════════════════════════╗
║     SYSTÈME MULTI-AGENTS — VEILLE EMPLOI DATA SCIENCE  v2.0         ║
║     Améliorations vs v1 :                                            ║
║       ✅ Requêtes dynamiques (année auto)                            ║
║       ✅ Déduplication par URL                                       ║
║       ✅ Mémoire historique SQLite (évite les doublons inter-runs)   ║
║       ✅ HTML généré par Jinja2 (supprime 1 appel LLM)              ║
║       ✅ Prompt anti-hallucination (N/A si info absente)             ║
╚══════════════════════════════════════════════════════════════════════╝

Architecture v2 :
  Tavily → Dédup URL → Agent Analyste (LLM) → Agent Rédacteur (LLM)
         → Jinja2 HTML → Gmail SMTP

Pré-requis :
  pip install -r requirements.txt

Variables .env :
  GROQ_API_KEY, TAVILY_API_KEY, GMAIL_USER, GMAIL_TO, GMAIL_APP_PASSWORD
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
MODEL = "llama-3.3-70b-versatile"   # principal
MODEL_FALLBACK = "llama-3.1-8b-instant"  # secours si rate limit

# ── Année dynamique — FIX #3 ──────────────────────────────────────────
ANNEE = datetime.now().year

SEARCH_QUERIES = [
    f"CDI data scientist Paris Île-de-France junior {ANNEE}",
    f"CDI data scientist France {ANNEE}",
    f"alternance data analyst France master 2 {ANNEE}",
    f"alternance data scientist France master 2 {ANNEE}",
    f"chargé études statistiques CDI Paris {ANNEE}",
    f"chargé études statistiques CDI France {ANNEE}",
    f"data engineer junior offre emploi IDF {ANNEE}",
    f"alternance data science master 2 France {ANNEE}",
    f"CDI NLP machine learning Paris junior {ANNEE}",
]

DB_PATH = "historique_offres.db"


# ══════════════════════════════════════════════════════════════════════
#  MÉMOIRE HISTORIQUE SQLite — FIX #5
# ══════════════════════════════════════════════════════════════════════

def init_db():
    """Crée la table si elle n'existe pas encore."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS offres_vues (
            url           TEXT PRIMARY KEY,
            titre         TEXT,
            date_detection TEXT
        )
    """)
    conn.commit()
    conn.close()


def is_nouvelle_offre(url: str) -> bool:
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT 1 FROM offres_vues WHERE url = ? AND date_detection >= date('now', '-30 days')",
        (url,)
    ).fetchone()
    conn.close()
    return row is None


def marquer_vue(url: str, titre: str):
    """Enregistre l'URL comme vue aujourd'hui."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT OR IGNORE INTO offres_vues (url, titre, date_detection) VALUES (?, ?, ?)",
        (url, titre, datetime.now().strftime("%Y-%m-%d"))
    )
    conn.commit()
    conn.close()


# ══════════════════════════════════════════════════════════════════════
#  OUTIL CHERCHEUR — Tavily
# ══════════════════════════════════════════════════════════════════════

def search_jobs(query: str) -> list[dict]:
    """
    Recherche les offres via Tavily.
    Retourne une liste de dicts bruts.
    """
    print(f"  🔍 {query}")
    client = TavilyClient(api_key=TAVILY_API_KEY)
    try:
        response = client.search(
            query=query,
            search_depth="advanced",
            max_results=5,
            include_domains=[
                "linkedin.com", "indeed.fr", "apec.fr",
                "welcometothejungle.com", "pole-emploi.fr",
                "cadremploi.fr", "jobteaser.com", "meteojob.com","service-public.fr", "place-emploi-public.gouv.fr"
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
    """
    FIX #4 — Déduplication par URL dans la même session.
    FIX #5 — Filtre aussi les URLs déjà vues dans l'historique SQLite.
    """
    seen_urls = set()
    uniques = []
    doublons_session = 0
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
#  LLM HELPER
# ══════════════════════════════════════════════════════════════════════

async def call_llm(system_prompt: str, user_content: str) -> str:
    for model in [MODEL, MODEL_FALLBACK]:
        try:
            response = await groq_client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user",   "content": user_content}
                ],
                temperature=0.2,
                max_tokens=2500,
            )
            if model == MODEL_FALLBACK:
                print(f"  ⚠️  Fallback sur {MODEL_FALLBACK}")
            return response.choices[0].message.content.strip()
        except Exception as e:
            if "429" in str(e) or "rate_limit" in str(e).lower():
                print(f"  ⚠️  Rate limit sur {model} — bascule fallback...")
                continue
            raise
    raise Exception("Rate limit atteint sur tous les modèles. Réessaie dans 30 min.")


# ══════════════════════════════════════════════════════════════════════
#  AGENT ANALYSTE (LLM #1)
#  FIX #2 — Prompt anti-hallucination : N/A si info absente
# ══════════════════════════════════════════════════════════════════════

async def agent_analyste(resultats: list[dict]) -> list[dict]:
    """
    Reçoit les résultats bruts Tavily et retourne une liste
    de dicts structurés. Répond uniquement en JSON.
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
- Si une information n'est pas clairement mentionnée dans le contenu → écris N/A
- Ne jamais inventer une entreprise, une localisation ou un contrat
- Garde UNIQUEMENT les offres qui mentionnent explicitement au moins un de ces mots : Python, NoSQL, Machine Learning, Data Science, Data Analyst, NLP,  Tableau, statistiques, R, Spark, Deep Learning, Data Engineer ,MongoDB,Scikit-learn, TensorFlow, PyTorch, Artificial Intelligence, Airflow,  Github, PostgreSQL, NumPy, TensorFlow, Data Processing, Feature Engineering, PyTorch,  Large Language Models,  Generative AI, FastAPI, Pandas, Matplotlib, Scikit Learn,  HuggingFace, Google Cloud Functions,  Docker
- Rejette tout ce qui ne mentionne aucun de ces mots-clés techniques, même si le titre semble proche- Ignore les articles de blog, news, listes génériques
- Maximum 5 offres par réponse, triées par pertinence"""

    user = json.dumps(resultats, ensure_ascii=False, indent=2)

    raw = await call_llm(system, user)

    # Nettoyer les éventuels backticks markdown
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1]
    if raw.endswith("```"):
        raw = raw.rsplit("```", 1)[0]
    raw = raw.strip()

    try:
        offres = json.loads(raw)
        if not isinstance(offres, list):
            offres = []
    except json.JSONDecodeError:
        print("  ⚠️  JSON invalide retourné par l'analyste — offres ignorées pour ce chunk")
        offres = []

    return offres


# ══════════════════════════════════════════════════════════════════════
#  AGENT RÉDACTEUR (LLM #2)
# ══════════════════════════════════════════════════════════════════════

async def agent_redacteur(offres: list[dict], date_str: str) -> dict:
    """
    Reçoit la liste structurée d'offres et produit :
    - une synthèse textuelle des tendances
    - un classement top 8
    Retourne un dict avec 'top_offres' et 'synthese'.
    """
    if not offres:
        return {"top_offres": [], "synthese": "Aucune offre trouvée cette semaine."}

    system = """Tu es un consultant RH spécialisé en recrutement data science en France.
On te donne une liste structurée d'offres d'emploi en JSON.
Tu dois retourner un JSON avec :
1. "top_offres" : retourne EXACTEMENT la liste reçue en entrée, sans modification, sans tri, sans suppression. Copie-la telle quelle.
2. "synthese" : un paragraphe de 3-4 phrases sur les tendances observées (secteurs, compétences demandées, types de contrats).
FORMAT EXACT — retourne UNIQUEMENT ce JSON :
{
  "top_offres": [ ...les 8 meilleurs objets offre tels quels... ],
  "synthese": "..."
}

RÈGLES :
- Ne modifie pas les champs des offres, sélectionne et trie seulement
- Favorise les offres avec localisation IDF ou France et contrat CDI/Alternance
- La synthèse doit être factuelle, pas de formules de politesse"""

    user = f"Date : {date_str}\n\nOffres à traiter :\n{json.dumps(offres, ensure_ascii=False, indent=2)}"

    raw = await call_llm(system, user)
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1]
    if raw.endswith("```"):
        raw = raw.rsplit("```", 1)[0]
    raw = raw.strip()

    try:
        result = json.loads(raw)
        if "top_offres" not in result:
            result["top_offres"] = offres
        if "synthese" not in result:
            result["synthese"] = ""
    except json.JSONDecodeError:
        print("  ⚠️  JSON invalide retourné par le rédacteur — fallback sur liste brute")
        result = {"top_offres": offres, "synthese": ""}

    return result


# ══════════════════════════════════════════════════════════════════════
#  TEMPLATE EMAIL HTML — Jinja2 (FIX #1 : remplace LLM #3)
# ══════════════════════════════════════════════════════════════════════

EMAIL_TEMPLATE = """<!DOCTYPE html>
<html lang="fr">
<head><meta charset="utf-8"><title>Veille Emploi Data Science</title></head>
<body style="margin:0;padding:0;background:#f4f7fb;font-family:Arial,sans-serif;">

  <!-- HEADER -->
  <table width="100%" cellpadding="0" cellspacing="0">
    <tr>
      <td align="center" style="padding:30px 20px;">
        <table width="650" cellpadding="0" cellspacing="0"
               style="background:#1F5C99;border-radius:8px 8px 0 0;">
          <tr>
            <td style="padding:30px 35px;">
              <p style="margin:0;color:#ffffff;font-size:13px;opacity:0.8;">
                🤖 Agent IA de Veille Emploi
              </p>
              <h1 style="margin:8px 0 4px;color:#ffffff;font-size:24px;font-weight:700;">
                🎯 Veille Emploi Data Science
              </h1>
              <p style="margin:0;color:#cce0f5;font-size:13px;">
                {{ date_str }} · {{ nb_offres }} offre{{ 's' if nb_offres > 1 else '' }} sélectionnée{{ 's' if nb_offres > 1 else '' }}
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
                🏆 Top Offres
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

                    <!-- Numéro + titre -->
                    <p style="margin:0 0 6px;font-size:15px;font-weight:700;color:#1F5C99;">
                      {{ loop.index }}. {{ offre.titre }}
                    </p>

                    <!-- Métadonnées -->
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

                    <!-- Compétences -->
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

                    <!-- Lien -->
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
                Email généré automatiquement par ton Agent IA de Veille Emploi<br>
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
        synthese=synthese if synthese else "Analyse des offres de la semaine.",
        date_str=date_str,
        nb_offres=len(top_offres)
    )


# ══════════════════════════════════════════════════════════════════════
#  ENVOI EMAIL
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
    print(f"  🤖 AGENT COORDINATEUR v2.0 — {date_str}")
    print("═" * 60)

    # ── Init DB ──────────────────────────────────────────────────────
    init_db()

    # ── ÉTAPE 1 : Recherche Tavily ────────────────────────────────────
    print("\n[1/4] 🕵️  Agent Chercheur — Recherche en cours...")
    loop = asyncio.get_event_loop()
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

    # ── ÉTAPE 3 : Agent Analyste (LLM #1) ────────────────────────────
    print("\n[3/4] 📊 Agent Analyste — Extraction structurée (LLM)...")
    CHUNK = 8  # nb de résultats par appel LLM
    offres_extraites = []
    for i in range(0, len(resultats_uniques), CHUNK):
        chunk = resultats_uniques[i:i+CHUNK]
        offres = await agent_analyste(chunk)
        offres_extraites.extend(offres)
        await asyncio.sleep(0.3)

    print(f"  ✅ {len(offres_extraites)} offres structurées extraites.")

    if not offres_extraites:
        print("  ℹ️  Aucune offre pertinente trouvée. Arrêt.")
        return

    # ── ÉTAPE 4 : Agent Rédacteur (LLM #2) ───────────────────────────
    print("\n[4/4] ✍️  Agent Rédacteur — Sélection & synthèse (LLM)...")
    rapport = await agent_redacteur(offres_extraites, date_str)
    top_offres = rapport.get("top_offres", [])
    synthese   = rapport.get("synthese", "")
    print(f"  ✅ Top {len(top_offres)} offres sélectionnées.")
    print(f"\n  📌 Synthèse : {synthese[:200]}...")

    # ── HTML Jinja2 (zéro LLM) ───────────────────────────────────────
    html_body = generer_html(top_offres, synthese, date_str)

    # ── Envoi email ───────────────────────────────────────────────────
    subject = f"🎯 Veille Emploi Data Science — {date_str} ({len(top_offres)} offres)"
    print(f"\n[📧] Envoi email à {GMAIL_TO}...")
    result = send_email(subject, html_body)

    if result["status"] == "success":
        print(f"  ✅ Email envoyé avec succès !")
        # ── Marquer les offres comme vues ─────────────────────────
        for offre in top_offres:
            marquer_vue(offre.get("url", ""), offre.get("titre", ""))
        print(f"  💾 {len(top_offres)} offres enregistrées dans l'historique SQLite.")
    else:
        # Backup local si email échoue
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
