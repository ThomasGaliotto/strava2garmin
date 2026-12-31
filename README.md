# strava2garmin

Synchronise automatiquement mes activités **Strava** (MyWhoosh, Zwift, Rouvy, etc.) vers
**Garmin Connect**, avec toutes les données: GPS, altitude, vitesse, fréquence cardiaque,
cadence, puissance, température, tours, et les résumés (NP, travail, calories, dénivelé).

## Pourquoi je fais ça

Je roule en indoor sur **MyWhoosh**, qui envoie mes séances sur Strava, mais **pas sur
Garmin Connect**. Résultat: dans Garmin, mes séances home-trainer n'existent pas. Ma
charge d'entraînement, mon statut d'entraînement, ma récupération et mon historique sont
donc faux, alors qu'une bonne partie de mon volume se fait sur MyWhoosh.

Les solutions existantes ne me convenaient pas:

- **Export manuel** (GPX depuis Strava, puis import dans Garmin): c'est fastidieux, et le
  GPX de Strava ne contient pas la puissance ni la cadence.
- [mywoosh2garmin](https://github.com/jdelrue/mywoosh2garmin): il passe par l'API privée
  de MyWhoosh et ne gère pas le MFA Garmin.
- [strava-activities-bulk-exporter-for-garmin-connect](https://github.com/ZeanQin/strava-activities-bulk-exporter-for-garmin-connect):
  il fait du scraping avec un cookie de navigateur, ne sort que du GPX et n'envoie rien
  vers Garmin.
- Les scripts basés sur `garth` ne marchent plus: la lib est
  [dépréciée](https://github.com/matin/garth) depuis que Garmin a changé son
  authentification.

J'ai donc écrit un outil propre et simple. Strava sert de point central (tout y arrive
déjà), et l'outil tourne tout seul toutes les 15 minutes.

## Comment ça marche

```
Strava API (OAuth officiel)          Garmin Connect
  ├─ liste des nouvelles activités       ▲
  ├─ détail (nom, tours, calories…)      │ import du .fit (python-garminconnect)
  └─ streams (1 Hz: GPS, FC, W, rpm…)    │
            └──► reconstruction d'un vrai fichier FIT ──┘
```

1. L'API Strava ne donne pas le fichier d'origine, mais elle donne **tous les canaux
   enregistrés** sous forme de *streams*. L'outil reconstruit à partir d'eux un fichier
   FIT d'activité complet:
   - les records seconde par seconde;
   - les événements timer (pauses);
   - les tours Strava;
   - une session avec moyennes et max (FC, puissance, cadence, vitesse), puissance
     normalisée, travail (kJ), calories et dénivelé;
   - le bon sport et le bon sous-sport (une `VirtualRide` devient
     *cycling / virtual_activity*).

   Les moyennes sont recalculées à partir des données (les FIT MyWhoosh les laissent
   souvent vides), et la température fictive des plateformes indoor est supprimée.
2. Le FIT est envoyé avec l'endpoint **import** de Garmin. Garmin le traite comme un
   import et **ne le renvoie pas vers Strava**, ce qui évite les boucles et les doublons.
3. Le nom et la description Strava sont recopiés sur l'activité Garmin.
4. Un fichier d'état retient ce qui a déjà été traité. Si Garmin répond « Duplicate
   Activity », l'activité est simplement marquée comme déjà présente.

**Ce qui n'est pas synchronisé:**

- les activités enregistrées par une montre ou un compteur Garmin, qui sont déjà dans
  Garmin Connect (filtre `SKIP_DEVICES`);
- les saisies manuelles Strava, qui n'ont aucune donnée enregistrée.

### Toutes les X minutes ?

C'est un timer systemd qui lance une passe toutes les **15 minutes, de 8h à 22h** (rien la nuit). Une passe sans
nouvelle activité ne coûte qu'un seul appel à l'API Strava, très loin des quotas
(200 requêtes / 15 min, 2000 / jour). Les webhooks Strava demanderaient une URL publique
permanente, ce qui est beaucoup de complexité pour un gain de quelques minutes.

## Installation

Il faut Python ≥ 3.12 et [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/ThomasGaliotto/strava2garmin.git
cd strava2garmin
uv tool install .
```

### 1. Créer une application API Strava (gratuit, 2 min)

Sur <https://www.strava.com/settings/api>:
- *Application Name*: ce que tu veux (ex. `strava2garmin perso`)
- *Website*: `http://localhost`
- *Authorization Callback Domain*: `localhost`

Note ensuite le **Client ID** et le **Client Secret**.

```bash
mkdir -p ~/.config/strava2garmin
cp config.env.example ~/.config/strava2garmin/config.env
chmod 600 ~/.config/strava2garmin/config.env
# puis remplis STRAVA_CLIENT_ID et STRAVA_CLIENT_SECRET
```

### 2. Connecter les comptes (une seule fois)

```bash
strava2garmin auth-strava   # ouvre le navigateur, autorise "activity:read_all"
strava2garmin auth-garmin   # email + mot de passe + code MFA si activé
```

Le mot de passe Garmin n'est jamais enregistré: seuls les jetons de session le sont, dans
`~/.local/share/strava2garmin/` (droits 600). Si la machine n'a pas de navigateur, colle
dans le terminal l'URL `http://localhost:8721/callback?code=…` vers laquelle Strava te
redirige.

### 3. Tester

```bash
strava2garmin sync --dry-run              # construit les FIT sans rien envoyer
strava2garmin export 1234567890 -o a.fit  # exporte une activité précise en FIT
strava2garmin sync                        # envoie pour de vrai
strava2garmin status
```

Pour récupérer l'historique: `strava2garmin sync --since 2026-01-01`.

### 4. Automatiser (toutes les 15 min, de 8h à 22h)

```bash
mkdir -p ~/.config/systemd/user
cp systemd/strava2garmin.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now strava2garmin.timer
loginctl enable-linger "$USER"          # pour que ça tourne même sans session ouverte
journalctl --user -u strava2garmin -f   # logs
```

Sans systemd (Docker, Windows, Mac), `strava2garmin watch --interval 15` fait la même
chose en boucle.

## Configuration

Tout se règle dans `~/.config/strava2garmin/config.env` (voir
[`config.env.example`](config.env.example)):

| Variable | Défaut | Rôle |
|---|---|---|
| `SYNC_SINCE` | il y a 7 jours | Ne pas remonter avant cette date |
| `SPORT_TYPES` | tous | Ex. `VirtualRide,Ride` |
| `SKIP_DEVICES` | `Garmin` | Ignore les activités venant de ces appareils |
| `ONLY_DEVICES` | — | Ex. `MyWhoosh` pour ne synchroniser que MyWhoosh |
| `SPOOF_GARMIN_DEVICE` | `true` | Voir ci-dessous |
| `COPY_NAME` | `true` | Recopie le titre et la description Strava |

### `SPOOF_GARMIN_DEVICE`

Garmin Connect ne calcule le **Training Effect**, la **charge d'entraînement** et le
**statut d'entraînement** que pour les fichiers venant d'un appareil Garmin. Avec
`true` (par défaut), le FIT se déclare comme enregistré par un Edge 840, et la séance compte dans ces
métriques. Avec `false`, les données sont importées telles quelles, avec un
fabricant « développement ».

## Développement

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest
```

Les tests vérifient chaque FIT généré avec le décodeur officiel Garmin
(`garmin-fit-sdk`): intégrité, CRC, et contenu des records, tours, session et événements.

## Limites

- L'API Strava fournit les streams, pas le fichier d'origine. Les données exotiques
  (équilibre G/D, dynamique de pédalage) ne passent donc pas.
- L'auth Garmin utilise [python-garminconnect](https://github.com/cyberjunky/python-garminconnect),
  une bibliothèque non officielle: si Garmin change encore son login, il faudra la mettre
  à jour (`uv tool upgrade strava2garmin`).
- C'est un usage personnel de mes propres données. Respecte les
  [conditions de l'API Strava](https://www.strava.com/legal/api).

## Licence

MIT
