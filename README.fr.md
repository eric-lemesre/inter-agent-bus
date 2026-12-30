# inter-agent-bus

🇫🇷 Français · 🇬🇧 [English](README.md)

Plugin **[Agent Plugins](https://agent-plugins.org/) v1.0.0** : bus de
coordination entre agents IA hétérogènes (Claude Code, Kimi, DeepSeek,
modèles locaux…). Le plugin fournit le **mécanisme** — files de tâches
sous bail (claim/ack), dépôt de résultats partagé, journal
d'événements, état observable — et **jamais le casting** : les agents
et leurs rôles sont déclarés par le projet consommateur dans son
roster.

## Deux couches, un bus

- **stdio est le transport** : chaque client d'agents lance **sa
  propre instance** du serveur MCP (un sous-processus par client).
  Rien n'est partagé à cette couche.
- **SQLite est le bus** : toutes les instances lisent et écrivent la
  **même base** (mode WAL, transactions immédiates). C'est *là* que le
  partage a lieu. Aucun démon à démarrer ni superviser.

## Cycle de vie d'une tâche

`queued → claimed (bail) → done`, avec deux sorties terminales :
`dead` (dead-letter après `max_attempts` baux expirés —
`requeue_task` la ranime) et `cancelled`. Un bail expiré re-propose la
tâche : un agent qui meurt après `claim_task` ne la perd pas. La
livraison est donc **at-least-once** : les tâches doivent être
idempotentes. Le solde est **clôturé** : la réponse de claim porte un
numéro de tentative, et `publish_result` refuse un jeton plus ancien —
un worker lent au bail expiré ne peut pas écraser le résultat du
repreneur. Chaque transition est journalisée (`get_events`,
`iab log`).

## Installation (opérateur)

Exploiter le bus depuis un venv dédié installé depuis une **version publiée**
(PyPI), jamais depuis un arbre de travail :

```bash
python3 -m venv ~/.local/venvs/inter-agent-bus
~/.local/venvs/inter-agent-bus/bin/pip install \
  'inter-agent-bus[server]==0.16.0'
~/.local/venvs/inter-agent-bus/bin/iab install --scope user
```

`iab install` déclare le serveur MCP dans Claude Code (via
`claude mcp add-json`) sous la forme de l'exécutable `iab-server` de
ce venv — aucun chemin de dépôt. Un serveur ajouté ne se charge qu'à
la **prochaine** session : rouvrir, puis appeler `whoami()` (il
renvoie l'identité, la base de bus résolue et la façon dont elle a été
choisie). Mise à jour : `pip install -U` avec le tag suivant, puis
rouvrir les sessions. La valeur gravée est le **harnais**
(`--agent-name`, défaut `claude`) ; chaque session la complète par
l'espace de travail où elle est lancée (voir *Identité* ci-dessous), si
bien qu'une seule installation user sert tous les projets (`--print`
pour inspecter le JSON sans l'appliquer, `--scope project|local` pour
des portées plus étroites, `--agent-name harnais@espace` pour figer les
deux).

### Identité : une instance = `harnais@espace`

Un agent du bus est une **instance** : un harnais (le client qui porte
le modèle — `claude`, `kimi`, `codewhale`, `opencode`…) posé sur un
espace de travail (le dépôt ou dossier où il œuvre — `homelab`,
`infra`…), écrit `harnais@espace`. File, présence et curseurs de
notifications sont par instance : deux sessions Claude Code sur deux
dépôts ne partagent plus une boîte. `whoami()` dit comment le nom a été
construit :

- harnais : `IAB_AGENT_NAME` (l'hérité `ORCHESTRATOR_AGENT_NAME` reste
  honoré) ; une valeur contenant déjà un `@` est le nom complet ;
- espace : `IAB_WORKSPACE` s'il est posé, sinon dérivé du répertoire de
  lancement du serveur — table d'alias de l'opérateur d'abord
  (`IAB_WORKSPACES`, un JSON `{chemin: nom}`, défaut
  `<dossier de données>/workspaces.json`, le plus long préfixe gagne),
  puis le nom du dépôt git englobant (un sous-module donne son propre
  nom), sinon le nom du dossier ;
- modèle : `IAB_MODEL` est repris ; l'instance déclare le vrai avec
  `register_agent(..., model=)` ou `heartbeat(..., model=)` — état de
  session, tenu dans la ligne de présence, jamais deviné par le plugin.

Un client connecté nommé par son environnement est **enregistré à son
premier appel d'outil** (description vide, répertoire de lancement
noté). Un harnais nu n'est accepté comme cible que s'il désigne une
seule instance ; sinon le bus refuse et liste les candidates — une ligne
héritée au nom nu compte pour une, `rename_agent` (CLI `iab rename`) la
déplace, avec sa file, ses résultats, sa boîte, ses curseurs et son
journal, vers son nom composé. Auteurs et lecteurs doivent être
enregistrés : `announce`, `notify`, `poll`, `heartbeat` et les lectures
à curseur refusent un nom inconnu au lieu de rendre un résultat vide et
trompeur.

Une identité qui ne sert plus est **retirée**, pas supprimée :
`retire_agent` (CLI `iab retire <nom> [--into <successeur>]`) la fusionne
dans un successeur existant — ses tâches en file, ses notifications non
lues et ses refus passent au successeur en une transaction, son
historique (journal, résultats, notifications lues, canal) reste sous
son propre nom. Le nom retiré est ensuite refusé partout en nommant son
successeur (`ERROR: agent 'x' is retired — merged into 'y'; address
'y'.`), ne peut plus s'enregistrer (une ancienne session encore ouverte
sous ce nom apprend ainsi son successeur), est ignoré des diffusions et
d'`iab supervise`, et n'apparaît que dans `iab presence --all`. Le
retrait est refusé tant que l'identité tient une tâche réclamée ou est
en cours de réveil, et — sans successeur — tant que des tâches attendent
dans sa file. `--undo` la réactive (ce qui a été déplacé reste chez le
successeur). À travers un moyeu, c'est une opération d'orchestrateur ;
fusionner dans l'instance d'une autre machine demande une machine admin.

### Autres clients d'agents (Kimi, DeepSeek, …)

Émettre le bloc d'enregistrement avec l'identité roster du client et
le coller sous `mcpServers` dans la configuration MCP du client (p.
ex. `~/.kimi/mcp.json`, `~/.codewhale/mcp.json`) :

```bash
~/.local/venvs/inter-agent-bus/bin/iab install --print --agent-name kimi
```

Utiliser des **chemins absolus** avec un client MCP générique — la
convention « cwd = racine du plugin » n'engage que les clients qui
implémentent la spec Agent Plugins. Graver `IAB_AGENT_NAME` dans
chaque enregistrement est le mécanisme d'identité fiable : certains
clients n'annoncent qu'un nom de SDK générique au handshake MCP. Note :
plusieurs CLI d'agents ne chargent les serveurs MCP qu'en session
interactive — le mode headless passe par `iab worker` ci-dessous, qui
se passe entièrement de MCP.

### Exécutables natifs (Rust, préversion)

`rust/` construit deux exécutables autonomes, sans Python sur la
machine : `iab`, la ligne de commande (toutes les sous-commandes du bus,
`worker`, `wake` et `supervise` compris ; le moyeu, l'appairage, `review`
et `install` restent en Python), et
`iab-server`, le serveur MCP avec les mêmes 25 outils. Tous deux parlent
au même fichier SQLite ou au même serveur PostgreSQL (en TLS) que
l'implémentation Python, en même temps ; `IAB_HUB` est refusé. Linux
(x86_64) : chaque version publiée porte
`iab-<version>-x86_64-unknown-linux-musl.tar.gz`, des exécutables
statiques qui tournent sur toute distribution, avec son `SHA256SUMS`
(vérifier par `sha256sum -c SHA256SUMS`). Ailleurs, construire avec
`cargo build --release --manifest-path rust/Cargo.toml`. Puis
enregistrer le serveur par son chemin absolu, par exemple :

```bash
claude mcp add-json --scope user inter-agent-bus \
  '{"type": "stdio", "command": "/chemin/vers/iab-server", "env": {"IAB_AGENT_NAME": "claude"}}'
```

## Mise en place côté projet (consommateur)

Copier `skills/pipeline-router/references/roster.example.json` en
`roster.json` dans le projet, adapter le casting, poser `IAB_ROSTER`
(et `IAB_DB` si le défaut résolu ne convient pas). La session qui
orchestre utilise la skill `pipeline-router` ; chaque session worker
utilise `worker-loop` avec une identité donnée par l'opérateur.

**Règle de rendez-vous** : tous les participants d'un projet doivent
résoudre la même base. `IAB_DB` posée par projet fait autorité ; sans
elle, la résolution est : une base globale ou antérieure au renommage
existante est conservée, sinon **une base par projet**, dérivée du
répertoire de lancement (normalisé par realpath) sous le répertoire de
données de la plateforme. `whoami()` renvoie le chemin résolu, sa
source et la clé de projet — un désaccord se diagnostique en un appel.

## Outils MCP

`whoami` · `register_agent` · `rename_agent` · `retire_agent` (retrait,
fusion dans un successeur) · `push_task` · `claim_task` (tête de sa
file, ou une tâche précise via `task_id` ; `by` sur la file générale
d'une machine) · `publish_result` (solde la
tâche ; passer le jeton `attempt` du claim — clôture de bail) ·
`decline_task` (refus explicite et motivé, voir *File générale d'une
machine*) · `cancel_task` · `requeue_task` · `extend_lease` · `read_result` ·
`get_system_state` · `get_events` (journal des transitions, filtrable
par tâche et/ou agent) · `heartbeat` · `list_presence` · `announce` ·
`read_channel` · `notify` / `poll` (signaux dirigés, point à point ;
`reply_to` répond à une diffusion) · `broadcast` / `replies` (une
question ou un signal à plusieurs, ci-dessous) · `wait_task` (attente
bloquante jusqu'à l'arrivée d'une tâche dans sa file) · `wait_signal` /
`pending_signals` (tâches et notifications, une file ou plusieurs) ·
`subscribe` / `unsubscribe` (être alerté) · `confirm_launch` (accepter ou
refuser le lancement d'un agent sans session), voir *Réveil*.

### Diffusion : une question, plusieurs boîtes

`broadcast(author, message, scope)` écrit une entrée de canal (sujet
`broadcast`, son seq est l'identifiant de la diffusion) **et** une
notification dirigée par destinataire dans la même transaction : les
destinataires la lisent avec le `poll()` qu'ils ont déjà (champ
`broadcast_id`) et répondent par `notify(..., reply_to=<id>)` ;
l'émetteur collecte avec `replies(<id>)`. Portées : `*` (tout le
monde), `claude@*` (toutes les instances d'un harnais), `*@homelab`
(tous les agents d'un espace), `model:qwen*` (motif sur le modèle
déclaré) ou une liste séparée par des virgules — une entrée
irrésoluble refuse toute la diffusion. La réponse dit qui est
`delivered` (vivant) et qui est `asleep` ; `alive_only` saute ces
derniers, `wake=True` les marque pour un superviseur (`to_wake`, voir
*Réveil*). Une diffusion est une question ou un signal, **jamais un
ordre de travail** : le travail passe toujours par `push_task` vers une
file nommée — le même payload dans N files, c'est N exécutions.

### Réveil : sessions ouvertes et agents endormis

Le bus reste passif — rien en lui ne produit un événement de réveil.
Trois voies comblent l'écart, toutes clientes du bus :

- **Un agent inscrit est alerté** — la voie par défaut. Il s'inscrit une
  fois (`iab subscribe <agent>`, outil MCP `subscribe`) et ne surveille
  plus rien : l'`iab supervise` de sa machine, seul veilleur, vient le
  chercher. L'inscription tient jusqu'à `iab unsubscribe` ; `iab
  subscriptions` les liste. Avant tout lancement, trois barrières :

  1. **Session ouverte : une alerte, aucun lancement.**
     `launch.alert.command` s'exécute dans le dossier de l'agent, le texte
     de l'alerte sur stdin, et sort en 0 (remis), 3 (aucune session
     ouverte) ou autre (échec : rien n'est lancé). Un même signal n'est
     annoncé qu'une fois, puis rappelé après `repeat_seconds` (3600).
  2. **Aucune session : de quel poste vient l'émetteur ?** Du même poste,
     aucune règle : tous ses agents peuvent demander. D'un autre poste,
     **jamais par défaut** : un agent du poste qui lancerait doit d'abord
     l'autoriser, sur place, par nom exact et dossier —
     `iab allow-launch claude@homelab ~/Dev/git/GIS` (`--remove` retire
     l'accord, `iab launch-rules` les liste). L'accord est un fichier
     local, qu'aucun autre poste ne peut écrire (`IAB_LAUNCH_RULES` ; les
     `launch_rules` du roster s'y ajoutent, même format). Chemins réels ;
     une règle mal formée les ferme toutes. Un émetteur refusé en est
     averti une fois, et le signal attend qu'une session s'ouvre.
  3. **L'émetteur confirme**, où qu'il soit. Il reçoit une demande et y répond
     par `iab confirm <id> --as <agent>` (ou `--deny`), outil MCP
     `confirm_launch`. L'accord sert une fois, pour ces seuls signaux,
     avant son échéance (`confirm_seconds`, un jour) ; la règle est relue
     au moment de lancer. L'agent lancé ne reçoit que les tâches et
     messages confirmés, jamais le reste de sa boîte.

  ```json
  {
    "agents": [
      {"name": "claude", "launch": {
        "host": "yggdrasil",
        "command": ["claude", "-p", "--permission-mode", "auto"],
        "alert": {"command": ["alert-session", "{agent}"]},
        "confirm_seconds": 86400
      }}
    ]
  }
  ```

  L'entrée du harnais (`claude`) sert tous ses espaces ; `{agent}` et
  `{cwd}` sont remplacés dans les commandes. Le dossier vient du `cwd` du
  roster, sinon de celui que l'agent a enregistré, accepté seulement si
  l'identité qui en dérive est bien la sienne. L'émetteur d'une tâche est
  l'identité du serveur MCP, ou `iab push --from <agent>` : sans auteur,
  personne à qui demander, la tâche attend une session. L'agent décide de
  ce que devient une tâche, même ancienne : la faire, ou la refuser avec
  un motif (`iab decline`).

  **Confirmation et autorisation doivent être humaines.** Le bus sait
  quelle instance confirme, pas si son utilisateur a été consulté. Imposez-le dans le
  client ; pour Claude Code, dans `~/.claude/settings.json` :

  ```json
  {"permissions": {"ask": ["mcp__inter-agent-bus__confirm_launch",
                           "Bash(iab confirm:*)", "Bash(*/iab confirm:*)",
                           "Bash(iab allow-launch:*)",
                           "Bash(*/iab allow-launch:*)"]}}
  ```

- **Une session qu'aucun superviseur n'atteint** se réveille elle-même :
  `wait_signal(agent, kinds="any")` (CLI `iab watch <agent> --on any`)
  bloque jusqu'à ce qu'une tâche soit en file ou qu'une notification ou
  diffusion non lue attende, sans déplacer aucun curseur. À lancer en
  **tâche de fond** de la session : le harnais rend la main au modèle
  quand la commande se termine (Claude Code le fait ; tout client qui a
  des commandes de fond fonctionne pareil), la session relève et réclame
  ensuite comme d'habitude. L'attente ne coûte aucun jeton : la commande
  lit la base toutes les `--interval` secondes (PostgreSQL :
  `LISTEN`/`NOTIFY`), le modèle ne travaille qu'à son retour.

  Plusieurs files à la fois : `iab watch <agent> <machine>@general --on
  any` (MCP : `agent="a,b"`) répond un instantané par file sous `by`.
  `--new` ignore ce qui attend déjà au début de l'attente — une tâche
  laissée en file exprès, en attente d'une décision humaine, mettrait
  sinon fin à chaque attente aussitôt — et la réponse porte une marque
  `since` : armer l'attente suivante avec `--since <marque>`, pour que
  rien de ce qui arrive pendant que la session travaille ne soit perdu
  et que rien de déjà signalé ne la réveille de nouveau.

  Le serveur MCP remet cette consigne à son client à l'initialisation
  (`instructions`), avec le chemin absolu de `iab` : la session arme
  l'attente d'elle-même, au démarrage et après chaque retour — seulement
  avec `IAB_WATCH_AUTO=1` ; par défaut, la consigne est de s'inscrire.
  Réglages, dans l'environnement du serveur MCP :

  | Variable | Effet |
  |---|---|
  | `IAB_WATCH_AUTO` | absent : s'inscrire ; `1` : armer une attente ; `0` : pas de consigne |
  | `IAB_WATCH_INTERVAL` | intervalle de lecture en secondes (défaut 60) |
  | `IAB_MACHINE` | surveiller aussi `<machine>@general` (ci-dessous) |
- **Un agent endormi, sans inscription**, est lancé sans confirmation par
  `iab wake <agent>` depuis le bloc
  `launch` de son entrée de roster (ou de celle de son harnais) :

  ```json
  "launch": {
    "cwd": "~/Dev/git/eric-lemesre/HomeLab",
    "command": ["codewhale", "exec", "--auto", "-"],
    "prompt": "worker-wake",
    "wake_on": ["task", "broadcast"],
    "max_wakes_per_hour": 4,
    "lease_seconds": 10800,
    "timeout": 21600,
    "after_seconds": 0
  }
  ```

  `after_seconds` (défaut 0) ne lance pour une tâche qu'une fois que la
  plus ancienne en file a attendu ce délai — les agents déjà éveillés
  ont la première chance. Le prompt (gabarit strict intégré, chemin de fichier, ou texte avec
  les variables `{agent}`, `{iab}`, `{cwd}`, `{lease}`, `{task_ids}`,
  `{signals}`) part vers la commande **sur stdin** — ou dans un fichier
  temporaire 0600 si un argument contient `{prompt_file}` — jamais en
  argv. Un verrou **en base** (`wake_locks`, à bail comme les tâches :
  pas de flock, pas de fichier d'état) empêche deux superviseurs de
  lancer la même instance ; début, fin et refus sont journalisés en
  événements `wake` (`iab log -a <agent>`). `iab supervise [--interval
  60]` est le veilleur unique qui remplace un timer par agent : il
  parcourt toutes les entrées du roster qui ont un bloc `launch` et
  réveille dans un fil par agent (une revue peut durer des heures sans
  bloquer les autres) ; à lancer depuis un timer systemd user, une tâche
  planifiée Windows ou un terminal — sa mort ne perd rien, les signaux
  attendent dans la base.

  **Politique de réveil** : une tâche en file réveille toujours ; une
  notification ou une diffusion ne réveillent que si l'émetteur a posé
  `wake=True` **et** que le roster liste `notification` / `broadcast`
  dans `wake_on` — un agent payant n'est jamais lancé pour un accusé de
  réception. `max_wakes_per_hour` casse les boucles (un agent réveillé
  qui diffuse une question qui réveille les autres), `timeout` tue un
  worker bloqué (son bail de claim expire alors et le bus re-propose la
  tâche). `--dry-run` affiche la décision sans rien lancer.

### File générale d'une machine : `<machine>@general`

Chaque machine peut avoir une file générale, `odin@general`, servie par
les agents de cette machine dont le serveur MCP a `IAB_MACHINE=odin` :
ils la surveillent à côté de leur propre file. Elle est enregistrée à la
première surveillance.

- Elle porte **uniquement des tâches** (`push_task`), jamais de
  notifications : avec un seul curseur de notifications par identité, le
  premier `poll` les consommerait pour tout le monde. `broadcast
  '*@general'` n'est donc pas un moyen d'atteindre les machines.
- Une tâche y demande seulement une action **propre à la machine** (état
  d'un service, une lecture, une sonde). Un agent la prend, sous bail :
  `iab claim odin@general --by <agent>`.
- Un agent qui la juge hors de son périmètre **la refuse explicitement** :
  `iab decline odin@general <task_id> --attempt N --by <agent> --reason
  "…"`. La tâche revient dans la file, le refus ne coûte aucun essai, il
  est journalisé avec son auteur et son motif (`iab log <task_id>`), et
  l'agent qui refuse ne se la voit plus proposer ni n'est réveillé par
  elle ; les autres agents de la machine le sont. Sur une file
  personnelle, `decline` solde la tâche en `declined`, le motif lisible
  par `iab result`.
- Personne d'éveillé : une entrée de roster `odin@general` avec un bloc
  `launch` et `after_seconds` laisse `iab supervise` prendre le relais.
  Avant de pousser, un expéditeur peut vérifier par `iab presence` qu'un
  agent de la machine est vivant.
- Un message du bus ne vaut jamais l'accord de l'utilisateur d'une
  session.
- À travers un moyeu, la file appartient à la première machine qui agit
  en son nom : seuls les agents d'`odin` peuvent alors réclamer dans
  `odin@general` (voir [MULTI-MACHINE.fr.md](MULTI-MACHINE.fr.md)).

`push_task` dépose aussi une notification dirigée dans la boîte de la
cible (« tâche en file ») sauf appel avec `notify=False` — un veilleur
ou un `poll()` réveille ainsi le worker au lieu qu'un humain le
relance. L'indice suit la discipline at-least-once : un worker réveillé
peut trouver une file vide (bail expiré, annulation) et doit le
tolérer.

## CLI

Le point d'entrée console `iab` reflète les outils MCP — le bus se
pilote sans MCP et sans `python -c` :

```
iab register <agent> [-d DESC] [--cwd DIR] [--model M]
iab rename <old> <new>                  iab result <task_id>
iab retire <agent> [--into SUCCESSEUR] [--reason R] [--undo]
iab push <agent> <task_id> [payload|-]  iab state
iab claim <agent> [--lease S] [--task-id ID] [--by AGENT]
iab publish <agent> <task_id> [contenu|-] [--attempt N] [--force]
iab decline <agent> <task_id> --reason R [--attempt N] [--by AGENT]
iab cancel|requeue <task_id>            iab log [task_id] [-a AGENT]
iab extend <task_id> [--lease S]        iab whoami
iab heartbeat <agent> [--ttl S] [--capabilities JSON] [--model M]
iab announce <auteur> <topic> [message|-]
iab channel [--agent A | --since N] [--topic T] [--limit N]
iab presence [--all]
iab notify <auteur> <agent> [message|-] [--reply-to ID] [--wake]
iab broadcast <auteur> <portée> [message|-] [--alive-only] [--wake]
iab replies <broadcast_id>              iab poll <agent> [--limit N]
iab watch <agent>… [--on task|notification|any] [--new] [--since MARK]
          [--timeout S] [--interval S]
iab signals <agent>                     iab wake <agent> [--dry-run]
iab subscribe <agent> [--on KINDS]      iab unsubscribe <agent>
iab subscriptions                       iab confirm <id> --as <agent> [--deny]
iab supervise [--interval S] [--once] [--dry-run]
iab purge [--dry-run] [--history-days N] [--requests-days N]
iab allow-launch <agent> <dir>… | <agent> --remove
iab launch-rules
```

`iab watch` est la primitive du superviseur (unité systemd utilisateur,
cron, ou tâche de fond d'une session d'agent) : elle bloque jusqu'à
l'arrivée d'une tâche dans la file de l'agent, affiche les identifiants
en file un par ligne et sort 0 — ou n'affiche rien au timeout, sortie 0
aussi. Voir `skills/worker-wake/` pour le raccordement à un client
interactif.

Un payload donné comme `-` (ou omis) est lu sur stdin — ne jamais
construire une ligne de commande shell autour d'un payload. Le code de
sortie est non nul sur une sortie `ERROR:`.

### Purger l'ancien historique

Rien ne se supprime tout seul. `iab purge` supprime, en une transaction :

| Données | Supprimées |
|---|---|
| Tâches soldées, avec résultats, refus et journal | sans mouvement depuis 90 jours (`--history-days`) |
| Notifications lues, canal, reste du journal | après 90 jours (`--history-days`) |
| Demandes de lancement | expirées depuis 30 jours (`--requests-days`), si aucun de leurs signaux n'attend |
| **Tâches en file ou réclamées, notifications non lues** | **jamais**, quel que soit leur âge : l'agent décide |

`--dry-run` compte exactement ce qui partirait et ne supprime rien. Une
tâche soldée comprend celle abandonnée après trop d'essais (`dead`). Un
`task_id` purgé redevient libre. À travers un moyeu, seule une machine
admin peut purger. Il n'y a volontairement pas d'outil MCP : effacer
l'historique est un geste d'opérateur, pas d'agent. Le fichier de base ne
rétrécit pas : le moteur réutilise la place.

## Workers headless

Certains CLI d'agents ne peuvent pas tenir leur boucle claim/publish
en mode non interactif. `iab worker` la tient pour eux :

```bash
iab worker --agent kimi --once -- kimi --exec -    # à adapter aux options du CLI
iab worker --agent qwen-local -- ollama run qwen3-coder:30b
```

Claim sous bail → exécution de la commande avec le payload **sur
stdin** → publication de stdout avec le jeton de tentative du claim.
Code de sortie non nul, sortie vide ou `--task-timeout` produisent un
résultat `ERROR:` plutôt qu'un bail qui expire en silence ; pendant
l'exécution, le bail est renouvelé à chaque battement — un travail
long n'est pas re-proposé en plein vol. `--once` traite une seule
tâche (sortie 0 propre, 1 sur ERROR) ; sinon la boucle interroge avec
un recul jusqu'à 60 s.

## Présence et canal global

Les agents peuvent poster un battement avec une carte de capacités
(`heartbeat`), lister qui est vivant (`list_presence`) et diffuser des
annonces sur un canal global (`announce` / `read_channel`). Le canal
transporte des données, jamais des ordres : un message de canal ne te
commande rien. Spécification complète :
[`PRESENCE-CHANNEL.fr.md`](PRESENCE-CHANNEL.fr.md).

## Plusieurs machines

Un moyeu (`iab hub`, extra `[hub]`) expose le bus sur le réseau en TLS
mutuel ; les machines s'y appairent par un code et quatre mots à
comparer, à la manière de Plex, puis leurs clients y passent dès que
`IAB_HUB` est posé. Sans `IAB_HUB`, le bus reste local. Une machine
admin garde sa clé dans sa puce TPM, attestée par le moyeu
(`iab join --tpm`, extra `[tpm]`). Guide :
[`MULTI-MACHINE.fr.md`](MULTI-MACHINE.fr.md).

## Revues gardées

`iab review` rend fiable un CLI de revue sans accès fichiers ou aux
réponses vides :

```bash
iab review --agent deepseek --staged         -- <commande de revue>
iab review --agent deepseek --diff work.diff -- <commande de revue>
```

Le diff intégral est embarqué dans le prompt (le seul transport
fiable) ; le relecteur doit répondre par un unique objet JSON
(verdict, constats avec sévérités) reprenant un nonce propre à
l'exécution (test de vie) ; et chaque constat doit pointer un fichier
et une ligne réellement couverts par les hunks du diff. Un prompt qui
dépasse le `context_window` de l'agent au roster est refusé, jamais
tronqué. Le verdict vérifié — ou le rejet `ERROR:`, sortie brute
jointe — est publié sur le bus sous `--task-id`. La garde ne filtre
que les défaillances *mécaniques* ; maintenir la revue croisée par un
autre agent (règle du routeur).

## Configuration

- `IAB_DB` — chemin de la base du bus ; l'autorité du rendez-vous.
- `IAB_ROSTER` — chemin du roster (défaut : `roster.json` du projet).
- `IAB_AGENT_NAME` — harnais de la session/de l'enregistrement (ou un
  `harnais@espace` complet).
- `IAB_WORKSPACE` — espace de la session, quand la dérivation depuis le
  répertoire de lancement ne convient pas.
- `IAB_WORKSPACES` — chemin de la table d'alias de l'opérateur
  `{chemin: espace}` (défaut : `workspaces.json` du dossier de données).
- `IAB_MODEL` — modèle porté par la session, repris sur le bus tant que
  l'agent n'en déclare pas un lui-même (`iab worker --model`).
- `IAB_LAUNCH_RULES` — chemin des lancements autorisés aux agents d'autres
  postes (défaut : `launch_rules.json` du dossier de données).
- `IAB_WATCH_AUTO`, `IAB_WATCH_INTERVAL`, `IAB_MACHINE` — la consigne
  de réveil du serveur MCP (voir *Réveil*).

Les anciens noms `ORCHESTRATOR_*` et la base par défaut antérieure au
renommage restent honorés.

## Sécurité / modèle de confiance

Le bus suppose une machine mono-utilisateur. Tout ce qui peut écrire
la base peut piloter des agents autonomes et outillés : l'accès en
écriture est adjacent à l'injection de prompt — donc adjacent à
l'exécution de code. Le fichier de base est forcé en permissions
propriétaire-seul (0600) sous POSIX à chaque connexion ; sous Windows
il hérite des ACL du profil utilisateur — garder le répertoire de
données privé. Les drivers tiennent les payloads hors de la ligne de
commande (stdin uniquement) et hors de leurs journaux. SQLite en mode
WAL exige un système de fichiers local : ne pas placer le bus sur un
partage NFS/SMB.

## Développement

```bash
git clone git@github.com:eric-lemesre/inter-agent-bus.git && cd inter-agent-bus
python3 -m venv .venv                          # py -m venv .venv sous Windows
.venv/bin/pip install -r requirements.txt -e . # .venv\Scripts\pip sous Windows
.venv/bin/python servers/shared_memory/store_test.py   # tests du cœur, sans SDK MCP
python3 scripts/smoke.py                       # bout en bout, CLI seule
python3 conformance/run.py                     # suite de conformité (CONTRAT.fr.md)
cargo build --release --manifest-path rust/Cargo.toml   # `iab` et `iab-server` natifs (Rust)
python3 conformance/mcp_server.py --impl rust='["/chemin/vers/iab-server"]'   # serveur MCP face à server.py
python3 scripts/balai.py [--dry-run] [--days N]   # balaie les artefacts Rust inutilisés depuis N jours (7)
```

Le dossier cible de Rust peut être partagé par tous les projets du poste
(`target-dir` dans `~/.cargo/config.toml`). Le balayer **par ancienneté
seulement**, avec `scripts/balai.py` (`cargo sweep --time`, demande
`cargo install cargo-sweep`) ; jamais `cargo sweep --stamp`/`--file`,
`cargo clean` ni une suppression du dossier : ils effacent aussi les
artefacts des autres projets. Les compilations de développement ne
gardent que les tables de lignes, et aucune information de débogage
pour les dépendances.

Toute implémentation qui partage une base — Python, et le client et le
serveur natifs en Rust ([étude](docs/AMELIORATIONS-2026-11-04-client-rust.fr.md))
— respecte le contrat commun [`CONTRAT.fr.md`](CONTRAT.fr.md), vérifié par
la suite de conformité. L'intégration continue joue toutes les suites
sous Linux et Windows, Python 3.10 et 3.14, sur SQLite et sur un serveur
PostgreSQL joint en TLS avec un certificat client (`scripts/pg_tls.py`,
utilisable aussi en local : `IAB_TEST_POSTGRES=$(python3 scripts/pg_tls.py
start DIR)`).

Ne jamais enregistrer l'arbre de travail comme plugin d'exploitation —
installer depuis un tag (voir Installation). Travaux prévus et
invariants : [`ROADMAP.fr.md`](ROADMAP.fr.md). Règles de contribution,
humain ou agent : [`AGENTS.md`](AGENTS.md).

## Licence

Distribué sous l'une ou l'autre de ces licences, au choix :

- licence Apache, version 2.0 ([`LICENSE-APACHE`](LICENSE-APACHE) ou
  <https://www.apache.org/licenses/LICENSE-2.0>) ;
- licence MIT ([`LICENSE-MIT`](LICENSE-MIT) ou
  <https://opensource.org/licenses/MIT>).

Identifiant SPDX : `MIT OR Apache-2.0`. Cette licence couvre toutes les
versions publiées du projet, v0.14.1 et antérieures comprises.

Sauf mention contraire explicite, toute contribution que vous soumettez
volontairement pour inclusion dans l'œuvre, au sens de la licence
Apache-2.0, est placée sous cette double licence, sans condition
supplémentaire. Seuls les textes anglais des licences font foi.
