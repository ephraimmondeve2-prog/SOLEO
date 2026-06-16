"""
Soléo — Backend Flask
API : enregistrement des leads installateurs + paiement du rapport premium (Flutterwave v3).

Endpoints
  GET  /                      -> sert le frontend (static/index.html)
  POST /api/leads             -> enregistre un lead installateur
  POST /api/pay/init          -> crée un paiement Flutterwave, renvoie le lien de checkout
  GET  /pay/callback          -> retour de redirection Flutterwave (vérifie + redirige vers /)
  POST /api/pay/webhook       -> notification serveur Flutterwave (source de vérité)
  GET  /api/report/<tx_ref>   -> état du paiement + données du rapport
  GET  /api/admin/leads       -> liste des leads (protégé par ADMIN_TOKEN)

Conçu pour un déploiement Render. Voir README.md.
"""

import os
import json
import sqlite3
import secrets
from datetime import datetime, timezone

import requests
from flask import Flask, request, jsonify, send_from_directory, redirect

# Chargement du .env en local (sans effet si python-dotenv absent ou en prod)
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# --------------------------------------------------------------------------
# Configuration (via variables d'environnement — ne JAMAIS coder les clés en dur)
# --------------------------------------------------------------------------
FLW_SECRET_KEY = os.environ.get("FLW_SECRET_KEY", "")          # clé secrète Flutterwave
FLW_SECRET_HASH = os.environ.get("FLW_SECRET_HASH", "")        # hash de vérification webhook
REPORT_PRICE = int(os.environ.get("REPORT_PRICE", "2000"))     # prix du rapport (FCFA)
CURRENCY = os.environ.get("CURRENCY", "XOF")                   # FCFA = XOF
BASE_URL = os.environ.get("BASE_URL", "http://localhost:5000") # URL publique (pour redirect/webhook)
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")               # protège la liste des leads
# Sur Render free tier, le disque est éphémère : pointez DB_PATH vers un disque persistant.
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "soleo.db"))

FLW_BASE = "https://api.flutterwave.com/v3"

app = Flask(__name__, static_folder="static")


# --------------------------------------------------------------------------
# Base de données
# --------------------------------------------------------------------------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS leads (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at  TEXT NOT NULL,
            nom         TEXT NOT NULL,
            telephone   TEXT NOT NULL,
            ville       TEXT,
            profil      TEXT,
            stockage    TEXT,
            kwc         REAL,
            payback_ans REAL,
            projet      TEXT,           -- JSON complet du projet calculé
            statut      TEXT DEFAULT 'nouveau'
        );
        CREATE TABLE IF NOT EXISTS payments (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at     TEXT NOT NULL,
            tx_ref         TEXT UNIQUE NOT NULL,
            transaction_id TEXT,
            email          TEXT,
            telephone      TEXT,
            montant        INTEGER,
            devise         TEXT,
            statut         TEXT DEFAULT 'en_attente',  -- en_attente | paye | echoue
            paye           INTEGER DEFAULT 0,
            projet         TEXT
        );
        """)


# --------------------------------------------------------------------------
# Moteur de calcul serveur (source autoritative pour le rapport payant)
# Miroir du moteur frontend — à terme remplacé par le moteur ESTHER.
# --------------------------------------------------------------------------
PSH = {  # irradiation moyenne (kWh/m²/j) — à affiner via NASA POWER
    "Abidjan": 4.6, "Yamoussoukro": 5.0, "Bouaké": 5.2, "Korhogo": 5.6,
    "San-Pédro": 4.5, "Daloa": 5.0, "Man": 4.9, "Odienné": 5.5,
    "Gagnoa": 4.9, "Abengourou": 4.8, "Bondoukou": 5.4,
}
RATES = {"maison": 79, "pme": 100}        # FCFA/kWh TTC (CIE/ANARE-CI, 1ère tranche)
COSTS = {"avec": 1_200_000, "sans": 700_000}  # FCFA/kWc (marché CI)
PR = 0.78


def compute_report(projet: dict) -> dict:
    """Recalcule le dimensionnement côté serveur à partir des entrées brutes."""
    ville = projet.get("ville", "Abidjan")
    profil = projet.get("profil", "maison")
    stockage = projet.get("stockage", "avec")
    psh = PSH.get(ville, 4.6)
    tarif = RATES.get(profil, 79)
    cpk = COSTS.get(stockage, 1_200_000)

    mode = projet.get("mode", "facture")
    saisie = float(projet.get("saisie", 0) or 0)
    kwh_mois = saisie / tarif if mode == "facture" else saisie
    if kwh_mois <= 0:
        return {"valide": False}

    daily = kwh_mois / 30.0
    kwc = max(0.5, round(daily / (psh * PR), 1))
    prod_an = kwc * psh * PR * 365
    conso_an = kwh_mois * 12
    couvert = min(prod_an, conso_an)
    econo_an = couvert * tarif
    cout = kwc * cpk
    payback = cout / econo_an if econo_an > 0 else 0

    return {
        "valide": True, "ville": ville, "profil": profil, "stockage": stockage,
        "psh": psh, "tarif_fcfa_kwh": tarif, "cout_fcfa_kwc": cpk,
        "kwh_mois": round(kwh_mois), "kwc": kwc,
        "production_an_kwh": round(prod_an), "economie_mois_fcfa": round(econo_an / 12),
        "economie_an_fcfa": round(econo_an), "cout_total_fcfa": round(cout),
        "payback_ans": round(payback, 1), "gain_20ans_fcfa": round(econo_an * 20 - cout),
    }


def generate_report_pdf(payment_row) -> str:
    """
    HOOK ESTHER : générer ici le vrai rapport PDF premium avec le moteur ESTHER,
    puis l'envoyer par email. Pour l'instant : recalcul + persistance des données.
    Retourne un identifiant/chemin de rapport.
    """
    projet = json.loads(payment_row["projet"] or "{}")
    rapport = compute_report(projet)
    # TODO: brancher ESTHER -> PDF -> envoi email (payment_row["email"])
    return json.dumps(rapport)


# --------------------------------------------------------------------------
# Frontend
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# --------------------------------------------------------------------------
# Leads installateurs
# --------------------------------------------------------------------------
@app.route("/api/leads", methods=["POST"])
def create_lead():
    data = request.get_json(silent=True) or {}
    nom = (data.get("nom") or "").strip()
    tel = (data.get("telephone") or "").strip()
    if not nom or not tel:
        return jsonify(ok=False, error="Nom et téléphone requis."), 400

    projet = data.get("projet") or {}
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO leads (created_at, nom, telephone, ville, profil, stockage, kwc, payback_ans, projet)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (datetime.now(timezone.utc).isoformat(), nom, tel,
             projet.get("ville"), projet.get("profil"), projet.get("stockage"),
             projet.get("kwc"), projet.get("payback_ans"), json.dumps(projet, ensure_ascii=False)),
        )
        lead_id = cur.lastrowid
    return jsonify(ok=True, id=lead_id)


# --------------------------------------------------------------------------
# Paiement — initialisation (Standard Checkout Flutterwave v3)
# --------------------------------------------------------------------------
@app.route("/api/pay/init", methods=["POST"])
def pay_init():
    if not FLW_SECRET_KEY:
        return jsonify(ok=False, error="Paiement non configuré (clé manquante)."), 503

    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip()
    if "@" not in email:
        return jsonify(ok=False, error="Email invalide."), 400
    projet = data.get("projet") or {}
    tel = data.get("telephone")

    tx_ref = "soleo-" + secrets.token_hex(8)
    with db() as conn:
        conn.execute(
            """INSERT INTO payments (created_at, tx_ref, email, telephone, montant, devise, projet)
               VALUES (?,?,?,?,?,?,?)""",
            (datetime.now(timezone.utc).isoformat(), tx_ref, email, tel,
             REPORT_PRICE, CURRENCY, json.dumps(projet, ensure_ascii=False)),
        )

    payload = {
        "tx_ref": tx_ref,
        "amount": REPORT_PRICE,
        "currency": CURRENCY,
        "redirect_url": f"{BASE_URL}/pay/callback",
        "customer": {"email": email, "phonenumber": tel, "name": email.split("@")[0]},
        "customizations": {
            "title": "Soléo — Rapport solaire",
            "description": "Rapport de dimensionnement et de rentabilité",
        },
        # Méthodes : mobile money UEMOA (Orange/MTN/Moov) + carte. Le reste se règle
        # dans le dashboard Flutterwave (activer Wave, etc.).
        "payment_options": "card, mobilemoneyfranco",
    }
    try:
        r = requests.post(
            f"{FLW_BASE}/payments",
            json=payload,
            headers={"Authorization": f"Bearer {FLW_SECRET_KEY}"},
            timeout=20,
        )
        body = r.json()
    except Exception as e:
        return jsonify(ok=False, error=f"Flutterwave injoignable: {e}"), 502

    if body.get("status") == "success" and body.get("data", {}).get("link"):
        return jsonify(ok=True, link=body["data"]["link"], tx_ref=tx_ref)
    return jsonify(ok=False, error=body.get("message", "Échec de l'initialisation.")), 502


def _verify_transaction(transaction_id) -> dict | None:
    """Vérifie une transaction via l'API Flutterwave. Renvoie data si succès, sinon None."""
    if not (transaction_id and FLW_SECRET_KEY):
        return None
    try:
        r = requests.get(
            f"{FLW_BASE}/transactions/{transaction_id}/verify",
            headers={"Authorization": f"Bearer {FLW_SECRET_KEY}"},
            timeout=20,
        )
        d = r.json().get("data", {})
    except Exception:
        return None
    ok = (d.get("status") == "successful"
          and int(d.get("amount", 0)) >= REPORT_PRICE
          and d.get("currency") == CURRENCY)
    return d if ok else None


def _mark_paid(tx_ref, transaction_id):
    with db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE tx_ref=?", (tx_ref,)).fetchone()
        if not row:
            return
        if not row["paye"]:
            conn.execute(
                "UPDATE payments SET statut='paye', paye=1, transaction_id=? WHERE tx_ref=?",
                (str(transaction_id), tx_ref),
            )
            conn.commit()
            generate_report_pdf(row)  # déclenche la génération (hook ESTHER)


# --------------------------------------------------------------------------
# Paiement — retour de redirection (UX). La source de vérité reste le webhook.
# --------------------------------------------------------------------------
@app.route("/pay/callback")
def pay_callback():
    tx_ref = request.args.get("tx_ref", "")
    status = request.args.get("status", "")
    transaction_id = request.args.get("transaction_id", "")

    if status in ("successful", "completed") and tx_ref:
        d = _verify_transaction(transaction_id)
        if d:
            _mark_paid(tx_ref, transaction_id)
            return redirect(f"/?status=successful&tx_ref={tx_ref}")
    return redirect(f"/?status=failed&tx_ref={tx_ref}")


# --------------------------------------------------------------------------
# Paiement — webhook (source de vérité)
# --------------------------------------------------------------------------
@app.route("/api/pay/webhook", methods=["POST"])
def pay_webhook():
    # Flutterwave envoie l'en-tête 'verif-hash' égal au secret configuré.
    if FLW_SECRET_HASH and request.headers.get("verif-hash") != FLW_SECRET_HASH:
        return "", 401

    event = request.get_json(silent=True) or {}
    d = event.get("data", {})
    tx_ref = d.get("tx_ref")
    transaction_id = d.get("id")

    if tx_ref and d.get("status") == "successful":
        # Re-vérifie via l'API par sécurité avant de créditer.
        if _verify_transaction(transaction_id):
            _mark_paid(tx_ref, transaction_id)
    return "", 200


# --------------------------------------------------------------------------
# État du paiement / données du rapport
# --------------------------------------------------------------------------
@app.route("/api/report/<tx_ref>")
def report_status(tx_ref):
    with db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE tx_ref=?", (tx_ref,)).fetchone()
    if not row:
        return jsonify(ok=False, error="Transaction inconnue."), 404
    paye = bool(row["paye"])
    out = {"ok": True, "paye": paye, "statut": row["statut"]}
    if paye:
        out["rapport"] = compute_report(json.loads(row["projet"] or "{}"))
    return jsonify(out)


# --------------------------------------------------------------------------
# Admin : liste des leads (protégé)
# --------------------------------------------------------------------------
@app.route("/api/admin/leads")
def admin_leads():
    if not ADMIN_TOKEN or request.args.get("token") != ADMIN_TOKEN:
        return jsonify(ok=False, error="Non autorisé."), 401
    with db() as conn:
        rows = conn.execute("SELECT * FROM leads ORDER BY id DESC LIMIT 500").fetchall()
    return jsonify(ok=True, leads=[dict(r) for r in rows])


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=True)
