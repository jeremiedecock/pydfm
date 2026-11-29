---
name: session-review
description: Critical self-review of all changes made during the current session (UX/UI, code quality, KISS, extensibility, duplication). Manual invocation only, via /session-review.
disable-model-invocation: true
---

Relis attentivement l'ensemble des modifications apportées au cours de cette
session et fais-en une revue critique, comme tu le ferais pour une revue de
code externe.

## Périmètre de la revue

Ne te fie pas à ta mémoire de la conversation : reconstitue le périmètre
exact des changements avec git, puis relis réellement le code concerné.

- Le périmètre est constitué **uniquement des modifications stagées** :
  utilise `git status` et `git diff --staged` pour les lister, puis lis les
  fichiers modifiés.
- Ignore les modifications non stagées et les fichiers non suivis : mon
  espace de travail contient parfois des modifications non pertinentes.

## Critères à évaluer

Pour chaque point ci-dessous, indique explicitement ton verdict
(bon / à améliorer) et justifie brièvement :

- **UX/UI** : le comportement est-il intuitif, cohérent avec les standards
  habituels et sans effet de bord surprenant pour l'utilisateur ?
- **Qualité de code / ingénierie logicielle** : le code respecte-t-il les
  conventions et bonnes pratiques du projet (nommage, structure, gestion
  d'erreurs, typage, etc.) ?
- **Simplicité (KISS)** : le code est-il aussi simple que possible compte
  tenu du besoin, sans complexité inutile, sur-ingénierie ou abstraction
  prématurée ?
- **Évolutivité** : ce code limite-t-il ou complique-t-il des évolutions
  futures raisonnablement prévisibles ?
- **Duplication / factorisation** : y a-t-il de la logique dupliquée entre
  les différentes fonctionnalités ajoutées qui mériterait d'être factorisée ?

## Format de sortie

Présente le résultat avec une section par critère : verdict (**bon** /
**à améliorer**) en tête, justification en 2 à 3 phrases, puis, le cas
échéant, la liste des problèmes concrets avec référence `fichier:ligne`.

## Règles de conduite

Je n'ai aucun a priori sur le résultat de cette revue : je veux uniquement
m'assurer que ces points ont bien été vérifiés. Si, après analyse, tu juges
que le code est déjà satisfaisant sur un point donné, ne le modifie pas et
dis-le explicitement plutôt que de changer du code qui fonctionne bien pour
le principe de changer quelque chose.

Si tu identifies un ou plusieurs points à améliorer, propose les
modifications correspondantes, mais n'en applique aucune sans ma validation.
