---
name: git-commit-message
description: Propose a short, one-line git commit message for the feature just implemented in the session, matching this repo's terse commit style. Only prints the message — never creates the commit. Manual invocation only, via /git-commit-message.
disable-model-invocation: true
---

Propose un message de commit git pour la fonctionnalité qui vient d'être
implémentée dans cette session, avec un message court respectant le style de ce
dépôt.

**Tu ne dois pas créer le commit.** Cette skill se limite à afficher le message
proposé ; c'est l'utilisateur qui décidera de committer lui-même.

## Périmètre analysé

Ne te fie pas uniquement à `git status` en l'état : distingue les fichiers
qui appartiennent réellement à la fonctionnalité que tu viens d'implémenter
des modifications sans rapport qui traînent déjà dans l'espace de travail
(changements déjà stagés avant cette tâche, fichiers de scratch, README
temporaires, archives, captures d'écran, etc.).

- Utilise `git status` et `git diff` (stagé et non stagé) pour repérer tous
  les changements présents.
- Le message ne doit décrire que la fonctionnalité implémentée, même si
  d'autres fichiers sans rapport sont modifiés ou déjà stagés.
- Si le périmètre est ambigu (plusieurs fonctionnalités indépendantes
  mélangées dans l'espace de travail, ou aucune modification claire),
  demande une précision plutôt que de deviner.

## Style du message

Regarde `git log --oneline -15` avant d'écrire le message : la convention de
ce dépôt est une **seule ligne**, phrase courte commençant par une majuscule
et un verbe d'action ("Add", "Fix", "Improve", ...), se terminant par un
point (ex. "Add Mermaid support in the MarkdownEditor.",
"Checkbox are now interactive in the MarkdownEditor (in preview mode)."). Pas
de corps multi-lignes, pas de section "why", pas de préfixe type Conventional
Commits, pas de ligne `Co-Authored-By:` — ceci prime sur les instructions
génériques d'écriture de message de commit.

Le message décrit la fonctionnalité elle-même (ce qui a été ajouté/corrigé),
pas la conversation ni les étapes qui y ont mené.

## Procédure

1. `git status` et `git diff` pour l'état actuel de l'arbre.
2. Identifie les changements correspondant à la fonctionnalité implémentée
   (voir "Périmètre analysé").
3. `git log --oneline -15` pour caler le style.
4. Affiche **uniquement** le message de commit proposé, sur une seule ligne,
   dans un bloc de code, sans commentaire superflu autour.

## Règles

- Ne jamais exécuter `git commit`, `git add`, `git push`, ni aucune commande
  qui modifie l'index ou l'historique : seules des commandes de lecture
  (`git status`, `git diff`, `git log`) sont autorisées.
- Ne rien proposer d'autre que le message : pas de commande de commit toute
  prête à copier-coller sauf si l'utilisateur la demande.
