# CFP Reminders

Outil CLI pour suivre les dates limites des **Call for Papers** (CFP) des conférences tech, avec un focus sur la France.

## Pourquoi ?

Les deadlines des CFP passent vite. Cet outil agrège les CFP depuis [developers.events](https://developers.events), les filtre par pays, les trie par urgence et les affiche dans le terminal pour ne rien manquer. Chaque lundi, il poste aussi un rappel dans l'espace Google Chat « Events » de TechTown.

## Quoi ?

- **Source de données** : [developers.events/all-cfps.json](https://developers.events/all-cfps.json)
- **Filtrage** : CFPs dont la localisation contient le pays demandé (ex. `(France)`)
- **Groupement par urgence** :
  - 🔴 **Cette semaine** (0 à 7 jours)
  - 🟡 **Ce mois-ci** (8 à 30 jours)
  - 🟢 **Plus tard** (31+ jours)
- **Cache local** : 1 heure de TTL pour limiter les appels API
- **Rappel Google Chat** : chaque lundi, les CFP qui ferment dans les 30 jours (voir plus bas)

## Comment ça marche ?

1. Récupération des données via l’API developers.events
2. Cache dans `~/.cache/cfp-reminders/cfps.json` (TTL 1 h)
3. Filtrage par pays et par date (seulement les deadlines futures)
4. Tri par date croissante
5. Affichage en table dans le terminal (Rich)

En cas d’erreur réseau, l’outil utilise le cache expiré si disponible (avec avertissement).

## Utilisation

### Prérequis

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (recommandé pour l’installation)

### Installation

```bash
# Avec uv (recommandé)
uv tool install .

# Ou en mode développement
uv sync
uv run cfp-reminders
```

### Commandes

```bash
# Afficher les CFPs en France (par défaut)
cfp-reminders

# Forcer le rafraîchissement (ignorer le cache)
cfp-reminders --refresh

# Filtrer par un autre pays
cfp-reminders --country "Germany"
cfp-reminders --country "Belgium"
```

### Options

| Option | Description | Défaut |
|--------|-------------|--------|
| `--country` | Pays à filtrer (ex. `France`, `Germany`) | `France` |
| `--refresh` | Ignorer le cache et récupérer les données à jour | `false` |
| `--chat` | Poster un rappel dans Google Chat au lieu d'afficher les tables | `false` |
| `--webhook-url` | Webhook entrant Google Chat (ou variable `GOOGLE_CHAT_WEBHOOK_URL`) | aucun |
| `--days` | Fenêtre du rappel : CFP qui ferment dans N jours | `30` |
| `--meetown` | Envoyer à Meetown tous les CFP ouverts du pays, en JSON | `false` |
| `--meetown-url` | Endpoint Meetown (ou variable `MEETOWN_ENDPOINT_URL`) | aucun |
| `--meetown-id-token` | Jeton d'identité Google pour Meetown (ou variable `MEETOWN_ID_TOKEN`) | aucun |
| `--dry-run` | Avec `--chat` ou `--meetown`, affiche ce qui serait envoyé sans le poster | `false` |

### Rappel hebdomadaire dans Google Chat

Le workflow `.github/workflows/cfp-reminder.yml` poste chaque lundi à 9 h 07 (heure de Paris) les CFP en France qui ferment dans les 30 jours. Si aucun CFP n'est concerné, rien n'est posté.

Mise en place :

1. Dans l'espace Google Chat, ouvrir *Applications et intégrations* > *Webhooks*, puis créer un webhook.
2. Enregistrer son URL dans le secret `GOOGLE_CHAT_WEBHOOK_URL` du dépôt.
3. Lancer le workflow à la main (*Run workflow*). Le dry-run est coché par défaut : le message s'affiche alors dans les logs sans être posté.

Chaque PR lance aussi ce workflow en dry-run. Le job `notify` est un check obligatoire sur `main`, avec `lint` et `test` : une PR qui casserait le rappel ne peut pas être mergée.

À savoir : sur un dépôt public, GitHub désactive un workflow planifié après 60 jours sans activité. Un commit ou une réactivation depuis l'onglet *Actions* le relance.

### Envoi vers Meetown

`cfp-reminders --meetown` envoie en POST la liste complète des CFP ouverts du pays, au format décrit par [`schemas/cfp-snapshot.schema.json`](schemas/cfp-snapshot.schema.json). Chaque envoi remplace le précédent : un CFP absent est clos. La clé stable est l'URL du CFP (`id`). Un snapshot vide n'est jamais envoyé, pour ne pas effacer Meetown sur une panne de developers.events.

L'authentification passe par un **jeton d'identité Google (OIDC)**, pas par un secret statique : il part dans l'en-tête `Authorization: Bearer`, uniquement vers une URL `https://`. Il est émis pour le compte de service `github-actions@techtown-cfp-reminders.iam.gserviceaccount.com`, avec l'audience `meetown-ingestion`, et ne vit que quelques minutes. Le code ne l'obtient pas lui-même : il le lit dans la variable d'environnement `MEETOWN_ID_TOKEN`, que le workflow GitHub Actions remplit (voir plus bas).

| Variable | Rôle |
|----------|------|
| `MEETOWN_ENDPOINT_URL` | Endpoint de Meetown : `https://meetown-api-4vjrdhjrrq-ew.a.run.app/api/internal/ingestion/cfp-reminders` |
| `MEETOWN_ID_TOKEN` | Jeton d'identité Google, audience `meetown-ingestion` (en-tête `Authorization`, lu par Meetown) |
| `MEETOWN_INVOKER_TOKEN` | Jeton d'identité Google du même compte, audience `https://meetown-api-4vjrdhjrrq-ew.a.run.app` (en-tête `X-Serverless-Authorization`, lu par Cloud Run). Facultatif en local, obligatoire en production : `meetown-api` est un service privé. |

Aucun secret `MEETOWN_*` n'est à créer dans le dépôt : pas de jeton statique à stocker. Passer l'URL et le jeton par les variables d'environnement plutôt qu'en options, pour qu'ils n'apparaissent pas dans l'historique du shell.

Réponses de Meetown :

- `202` : le snapshot est accepté. Les compteurs (`created`, `completed`, `unchanged`, `closed`, `setAside`) et le `status` sont affichés.
- `400` : le contrat n'est pas respecté. Le `code` et les 5 premiers `issues` sont affichés.
- Démarrage à froid de Cloud Run (scale to zero, plusieurs dizaines de secondes) : le client attend la réponse jusqu'à 120 s, et refait jusqu'à 3 tentatives (pauses de 5 s puis 15 s) sur un échec de connexion ou un `502`/`503`/`504`. Un dépassement de délai en lecture n'est pas retenté : Meetown peut encore traiter le snapshot et un second recevrait un `409`.
- `401` ou `403` : jeton refusé (audience ou compte de service). Une réponse **HTML** vient de Cloud Run : jeton d'invocation absent ou d'une mauvaise audience, ou compte de service sans `roles/run.invoker` sur `meetown-api` (Terraform de Meetown). Une réponse JSON `INGESTION_*` vient de Meetown.
- Tout autre statut est une erreur. L'URL et le jeton n'apparaissent jamais dans les messages, redirections refusées.

```bash
cfp-reminders --meetown --dry-run   # Affiche le JSON, n'envoie rien
```

#### Exemple d'étape GitHub Actions

À titre d'exemple : l'étape quotidienne n'est pas encore dans le workflow planifié, elle viendra dans une PR séparée. Le jeton est obtenu par Workload Identity Federation : le dépôt `techtown-fr/cfp-reminders` est le seul à pouvoir emprunter le compte de service, sans clé à stocker.

```yaml
permissions:
  contents: read
  id-token: write # obligatoire pour obtenir un jeton OIDC GitHub

steps:
  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
  - uses: astral-sh/setup-uv@07a047e608db84b3d8c06cd9a7c7dcc9c355c18e # v10.3.2

  - name: Authenticate to Google Cloud
    id: auth
    uses: google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093 # v3.0.0
    with:
      workload_identity_provider: projects/690787741524/locations/global/workloadIdentityPools/github/providers/github
      service_account: github-actions@techtown-cfp-reminders.iam.gserviceaccount.com
      token_format: id_token
      id_token_audience: meetown-ingestion
      id_token_include_email: true # requis par Meetown

  # Cloud Run lit ce second jeton (audience = l'URL de l'API) avant que Meetown ne voie l'appel
  - name: Authenticate to Google Cloud (Cloud Run invoker token)
    id: auth_invoker
    uses: google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093 # v3.0.0
    with:
      workload_identity_provider: projects/690787741524/locations/global/workloadIdentityPools/github/providers/github
      service_account: github-actions@techtown-cfp-reminders.iam.gserviceaccount.com
      token_format: id_token
      id_token_audience: https://meetown-api-4vjrdhjrrq-ew.a.run.app
      id_token_include_email: true
      create_credentials_file: false

  - name: Push the CFP snapshot to Meetown
    env:
      MEETOWN_ENDPOINT_URL: https://meetown-api-4vjrdhjrrq-ew.a.run.app/api/internal/ingestion/cfp-reminders
      MEETOWN_ID_TOKEN: ${{ steps.auth.outputs.id_token }}
      MEETOWN_INVOKER_TOKEN: ${{ steps.auth_invoker.outputs.id_token }}
    run: uv run --frozen --no-dev cfp-reminders --meetown
```

Le fournisseur est le pool Workload Identity commun à toute l'organisation (`techtown-infra`) ; le compte de service du projet `techtown-cfp-reminders` n'est utilisable que depuis ce dépôt. C'est ce que fait le workflow `.github/workflows/meetown-snapshot.yml` : tous les jours à 6 h 07 (heure de Paris), ou à la main (*Run workflow*, dry-run coché par défaut). Sur une PR il ne tourne qu'en dry-run, sans authentification. Si le jeton échoue en 403, vérifier que `iamcredentials.googleapis.com` est activée sur le projet `techtown-cfp-reminders`.

## Développement

```bash
# Installer les dépendances
uv sync --all-groups

# Lancer les tests (avec couverture)
uv run pytest --cov=cfp_reminders

# Linter et formatter (Ruff)
uv run ruff check . --fix
uv run ruff format .

# Hooks pre-commit (optionnel)
uv run pre-commit install
uv run pre-commit run --all-files
```

## Licence

[MIT](LICENSE), © 2026 TechTown.
