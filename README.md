# Soléo — Backend

Calculateur solaire grand public / PME (Côte d'Ivoire) : leads installateurs + paiement du rapport premium via **Flutterwave** (Wave, Orange Money, MTN, carte).

## Structure

```
soleo_backend/
├── app.py              # API Flask (leads + paiement Flutterwave)
├── static/index.html   # Frontend (le calculateur)
├── requirements.txt
├── .env.example        # variables à définir
└── README.md
```

## Lancer en local

```bash
pip install -r requirements.txt
cp .env.example .env        # puis remplir les valeurs
# charger les variables (ou utiliser python-dotenv) puis :
python app.py
# -> http://localhost:5000
```

Sans clé Flutterwave, le calculateur et les leads fonctionnent ; le paiement renvoie une erreur propre (503).

## Configuration Flutterwave

1. Créer un compte sur le dashboard Flutterwave, rester en **mode test** pour commencer.
2. **Settings > API Keys** : copier la *Secret Key* dans `FLW_SECRET_KEY`.
3. **Settings > Webhooks** :
   - URL : `https://VOTRE-APP.onrender.com/api/pay/webhook`
   - Définir une *Secret hash* et la reporter dans `FLW_SECRET_HASH`.
4. **Settings > Payment methods** : activer mobile money (Orange/MTN/Moov), Wave, carte.
5. Passer en **mode live** quand tout est validé (nouvelles clés live).

Le flux : `/api/pay/init` crée la transaction → redirection vers le checkout Flutterwave → retour sur `/pay/callback` (vérifié) → le **webhook** confirme (source de vérité) → le rapport est débloqué.

## Déploiement Render

1. Pousser ce dossier sur un dépôt GitHub.
2. Render > **New > Web Service** > connecter le dépôt.
3. Réglages :
   - **Build command** : `pip install -r requirements.txt`
   - **Start command** : `gunicorn app:app`
4. **Environment** : ajouter toutes les variables de `.env.example`
   (mettre `BASE_URL` = URL Render réelle, ex. `https://soleo.onrender.com`).

### ⚠️ Persistance des données (important)

Le **free tier Render a un disque éphémère** : leads et paiements seraient perdus à chaque redéploiement. Deux options :

- **Disque persistant** (Render Starter) : créer un disque monté sur `/var/data`, puis définir `DB_PATH=/var/data/soleo.db`.
- **PostgreSQL** : pour passer à l'échelle, remplacer SQLite par Postgres (Render propose une base gérée gratuite). Le code isole l'accès DB dans `db()` / `init_db()` — migration directe.

## API

| Méthode | Route | Rôle |
|---|---|---|
| GET | `/` | Frontend |
| POST | `/api/leads` | Enregistre un lead installateur |
| POST | `/api/pay/init` | Crée le paiement, renvoie le lien de checkout |
| GET | `/pay/callback` | Retour de redirection (vérifie + redirige) |
| POST | `/api/pay/webhook` | Notification Flutterwave (source de vérité) |
| GET | `/api/report/<tx_ref>` | État du paiement + données du rapport |
| GET | `/api/admin/leads?token=...` | Liste des leads (protégé) |

## À brancher ensuite

- **Rapport PDF premium** : la fonction `generate_report_pdf()` dans `app.py` est le point d'entrée pour le moteur **ESTHER** (dimensionnement détaillé + ROI 20 ans + PDF + envoi email).
- **Calibration** : les constantes `PSH`, `RATES`, `COSTS` en haut de `app.py` doivent rester synchronisées avec le frontend.
