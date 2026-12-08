# Inspection et découpage de fichiers

Pour repérer des symboles ou modifier/déplacer des blocs de lignes, privilégie ces outils locaux (`~/.local/bin/`) plutôt que `rg`, une lecture complète, un script Python ou une réécriture manuelle :

- **Repérer la structure et les bornes exactes** avant de lire un fichier long (> 150 lignes) ou inconnu :
  `file-outline <fichier> [--max-depth N]`
- **Déplacer / extraire un bloc de lignes** d'un fichier vers un autre (sans le relire ni le régénérer) :
  `move-lines [--after N] <src> <début> <fin> <dst>`
  - Bornes 1-indexées incluses ; les lignes sont retirées atomiquement de `<src>`.
  - `<dst>` est créé s'il n'existe pas ; sans `--after`, le bloc est ajouté à la fin (`--after 0` = tout en haut).
- **Remplacer chirurgicalement une plage de lignes** (via fichier ou `stdin` avec `-`) :
  `replace-block [--expected-lines N] [--anchor TEXT] <fichier> <début> <fin> -`
  - Écriture atomique ; échoue sans modifier le fichier si `--expected-lines` ou `--anchor` ne correspond pas.
