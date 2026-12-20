---
name: lancer-lot
description: Lance et suit un lot `agent-runner` depuis une session d'agent en consommant le minimum de tokens dans le contexte de la session — choix du runner selon les fenêtres d'usage, `--dry-run`, exécution en arrière-plan, lecture bornée des journaux, puis passage à `triage-failed` ou `review-batch`. À utiliser quand l'utilisateur demande de lancer, relancer ou suivre `agent-runner run`.
---

# lancer-lot : exécuter et suivre un lot à moindre coût

Les agents lancés par `agent-runner` consomment le quota de leur propre runner, pas le contexte de la session. Ce qui coûte à la session, c'est ce qu'elle lit : la sortie de `run` est compacte (3 à 5 lignes par fiche), mais un journal `.agent-tasks/logs/<id>.try*.log` dépasse couramment 500 Ko (transcription complète de l'agent). Tout le skill tient à cette asymétrie.

## Étape 1 — Choisir le routage sans lire les fiches en entier

1. `agent-runner models 2>&1 | grep -i 'fenêtre'` : une ligne par runner (session 5 h, semaine 7 j, ou mois pour `vibe`).
2. Si un runner dépasse ~75 % sur l'une des fenêtres, ajoute `--avoid-runner <runner>` au lancement plutôt que de modifier les fiches. Modifier `prefer_runner` dans les fiches ne se justifie que si l'utilisateur le demande ou si la contrainte vaut pour plusieurs lancements.
3. Pour inspecter le routage des fiches, lis seulement leur frontmatter : `grep -H -E '^(batch|level|runner|prefer_runner|fallback_runner):' .agent-tasks/todo/*.md`.

## Étape 2 — Vérifier le plan

`agent-runner run --batch <lot> --dry-run 2>&1 | tail -40`

- Ne lance jamais `run` sans `--batch` quand plusieurs lots sont en file : un lot qui dépend d'une étape manuelle (mesure, décision, merge) partirait trop tôt.
- `base_branch '<branche>' introuvable` sur un lot dont la base est produite par un lot précédent est attendu : lance d'abord le lot amont.

## Étape 3 — Lancer en arrière-plan, sortie redirigée

```bash
agent-runner run --batch <lot> > .agent-tasks/logs/run-<lot>.out 2>&1
```

- Lance la commande en arrière-plan (exécution détachée de l'outil shell) : un lot dépasse le délai d'une commande au premier plan.
- Ne sonde pas l'avancement pendant l'exécution : attends la notification de fin. Si l'utilisateur demande où en est le lot, un seul `agent-runner status` suffit.
- Alternative la moins coûteuse : proposer à l'utilisateur de lancer la commande dans un terminal séparé (pas via `! …`, qui verse la sortie dans la conversation), puis de revenir pour le tri.

## Étape 4 — Lire le résultat, et rien de plus

1. `agent-runner status`
2. `tail -20 .agent-tasks/logs/run-<lot>.out`

Si tout est terminé sans échec, arrête-toi là.

## Règles de lecture des journaux

| Fichier | Lecture autorisée |
| :--- | :--- |
| `<id>.try*.verify.log` | `tail -50` |
| `<id>.try*.log` (statut `error`, `timeout`, `max_turns`, `dirty`, `no_commit`) | `tail -80`, ou `grep -n -m 20 '<motif>'` |
| `agent-runner logs <id>` | jamais sans `--no-pager` et `\| tail -80` |
| `agent-runner report` | `\| tail -30` |

- Ne lis jamais un `.log` en entier (`cat`, outil de lecture de fichier sans `limit`).
- Ne lance pas de `grep -r` qui traverse `.agent-tasks/logs/` : exclus le dossier (`--exclude-dir=.agent-tasks`) ou cible un fichier précis.
- Si une sortie dépasse ce que tu comptais lire, ne la relis pas : refais la commande plus étroite.

## Étape 5 — Suite

- Fiches dans `failed/`, ou fiche laissée dans `todo/` avec un état partiel : skill `triage-failed`.
- Lot terminé avec `merge_strategy: none` : skill `review-batch` avant `agent-runner merge`.
- Restitue en quelques lignes : fiches terminées / en échec, escalades, runner réellement utilisé, prochaine commande.
