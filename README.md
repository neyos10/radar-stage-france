# 🎯 Radar Stage France

Pipeline autonome qui collecte toutes les 12 heures des offres de stage dans
les régions activées, les classe dans un ou plusieurs domaines, détecte les
nouveautés, envoie une alerte email optionnelle et publie un dashboard sur
GitHub Pages.

Architecture, état réel des sources et bugs connus : voir
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Usage personnel : stage PFE Data, France + Maroc

La branche `perso-data-france-maroc` ramène l'outil à son usage d'origine :
un radar personnel pour un stage PFE Data (début 2027, 4 à 6 mois).

- **Domaine** : `data_ia` seul (`enabled: true`). Les 16 autres domaines
  restent dans `data/domains.json` avec `enabled: false`.
- **Régions** : `france` et `maroc` actives, traitées à égalité (aucune
  région n'est bridée ; il n'existe pas de priorité par région dans le
  code). Belgique et Luxembourg restent dans `data/regions.json`, inactives.
- **Sources** : France → LinkedIn, Indeed, APEC, Adzuna, France Travail,
  The Muse, LinkedIn Posts ; Maroc → LinkedIn (`Morocco`), Indeed
  (`country_indeed: "Morocco"`, ma.indeed.com), LinkedIn Posts. APEC, Adzuna
  (index `/fr`), France Travail et The Muse sont `not_applicable_region` au
  Maroc. Glassdoor et Google Jobs restent retirés : retestés le 25/11/2026,
  ils répondent toujours HTTP 400 et 0 résultat.
- **Sources Maroc ajoutées (26/11/2026)** :
  - **Dreamjob** : flux RSS de la rubrique « Stages » de dreamjob.ma (autorisé
    par son robots.txt), une requête par run, annonces des 7 derniers jours.
  - **Stagiaires.ma** (source principale au Maroc) : lu directement, dans le
    respect de son robots.txt (tout est autorisé sauf `/api/` et les URL à
    paramètres, `Crawl-delay: 1`). Découverte par le sitemap des offres, puis
    lecture des seules pages nouvelles ou modifiées (données `JobPosting`
    schema.org), une requête toutes les 1,1 s, cache dans
    `data/stagiaires_cache.json`, offres expirées écartées. Premier test réel :
    14 offres PFE data/IA/IT retenues sur 128 publiées en 7 jours.
  - **Sites Maroc** : pages d'offre de ReKrute, Emploi.ma et Dreamjob
    trouvées via l'index de l'API Tavily (jamais de crawl direct : ReKrute
    l'interdit, Emploi.ma oppose un anti-bot). Même rythme que LinkedIn
    Posts, 5 requêtes rotatives par passage.
  - Ces deux sources publient des titres éditoriaux (« X recrute des
    stagiaires PFE en IT, data… ») : le mot « data » seul y compte comme
    positif, « recrute/recrutement » n'est pas pénalisé et un mot positif en
    résumé suffit (`MAROC_LOCAL_SCORING`). Activées par région via
    `regions.json` → `local_sources`.
- **Sites carrière lus en direct (29/11/2026)** :
  - **Postule.ma** (Maroc) : robots.txt respecté (seuls `/job/apply/` et la
    doc d'API sont interdits). Sitemaps « 72 h » et « 7 jours », ouverture des
    seules annonces de stage ou du domaine (titre dans l'URL), 1 page / 1,1 s,
    cache `data/postule_cache.json`. Vraie date de publication (`datePosted`).
    Premier test : 20 offres PFE data/IA (Danone, CGI, Expleo, Trigo…).
  - **Welcome to the Jungle** (France, et Maroc par la ville) : les pages
    d'offre répondent 403 aux robots, jamais contourné ; le radar lit
    uniquement les sitemaps publiés dans son robots.txt (titre, entreprise et
    ville sont dans l'URL). Titres sans accents d'origine (rétablis pour les
    mots courants), date de publication inconnue : annonce affichée tant
    qu'elle reste en ligne. Premier test : ~495 stages data/IA en France.
  - **SmartRecruiters** (France et Maroc) : API publique « Posting API »,
    sans clé, entreprise par entreprise (`config.json` →
    `smartrecruiters_companies` : Coface, Ubisoft, Lesaffre, Forvis Mazars,
    Devoteam, Bosch, Accor, SGS — l'identifiant est celui de l'URL
    jobs.smartrecruiters.com/<Identifiant>/…). Annonces en ligne publiées il
    y a moins de 45 jours, cache des descriptions
    `data/smartrecruiters_cache.json`.
- **Dashboard — dates** : filtre « Publiée » (24 h, 3 jours, 7 jours, date
  connue uniquement) et tri « plus récentes / plus anciennes d'abord ». Date
  de référence : la publication si elle est connue, sinon la première
  détection par le radar.
- **Sources désactivées** (`config.json` → `disabled_sources`, code conservé) :
  APEC et The Muse (anti-bot HTTP 403, y compris depuis GitHub Actions),
  Adzuna (clé à renouveler). Elles ne sont ni appelées ni affichées.
- **LinkedIn Posts** : recherche Tavily « advanced » (2 crédits) au
  vocabulaire des recruteurs (« stage PFE … Maroc recrute stagiaire ») sur
  une semaine, **activée au Maroc seulement** (`local_sources`). Mesuré le
  26/11/2026 : au Maroc, 13 posts trouvés dont 3 retenus (Expleo, Circet
  « Stage PFE – Data »…) ; en France, 0 post sur 6 formulations, le moteur
  n'indexe quasiment pas les posts LinkedIn français. Seuil de score 1 pour
  les posts (`LINKEDIN_POSTS_SCORING`), titre de carte = début du post.
  Aucun connecteur ni API LinkedIn n'est utilisé : l'API officielle ne permet
  pas de rechercher des posts ou des offres.
- **Dashboard** : seules les sources ayant des offres affichées ont une puce
  de filtre ; l'état de chaque connecteur reste dans « État des connecteurs ».
- **Requêtes Maroc** : les requêtes françaises du domaine. Les variantes
  anglaises testées sur LinkedIn Maroc (« data engineer intern », « data
  internship », « PFE data ») ont rapporté 0 offre acceptée pour ~50 s de
  scan : retirées, mais le mécanisme reste
  (`regions.json` → `linkedin_extra_queries`). Le rendement de chaque requête
  est consigné dans `source_status.json` (`query_yield`).
- **Durée** : ~11 min en local, dominée par LinkedIn France (~60 s par
  requête à cause de l'espacement des pages imposé par JobSpy ; ~145 s pour
  la requête qui récupère les descriptions).
- **Scoring data_ia** : un mot positif dans le titre, ou au moins **3** mots
  positifs distincts en description seule (`description_only_min_positives`).
  « recrutement » n'est pénalisé que dans le titre (`negative_title_only`),
  « marketing » l'est sauf dans « marketing analytics »
  (`negative_exceptions`). Les autres domaines gardent leur calibration
  historique.
- **Dashboard** : région « Toutes » par défaut, badge région sur chaque
  carte, groupe Domaine masqué (un seul domaine). Le badge
  « Visa-friendly probable » n'apparaît que sur les offres en France
  (`config.json` → `highlight_regions`).
- **Fenêtre** : la collecte couvre les 36 dernières heures (trois intervalles
  de scan, pour qu'un run retardé ou manqué ne laisse pas de trou ; les
  doublons du chevauchement sont fusionnés par identifiant stable) ; le
  dashboard affiche les offres publiées (ou vues pour la première fois) dans
  les 7 derniers jours (`days_window`). Seules APEC et The Muse, qui
  renvoient la liste complète des offres ouvertes, peuvent masquer une offre
  plus tôt (absence = offre fermée).
- **Store** : les offres rattachées uniquement à des domaines ou régions
  désactivés sont masquées à l'affichage (pas supprimées). Toute entrée
  qu'aucun run n'a revue depuis 14 jours est purgée.
- **Planification** : deux scans par jour, `17 */12 * * *` UTC (00:17 et
  12:17 UTC), plus le bouton « Run workflow ». GitHub peut retarder ou sauter
  un run planifié : l'heure du prochain scan affichée est une estimation.
  Un run où aucun connecteur ne répond n'est pas publié (store, mémoire et
  dashboard précédents conservés) ; `python scan.py --validate-output`
  bloque la publication si les fichiers générés sont incohérents, et un
  échec du workflow publie seulement `docs/scan_state.json`
  (`python scan.py --record-failure`).
- **État du scan** (`docs/scan_state.json`) : dernier scan réussi, état du
  dernier essai, fréquence, prochain scan estimé, version des données. Le
  dashboard ouvert le relit toutes les 5 minutes et recharge les cartes à
  chaud si une nouvelle version est publiée, sans perdre filtres ni statuts.
- **Dates** : chaque offre distingue `published_at` (publication selon la
  source, avec sa précision : « date et heure » ou « jour seul »),
  `first_seen` (première détection) et `last_seen_run` (dernière détection).
  Les filtres 12 h / 24 h n'incluent que les dates à l'heure près ; les dates
  inconnues n'entrent dans une fenêtre que si « Inclure les dates inconnues »
  est activé. L'heure du scan n'est jamais affichée comme date de publication.
- **Recruteurs** (`recruiters.py`, cache `data/recruiters_cache.json`) : dans
  l'ordre, personne citée dans l'annonce (ou créatrice de l'annonce dans
  SmartRecruiters), LinkedIn (jamais consulté : robots.txt l'interdit et une
  connexion est exigée), recherche Web Tavily (pages réellement lues,
  robots.txt respecté), site Carrières officiel. Aucun nom, titre, profil ou
  e-mail n'est inventé ; sans personne vérifiée, la carte affiche « Aucun
  recruteur vérifié trouvé » et le meilleur canal officiel. Budget :
  `config.json` → `recruiter_search` (2 recherches par scan, cache 21 jours).
- **Ouverture des candidatures** (`application_status.py`, avant la recherche
  de recruteurs) : chaque offre affichable reçoit `applicationStatus`
  (open / closed / unknown), `applicationStatusReason`,
  `applicationStatusSourceUrl`, `applicationStatusCheckedAt`,
  `applicationDeadline` et `closedAt`. Fermée seulement sur preuve explicite :
  date limite dépassée (validThrough ou texte de l'annonce), phrase de
  fermeture explicite même en HTTP 200, statut inactif de l'API
  SmartRecruiters, 404/410 ou page « offre non trouvée » confirmés par une
  seconde requête, redirection vers une page de suppression. 401/403/429,
  CAPTCHA, connexion, timeout, erreur serveur ou page JavaScript → « unknown »
  (dernière vérification fiable conservée, nouvel essai à 12 h puis 24 h,
  48 h, 72 h max). L'absence d'une offre dans une recherche ne la ferme pas.
  LinkedIn et Indeed ne sont jamais lus (robots.txt / connexion) : une offre
  listée par leur recherche au scan courant compte comme ouverte, sinon
  « Ouverture non vérifiée ». Date limite sans heure : ouverte jusqu'à
  23:59:59 dans le fuseau du pays (hypothèse enregistrée). Les offres fermées
  quittent la liste et les compteurs actifs mais restent en archives
  (filtre « Fermées (archives) », 120 jours) pour garder l'historique de
  suivi. Budget : `config.json` → `application_check` (120 requêtes par
  scan, 40 par domaine, revalidation des offres ouvertes toutes les 24 h).
- **Doublons et suivi** : chaque carte porte une empreinte (entreprise +
  intitulé normalisés, ville). Un stage marqué « Déjà postulé » le reste
  quand il réapparaît sur un autre site ou republié avec un nouveau lien
  (mesuré : 126 stages sur 1 059 présents sous plusieurs identifiants du 27/11
  au 02/12/2026). Deux offres de même intitulé dans deux villes différentes
  restent distinctes. Boutons « Exporter / Importer mon suivi » et alerte si
  le navigateur n'enregistre pas le suivi (navigation privée).
- **Note personnalisée** (`matching.py`, `data/profile.json`) : note sur 100
  = intérêt du domaine (préférences) × 0,55 + compatibilité des compétences ×
  0,45, avec une raison courte (« Bon match Python/SQL/Airflow ; Azure à
  apprendre »). Une compétence manquante réduit modérément la note ; les
  offres IA/ML sont classées plus bas sauf si leurs missions comptent une
  part réelle de données (pipelines, SQL, reporting), jamais exclues. Le score
  brut de mots-clés reste le filtre d'admission, sans échelle, et n'est pas
  affiché comme une note. Vues « Toutes les opportunités compatibles » et
  « Meilleures correspondances » (note ≥ 70). Le profil ne contient aucune
  donnée d'identité (dépôt public).
- **Requêtes** : variantes FR/EN (`extended_queries`) pour Indeed et France
  Travail ; LinkedIn garde ses 9 requêtes (≈ 21 min par scan, limite 45 min).
- **Recruteurs — diagnostic du 02/12/2026** : 0 contact sur 1 218 offres. En
  cause : 2 recherches par scan (1 entreprise / 364), recherches vides
  gardées 21 jours, résultats dominés par LinkedIn (illisible) et des sites
  d'emploi, extraction limitée à « Nom – Titre » sur une ligne. Corrigé :
  budget calculé sur la consommation réelle Tavily (API /usage, partagée avec
  LinkedIn Posts et Sites Maroc), requêtes tournantes, domaines illisibles et
  courtiers en données exclus, extraction HTML (cartes, deux lignes, poste
  avant le nom, tableaux, données structurées Person), candidats écartés
  tracés avec leur raison, caches séparés (trouvé 21 j, vide 5 j, erreur ou
  blocage 12/24/48 h sans perdre les contacts fiables), statut réel par offre
  (en attente, trouvé, sans contact, bloqué, erreur), lien de recherche
  LinkedIn à ouvrir soi-même. Vérification réelle sur 5 entreprises
  (Capgemini, CGI, Centrale Danone au Maroc ; Coface, Sopra Steria en France) :
  31 pages officielles et carrières lues, aucun recruteur nommé publiquement
  hors LinkedIn et courtiers. Trace d'une entreprise :
  `TAVILY_API_KEY=… python recruiters.py "Entreprise" "Pays"`.
- **Suivi personnel** : ouvrir une annonce (titre ou « Ouvrir l'annonce »)
  la marque « Déjà postulé » ; ouvrir un profil recruteur le marque
  « Contacté » ; une notification permet d'annuler. Statuts dans le
  navigateur (`localStorage`, clés `stage-radar-applied-v1` et
  `stage-radar-contacted-v1`), jamais envoyés. Aucune candidature, aucun
  message ni aucune invitation n'est envoyé.

Retour à la version multi-domaine : `git checkout v-multi-domaine`.

## Sources

Les sept sources actives sont LinkedIn et Indeed via JobSpy, APEC, Adzuna,
The Muse, France Travail et LinkedIn Posts. Chaque source est isolée :
un blocage 403/429, un timeout ou l'absence d'une clé API n'arrête pas les
autres connecteurs.

Glassdoor, Google Jobs et Jooble ont été retirés du code : sur plusieurs
runs de production consécutifs, ils ont produit 0 offre acceptée dans 100 %
des cas (Glassdoor bloqué par son anti-bot, Google Jobs répondant vide sans
erreur, Jooble sans aucun filtre de type de contrat — 137/139 de ses
résultats n'étaient réellement pas des stages) tout en consommant du temps
de scan. L'historique Git conserve les implémentations si l'un d'eux
redevient exploitable un jour.

## Configuration produit

Le code métier n'est pas personnalisé dans `scan.py` :

- `data/domains.json` contient les 17 domaines (seul `data_ia` est actif sur
  cette branche), leurs requêtes, leurs vocabulaires positifs/négatifs et leur
  priorité de collecte optionnelle.
- `data/regions.json` contient les paramètres natifs de localisation. France
  et Maroc sont actives ; `enabled` active ou retire une région sans modifier
  le code.
  Les valeurs `country_indeed` confirmées pour `python-jobspy==1.1.82` sont
  exactement `France`, `Belgium`, `Luxembourg` et `Morocco` dans la
  [documentation officielle JobSpy](https://pypi.org/project/python-jobspy/).
- `data/config.json` contrôle le nom, la tagline, la fenêtre de fraîcheur et le
  badge d'entreprises mises en avant.
- les requêtes strictement identiques entre domaines actifs sont mutualisées ;
  les domaines désactivés ne déclenchent aucun appel réseau.

Le domaine `marketing_communication` a été ajouté après un échantillonnage réel
des offres LinkedIn Maroc classées « aucun domaine » (`REASON_NO_DOMAIN`) : sur
9 intitulés de stage confirmés extraits en direct via JobSpy le 17 juillet
2026, 6 ne matchaient aucun des 16 domaines précédents, dont 3 étaient des
stages marketing/communication (« Stagiaire Activations & Marketing »,
« Stagiaire en Marketing Digital », « Digital Marketing Intern ») — un
vocabulaire absent du catalogue et même explicitement placé en négatif dans
plusieurs domaines existants. Le même échantillon a aussi mis en évidence deux
mots-clés manquants dans des domaines existants, corrigés dans le même
correctif : « data analysis » (`data_ia`) et « business developer »
(`commerce_bizdev`), ainsi qu'une variante RH moderne, « people & culture »
(`rh`).

Le classifieur attribue par domaine +3 par terme positif dans le titre, +1 dans
la description, -4 par terme négatif dans le titre et -1 dans la description.
Une offre est retenue à partir du score 2 et peut porter plusieurs domaines ;
sans mot positif dans le titre, la description doit en citer au moins
`description_only_min_positives` distincts (2 par défaut, 3 pour `data_ia`).
Le filtre de contrat reste indépendant et exige `stage`, `stagiaire`, `intern`,
`internship`, `PFA` ou `PFE` dans le titre, sauf quand l'API certifie déjà le
stage.

Le dashboard responsive propose une vue synthétique du dernier scan, la santé
des connecteurs, une recherche par poste/entreprise/ville et des filtres
combinables par statut de candidature, source, domaine, région et entreprise
mise en avant. La région par défaut est « Toutes » dès que plusieurs régions
sont actives. Les groupes Région et Domaine sont masqués lorsqu'une seule
valeur est active. Le statut « postulé » reste dans le `localStorage` du navigateur et
n'est jamais envoyé à GitHub.

`data/offers.json` conserve le contenu complet des offres et leurs dates de
première/dernière observation. Une offre ne disparaît pas si son connecteur est
temporairement bloqué. Elle reste affichée 7 jours après sa publication (ou sa
première observation si la date est inconnue), sauf absence confirmée par APEC
ou The Muse. Les entrées inactives confirmées et celles qu'aucun run n'a revues
depuis 14 jours sont purgées.

## Installation

1. Publier le projet dans un dépôt GitHub public.
2. Dans Settings → Pages, choisir `Deploy from a branch`, branche `main`,
   dossier `/docs`.
3. Ajouter dans Settings → Secrets and variables → Actions les secrets utiles :

| Secret | Usage | Obligatoire |
|---|---|---|
| `SMTP_USER` | compte SMTP expéditeur | pour les emails |
| `SMTP_PASS` | mot de passe d'application | pour les emails |
| `ALERT_TO` | destinataire, sinon `SMTP_USER` | non |
| `ADZUNA_APP_ID` / `ADZUNA_APP_KEY` | API Adzuna | non |
| `THEMUSE_API_KEY` | API The Muse (relève la limite à 3600 req/h) | non — 500 req/h sans elle |
| `FT_CLIENT_ID` / `FT_CLIENT_SECRET` | API Offres d'emploi v2 | non |
| `TAVILY_API_KEY` | API Tavily pour LinkedIn Posts (1000 recherches/mois gratuites) | non |
| `EXA_API_KEY` | API Exa pour LinkedIn Posts (repli si Tavily absent/épuisé) | non |

Sans identifiants optionnels, leur source apparaît « non configurée » et le
reste du scan continue normalement. The Muse fonctionne même sans clé
(500 requêtes/heure, largement suffisant pour un run).

Le scan tourne automatiquement toutes les 12 heures (00:17 et 12:17 UTC). Pour un run immédiat, utiliser
**Run workflow** dans l'onglet GitHub Actions du dépôt. Le bouton
**Actualiser les offres** relit le dernier dashboard publié ; le
site ne demande et ne conserve aucun token GitHub.

## Fraîcheur et robustesse

- JobSpy reçoit `hours_old=24` (fenêtre de collecte fixe). Les dates relatives courantes
  sont normalisées ; une date inconnue est conservée et signalée, une date
  réellement trop ancienne est rejetée et journalisée.
- APEC utilise les filtres serveur stage (`typesContrat=597171`) et Bac+5
  (`niveauEtude=20019`), puis un budget borné de lectures de détail. Si cet
  endpoint détail bloque en 403/429, un circuit breaker dédié arrête les
  lectures restantes du run au lieu de répéter des échecs identiques.
  Comme The Muse, la recherche APEC ne liste que des offres
  actuellement ouvertes : leur fraîcheur est considérée vérifiée côté source
  (`freshness_verified`), une date de publication ancienne ne vaut jamais
  rejet « plus de 24 heures ».
- France Travail utilise `natureContrat=FS` et la fenêtre configurée.
- The Muse utilise le filtre serveur natif `level=Internship` (confirmation
  équivalente au filtre stage d'APEC) : aucune requête par mot-clé n'est
  nécessaire, une seule pagination par run couvre tout le catalogue pour la
  région, puis le scoring par domaine s'applique localement comme pour APEC.
  L'API ne propose aucun paramètre `hours_old` : la fraîcheur n'est donc pas
  revérifiée localement (`freshness_verified`, même mécanique que JobSpy) —
  une offre "Internship" toujours listée par l'API est traitée comme
  toujours active, indépendamment de sa date de publication d'origine.
- APEC, Adzuna, The Muse et France Travail ne sont jamais appelés
  hors France (limite du connecteur actuel, pas de la région) ; le
  diagnostic devient alors `not_applicable_region`.
- **LinkedIn Posts** est une source *X-ray* : elle n'ouvre jamais linkedin.com,
  ne se connecte à aucun compte et ne contourne aucun CAPTCHA. Elle lit
  uniquement ce qu'un moteur de recherche public expose déjà sur les URLs
  `linkedin.com/posts/...` — titre, extrait, URL. Trois providers en chaîne,
  du plus prioritaire au repli final : **Tavily** (API officielle, quota
  gratuit de 1000 recherches/mois renouvelé chaque mois), **Exa** (API
  officielle elle aussi, mais crédits d'essai à usage unique — épuisés en
  production après ~19 runs) puis **DuckDuckGo** en dernier repli. DuckDuckGo
  soumet systématiquement ces requêtes à son défi anti-bot (« bots use
  DuckDuckGo too »), aussi bien en local que sur les runners GitHub Actions —
  la garde `XRayBlockedError` détecte ce blocage et ne tente jamais de le
  lever. Quand un provider échoue, la cause de **chaque** tentative de la
  chaîne (pas seulement la dernière) reste consultable dans le statut de la
  source, pour ne jamais confondre un blocage DuckDuckGo avec des crédits
  Exa/Tavily épuisés.

  Pour préserver le quota gratuit Tavily, les sources Tavily (LinkedIn Posts
  et Sites Maroc) tournent au plus une fois toutes les
  `TAVILY_MIN_INTERVAL_HOURS` (11 h), quelle que soit l'heure du run : GitHub
  déclenche les runs planifiés à des heures imprévisibles, et les anciens
  créneaux fixes (6 h et 18 h UTC) n'étaient jamais atteints. Entre deux
  passages, le statut est `deferred` et n'affecte aucune offre déjà
  collectée. Budget : ~26 crédits/jour (posts « advanced » + Sites Maroc),
  soit ~780/mois sur les 1000 gratuits. Curseur et heure du dernier passage
  persistés dans `data/linkedin_posts_rotation.json` et
  `data/maroc_sites_rotation.json`.

  Contrairement aux autres sources, LinkedIn Posts n'interroge qu'un
  sous-ensemble rotatif du catalogue par run : ne pas retrouver une offre à
  un run donné ne prouve jamais sa disparition (la requête qui l'avait
  trouvée n'a simplement pas été rejouée). Ses offres expirent donc par
  fraîcheur (24 h après leur dernière vérification), jamais par
  non-réobservation. Un post accepté a soit une date précise extraite de son
  contenu, soit une fraîcheur garantie nativement par le moteur (`time_range`
  Tavily) — jamais aucune des deux, rejeté plutôt que conservé par
  précaution.
- un circuit breaker interrompt une source après deux blocages 403/429
  consécutifs pendant le run, sans affecter les autres.
- LinkedIn exécute toutes les requêtes actives (plafond anti-boucle 1000),
  ordonnées par priorité de domaine ; les trois premières récupèrent aussi la
  description complète. JobSpy espace lui-même ses pages LinkedIn.
- le budget `domaines actifs × régions actives` est purement informatif :
  aucun volume n'est réduit (`results_wanted` reste à 1000 pour LinkedIn et
  Indeed), un avertissement s'affiche seulement au-delà de six combinaisons.
  Usage perso : 1 × 2 = 2 combinaisons.
- le commit automatisé utilise un rebase et trois tentatives sans force-push.

Pour un benchmark ponctuel sans modifier le catalogue, les environnements
`RADAR_DOMAINS=data_ia,dev_web` et
`RADAR_REGIONS=france,belgique,luxembourg,maroc` surchargent les sélections
uniquement pour le processus courant.

Mesures réelles du 13 juillet 2026, sans écriture dans les données :

- référence 16 domaines × France : 121,5 s, 129 offres uniques ; budget
  appliqué `linkedin=9`, `indeed=11`, `glassdoor=6`, `google=11` ;
- Data/IA × France/Belgique/Luxembourg/Maroc : 303,7 s, 38 offres uniques
  (31/2/2/3 par région), sans réduction car quatre combinaisons restent sous
  le seuil de six.

## Vérification locale

```bash
python -m py_compile scan.py
python -m unittest discover -s tests -v
```

La suite contient 178 tests sans accès réseau.

Le pipeline ne se connecte à aucun compte des plateformes d'emploi. Il utilise
les pages publiques et les API officielles ; il est recommandé de conserver la
fréquence et les volumes raisonnables.
