#!/usr/bin/env python3
"""
job_alert_scraper.py
=====================
Scanne chaque jour plusieurs sites d'offres d'emploi pour les postes
Python / Data Analyst Python à Marrakech, Agadir ou en remote/télétravail,
et envoie un email récapitulatif des NOUVELLES offres trouvées (pas de doublon
d'un jour à l'autre, grâce à un fichier local seen_jobs.json).

Sources couvertes :
  - Rekrute.com   -> scraping HTML simple (fonctionne bien avec requests)
  - Emploi.ma     -> tentative de scraping (site protégé par anti-bot,
                     voir la note dans scrape_emploi_ma)
  - LinkedIn      -> API "guest" publique (non officielle, sans login,
                     mais fragile et contraire aux CGU de LinkedIn : à utiliser
                     à vos risques, peut se faire bloquer/rate-limiter)
  - Indeed        -> tentative de scraping (fort anti-bot / Cloudflare,
                     échoue souvent avec de simples requests)

Chaque source est isolée dans un try/except : si une source tombe en panne
(changement de site, blocage anti-bot...), les autres continuent de fonctionner.

Seules les offres publiées il y a MAX_AGE_DAYS jours (30 par défaut) ou moins
sont retenues. Une offre dont la date n'a pas pu être extraite (Emploi.ma,
Indeed) est conservée par prudence plutôt que rejetée à tort.

CONFIGURATION
-------------
1. Renseigne les variables dans la section CONFIG ci-dessous.
2. Pour Gmail : active la validation en 2 étapes sur ton compte Google, puis
   crée un "mot de passe d'application" ici :
   https://myaccount.google.com/apppasswords
   -> utilise CE mot de passe (16 caractères) dans EMAIL_PASSWORD, PAS ton
   mot de passe Gmail normal (Google le refusera sinon).
3. Installe les dépendances :
   pip install requests beautifulsoup4

EXÉCUTION
---------
   python job_alert_scraper.py

À planifier toi-même (cron, tâche planifiée, etc.) pour une exécution
quotidienne.
"""

import datetime
import json
import os
import re
import smtplib
import sys
import time
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests
from bs4 import BeautifulSoup

# Corrige l'affichage mojibake (▒▒▒) dans la console Windows : force la
# sortie standard en UTF-8 au lieu du codepage par défaut (cp1252/cp850).
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

# ============================== CONFIG ==================================

KEYWORDS = ["python", "data analyst", "windev"]

# Mots-clés de localisation acceptés (en minuscules, sans accents si possible)
LOCATION_KEYWORDS = ["marrakech", "agadir", "rabat", "belgique", "remote", "télétravail", "teletravail"]

# N'envoie que les offres publiées il y a MAX_AGE_DAYS jours ou moins.
# Une offre dont la date n'a pas pu être déterminée est conservée par
# défaut (mieux vaut un faux positif qu'une offre manquée).
MAX_AGE_DAYS = 30

# Fichier local qui garde la trace des offres déjà envoyées (évite les doublons)
SEEN_JOBS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_jobs.json")

# --- Email (Gmail) ---
EMAIL_HOST = "smtp.gmail.com"
EMAIL_PORT = 587
EMAIL_SENDER = "genycomc@gmail.com"        # <-- à modifier
EMAIL_PASSWORD = os.environ.get('EMAIL_PASSWORD')        # <-- mot de passe d'application (16 car.)
EMAIL_RECIPIENT = "genycomc@gmail.com"     # <-- peut être la même adresse

# En-têtes HTTP communs pour se faire passer pour un navigateur classique
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}

REQUEST_TIMEOUT = 15  # secondes

# ============================== UTILITAIRES ==============================

def load_seen_jobs():
    if os.path.exists(SEEN_JOBS_FILE):
        try:
            with open(SEEN_JOBS_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except (json.JSONDecodeError, IOError):
            return set()
    return set()


def save_seen_jobs(seen_jobs):
    with open(SEEN_JOBS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen_jobs), f, ensure_ascii=False, indent=2)


def matches_keywords(text):
    text_low = text.lower()
    return any(k in text_low for k in KEYWORDS)


def matches_location(text):
    text_low = text.lower()
    return any(loc in text_low for loc in LOCATION_KEYWORDS)


def is_recent(job):
    """
    Garde l'offre si sa date de publication est inconnue (on ne peut pas
    trancher, donc on ne risque pas de la manquer) ou si elle date de
    MAX_AGE_DAYS jours ou moins.
    """
    pub_date = job.get("date")
    if pub_date is None:
        return True
    age_days = (datetime.date.today() - pub_date).days
    return age_days <= MAX_AGE_DAYS


# ============================== SCRAPERS ==================================

def scrape_rekrute():
    """
    Scrape Rekrute.com pour chaque mot-clé.
    Les offres suivent le pattern d'URL /offre-emploi-....html
    """
    jobs = []
    for keyword in KEYWORDS:
        url = "https://www.rekrute.com/offres.html"
        params = {"query": keyword, "keyword": keyword.replace(" ", "-")}
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"[Rekrute] Erreur de requête pour '{keyword}': {e}")
            continue

        soup = BeautifulSoup(resp.text, "html.parser")
        links = soup.find_all("a", href=re.compile(r"/offre-emploi-.+\.html$"))

        for link in links:
            title = link.get_text(strip=True)
            href = link.get("href")
            if not title or not href:
                continue
            if not href.startswith("http"):
                href = "https://www.rekrute.com" + href

            # On remonte au bloc parent (la carte d'offre complète) pour
            # récupérer un texte plus riche (utile pour matches_location,
            # ex. "Télétravail : Hybride") et la ligne "Publication : du ...".
            block = link.find_parent("li") or link.parent
            block_text = block.get_text(" ", strip=True) if block else title

            pub_date = None
            date_match = re.search(r"du\s+(\d{2}/\d{2}/\d{4})", block_text)
            if date_match:
                try:
                    pub_date = datetime.datetime.strptime(date_match.group(1), "%d/%m/%Y").date()
                except ValueError:
                    pub_date = None

            jobs.append({
                "source": "Rekrute",
                "title": title,
                "url": href,
                "raw_text": f"{title} {block_text}",
                "date": pub_date,
            })
        time.sleep(1)  # pause polie entre deux requêtes
    return jobs


def scrape_emploi_ma():
    """
    Tentative de scraping d'Emploi.ma.
    ATTENTION : ce site utilise une protection anti-bot qui bloque souvent
    les requêtes simples (erreur 403 probable). Si ça échoue systématiquement,
    il faudra soit utiliser un outil comme Playwright/Selenium avec un vrai
    navigateur, soit retirer cette source.
    """
    jobs = []
    for keyword in KEYWORDS:
        url = "https://www.emploi.ma/recherche-jobs-maroc"
        params = {"s": keyword}
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                print(f"[Emploi.ma] Statut HTTP {resp.status_code} pour '{keyword}' "
                      f"(site probablement protégé contre le scraping)")
                continue
        except requests.RequestException as e:
            print(f"[Emploi.ma] Erreur de requête pour '{keyword}': {e}")
            continue

        soup = BeautifulSoup(resp.text, "html.parser")
        # Structure à ajuster si le site change : on cherche les liens d'offres
        links = soup.find_all("a", href=re.compile(r"/offre-emploi"))
        for link in links:
            title = link.get_text(strip=True)
            href = link.get("href")
            if not title or not href:
                continue
            if not href.startswith("http"):
                href = "https://www.emploi.ma" + href
            jobs.append({
                "source": "Emploi.ma",
                "title": title,
                "url": href,
                "raw_text": title,
                "date": None,  # date non extraite pour cette source
            })
        time.sleep(1)
    return jobs


def scrape_linkedin():
    """
    Utilise le endpoint "guest" public de LinkedIn (pas besoin de login).
    Ce n'est pas une API officielle : LinkedIn peut bloquer l'IP ou changer
    la structure sans préavis. À utiliser avec modération (délais entre
    requêtes) et en gardant à l'esprit que cela va à l'encontre des CGU
    de LinkedIn.
    """
    jobs = []
    base_url = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    locations = ["Marrakech, Morocco", "Agadir, Morocco", "Morocco"]

    for keyword in KEYWORDS:
        for location in locations:
            params = {"keywords": keyword, "location": location, "start": 0}
            try:
                resp = requests.get(base_url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
                if resp.status_code != 200:
                    print(f"[LinkedIn] Statut HTTP {resp.status_code} pour '{keyword}' / '{location}'")
                    continue
            except requests.RequestException as e:
                print(f"[LinkedIn] Erreur de requête pour '{keyword}' / '{location}': {e}")
                continue

            soup = BeautifulSoup(resp.text, "html.parser")
            cards = soup.find_all("li")
            for card in cards:
                link_tag = card.find("a", class_=re.compile("base-card__full-link"))
                title_tag = card.find("h3", class_=re.compile("base-search-card__title"))
                location_tag = card.find("span", class_=re.compile("job-search-card__location"))
                time_tag = card.find("time")
                if not link_tag or not title_tag:
                    continue
                title = title_tag.get_text(strip=True)
                href = link_tag.get("href", "").split("?")[0]
                loc_text = location_tag.get_text(strip=True) if location_tag else location

                pub_date = None
                if time_tag and time_tag.get("datetime"):
                    try:
                        pub_date = datetime.datetime.strptime(
                            time_tag["datetime"], "%Y-%m-%d"
                        ).date()
                    except ValueError:
                        pub_date = None

                jobs.append({
                    "source": "LinkedIn",
                    "title": title,
                    "url": href,
                    "raw_text": f"{title} {loc_text}",
                    "date": pub_date,
                })
            time.sleep(2)
    return jobs


def scrape_indeed():
    """
    Tentative de scraping d'Indeed Maroc (ma.indeed.com).
    ATTENTION : Indeed utilise une protection anti-bot forte (souvent
    Cloudflare). De simples requêtes HTTP échouent fréquemment. Si c'est le
    cas, envisage un navigateur headless (Playwright/Selenium) ou retire
    cette source pour éviter des faux échecs silencieux.
    """
    jobs = []
    for keyword in KEYWORDS:
        url = "https://ma.indeed.com/jobs"
        params = {"q": keyword, "l": "Maroc"}
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                print(f"[Indeed] Statut HTTP {resp.status_code} pour '{keyword}' "
                      f"(site probablement protégé contre le scraping)")
                continue
        except requests.RequestException as e:
            print(f"[Indeed] Erreur de requête pour '{keyword}': {e}")
            continue

        soup = BeautifulSoup(resp.text, "html.parser")
        links = soup.find_all("a", href=re.compile(r"/rc/clk|/pagead/clk|jk="))
        for link in links:
            title_tag = link.find("span")
            title = title_tag.get_text(strip=True) if title_tag else link.get_text(strip=True)
            href = link.get("href")
            if not title or not href:
                continue
            if not href.startswith("http"):
                href = "https://ma.indeed.com" + href
            jobs.append({
                "source": "Indeed",
                "title": title,
                "url": href,
                "raw_text": title,
                "date": None,  # date non extraite pour cette source
            })
        time.sleep(1)
    return jobs


# ============================== EMAIL ======================================

def send_email(new_jobs):
    subject = f"🔎 {len(new_jobs)} nouvelle(s) offre(s) Python / Data Analyst"
    body_lines = ["Voici les nouvelles offres correspondant à ton profil :\n"]
    for job in new_jobs:
        body_lines.append(f"- [{job['source']}] {job['title']}\n  {job['url']}\n")
    body = "\n".join(body_lines)

    msg = MIMEMultipart()
    msg["From"] = EMAIL_SENDER
    msg["To"] = EMAIL_RECIPIENT
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    try:
        with smtplib.SMTP(EMAIL_HOST, EMAIL_PORT) as server:
            server.starttls()
            server.login(EMAIL_SENDER, EMAIL_PASSWORD)
            server.sendmail(EMAIL_SENDER, EMAIL_RECIPIENT, msg.as_string())
        print(f"Email envoyé avec {len(new_jobs)} offre(s).")
    except smtplib.SMTPException as e:
        print(f"Erreur lors de l'envoi de l'email : {e}")


# ============================== MAIN =======================================

def main():
    print("Démarrage du scan des offres d'emploi...")

    all_jobs = []
    for scraper_name, scraper_func in [
        ("Rekrute", scrape_rekrute),
        ("Emploi.ma", scrape_emploi_ma),
        ("LinkedIn", scrape_linkedin),
        ("Indeed", scrape_indeed),
    ]:
        try:
            results = scraper_func()
            print(f"[{scraper_name}] {len(results)} offre(s) brute(s) récupérée(s).")
            all_jobs.extend(results)
        except Exception as e:
            # Filet de sécurité : une source en panne ne doit jamais
            # interrompre les autres.
            print(f"[{scraper_name}] Échec inattendu : {e}")

    # Filtrage par mots-clés, localisation ET ancienneté (30 jours max)
    filtered_jobs = [
        job for job in all_jobs
        if matches_keywords(job["raw_text"])
        and matches_location(job["raw_text"])
        and is_recent(job)
    ]
    print(f"{len(filtered_jobs)} offre(s) correspondent aux critères "
          f"(mot-clé + localisation + ≤ {MAX_AGE_DAYS} jours).")

    # Déduplication (par URL) par rapport aux jours précédents
    seen_jobs = load_seen_jobs()
    new_jobs = []
    seen_urls_this_run = set()
    for job in filtered_jobs:
        if job["url"] in seen_jobs or job["url"] in seen_urls_this_run:
            continue
        new_jobs.append(job)
        seen_urls_this_run.add(job["url"])

    print(f"{len(new_jobs)} nouvelle(s) offre(s) (jamais envoyée(s) auparavant).")

    if new_jobs:
        send_email(new_jobs)
        seen_jobs.update(seen_urls_this_run)
        save_seen_jobs(seen_jobs)
    else:
        print("Aucune nouvelle offre aujourd'hui, pas d'email envoyé.")


if __name__ == "__main__":
    main()