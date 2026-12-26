# Mettre le panneau en service, et revenir en arrière

Rien de ceci n'a été exécuté sur la vraie radio. À lancer dans PowerShell, une étape à la fois.

**À savoir avant**
- Au 2026-12-26, le bot ne tourne pas et la tâche `RadioCreepBot` n'existe plus sur le PC (dernière ligne du log : 2026-12-18, 21:36). L'étape 4 la recrée.
- Le dossier principal contient deux fichiers pas encore enregistrés dans git : `bot\voice.py` (modifié) et `bot\session_volume.py` (nouveau). Ils remettent le volume du bot à 100 dans le mélangeur Windows. Cette branche ne touche ni l'un ni l'autre : ils restent en place, et l'étape 1 en garde une copie.
- Aucun paquet Python à installer.
- En démarrant, le bot reprend sa diffusion dans le salon mémorisé. Si RADIO CREEP diffuse déjà par Chrome dans ce salon, le son sera doublé : coupe l'un des deux.

## Mise en service

```powershell
cd C:\Users\victo\GitHub\vbarbanneau\radio-creep-bot

# 1. Copie de sécurité (fichiers non enregistrés + état du bot)
$s = "$HOME\GitHub\radio-creep-bot-sauvegarde"
New-Item -ItemType Directory -Force $s
Copy-Item bot\voice.py, bot\session_volume.py, data\state.json $s

# 2. Arrêter le bot s'il tourne
.\scripts\bot.ps1 stop

# 3. Prendre la nouvelle version
git status --short        # attendu : « M bot/voice.py » et « ?? bot/session_volume.py », rien d'autre
git merge --ff-only t3/radio-control-panel-ui
git status --short        # attendu : exactement les deux mêmes lignes
.\scripts\bot.ps1 test    # attendu : OK

# 4. Recréer la tâche et démarrer
.\scripts\bot.ps1 install
.\scripts\bot.ps1 start
.\scripts\bot.ps1 logs    # attendu : « panneau de contrôle : http://127.0.0.1:8790/ »

# 5. Ouvrir le panneau
.\scripts\bot.ps1 panel
.\scripts\bot.ps1 raccourci   # facultatif : icône sur le Bureau
```

Si PowerShell refuse le script : `powershell -ExecutionPolicy Bypass -File scripts\bot.ps1 …`.

## À essayer sur la vraie radio

Dans cet ordre, du plus discret au plus audible :
1. le morceau en cours, la pochette et les trois voyants ;
2. **Lire** le volume, puis le remettre à la même valeur ;
3. une recherche avec **Tout Apple Music** ;
4. l'ajout d'un morceau, puis **Retirer** ;
5. l'étoile sur un morceau que tu aimes ;
6. pause et lecture, morceau suivant ;
7. une playlist, puis la station.

## Retour en arrière

**Le panneau seul pose problème** : `PANEL=false` dans `.env`, puis `.\scripts\bot.ps1 restart`.

**Revenir à la version d'avant** :

```powershell
cd C:\Users\victo\GitHub\vbarbanneau\radio-creep-bot
.\scripts\bot.ps1 stop
git reset --keep 90097bb  # garde les deux fichiers non enregistrés ; refuse plutôt que d'en écraser un
git status --short        # attendu : les deux mêmes lignes qu'au départ
.\scripts\bot.ps1 start
```

`data\state.json` reste valable dans les deux sens : l'ancienne version ignore l'historique ajouté. La tâche planifiée convient aux deux versions. L'ancienne version n'a pas la correction du pilotage d'Apple Music : demandes, playlists et volume y échoueront si l'environnement Python est encore dans l'état du 2026-11-26.
