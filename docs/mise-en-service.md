# Mettre l'interrupteur en service, et revenir en arrière

Le panneau est en service depuis le 2026-12-26. Cette page ajoute l'interrupteur « Bot activé / Bot désactivé ». À lancer dans PowerShell, une étape à la fois.

**À savoir avant**
- La radio est coupée sur Discord pendant les étapes 2 à 4. De la connexion à la diffusion, le log montre 4 à 5 s, sur cinq démarrages. L'arrêt et la relance s'y ajoutent et n'ont pas été mesurés : compte une dizaine de secondes si tu colles les trois étapes d'un coup.
- Apple Music n'est pas touché : la musique continue sur le PC.
- Le dossier principal contient deux fichiers pas encore enregistrés dans git : `bot\voice.py` (modifié) et `bot\session_volume.py` (nouveau). La branche ne touche ni l'un ni l'autre : git fusionne sans les déplacer.
- Aucun paquet Python à installer. Aucun changement dans `.env`, dans la tâche planifiée ni dans l'icône du Bureau.
- Au premier démarrage, le bot est activé, comme avant.

## Mise en service

```powershell
cd C:\Users\victo\GitHub\vbarbanneau\radio-creep-bot

# 1. Copie de sécurité (fichiers non enregistrés + état du bot). La radio joue encore.
$s = "$HOME\GitHub\radio-creep-bot-sauvegarde-interrupteur"
New-Item -ItemType Directory -Force $s
Copy-Item bot\voice.py, bot\session_volume.py, data\state.json $s
git status --short        # attendu : « M bot/voice.py » et « ?? bot/session_volume.py », rien d'autre
git log --oneline -1      # attendu : 09dc8ca

# 2 à 4. Arrêter, prendre la nouvelle version, démarrer
.\scripts\bot.ps1 stop
git merge --ff-only t3/radio-control-panel-ui
.\scripts\bot.ps1 start

# 5. Vérifier
git status --short        # attendu : exactement les deux mêmes lignes
.\scripts\bot.ps1 logs    # attendu : « panneau de contrôle : http://127.0.0.1:8790/ », puis « diffusion : … → 🎶 -radio »
```

Si la fusion refuse, rien n'a changé : relance avec `.\scripts\bot.ps1 start` et cherche la cause ensuite.

Si PowerShell refuse le script : `powershell -ExecutionPolicy Bypass -File scripts\bot.ps1 …`.

## À essayer sur la vraie radio

De préférence quand personne n'écoute :
1. ouvrir le panneau : l'interrupteur dit « Bot activé » et les trois voyants sont verts ;
2. le couper : le bot quitte `-radio` et passe hors ligne dans Discord, Apple Music continue ;
3. pause et lecture depuis le panneau, bot désactivé ;
4. le remettre : il revient dans `-radio`, le son est bon, une seule aide est épinglée, le morceau en cours n'est pas annoncé deux fois ;
5. avec quelqu'un dans le salon : la confirmation donne le bon nombre ;
6. le couper, puis `.\scripts\bot.ps1 restart` : le panneau s'ouvre et le bot reste désactivé. Le remettre ;
7. `.\scripts\bot.ps1 stop`, puis l'icône du Bureau : elle démarre le programme et ouvre le panneau.

## Retour en arrière

L'ancienne version ne connaît pas l'interrupteur : elle démarre toujours en ligne, même si le bot était désactivé.

```powershell
cd C:\Users\victo\GitHub\vbarbanneau\radio-creep-bot
.\scripts\bot.ps1 stop
git reset --keep 09dc8ca  # garde tes deux fichiers ; refuse plutôt que d'écraser quelque chose
git status --short        # attendu : les deux mêmes lignes qu'au départ
.\scripts\bot.ps1 start
```

`data\state.json` reste valable dans les deux sens.

**Le panneau seul pose problème** : `PANEL=false` dans `.env`, puis `.\scripts\bot.ps1 restart`. Le bot est alors toujours activé.

**Revenir avant le panneau** (version du 2026-12-18, `90097bb`) : cette version-là a un `voice.py` différent. Mets d'abord tes lignes de côté avec `git diff --output="$s\voice.patch" bot/voice.py` puis `git checkout -- bot/voice.py`, fais `git reset --keep 90097bb`, et repose-les avec `git apply "$s\voice.patch"`.

**Si la tâche `RadioCreepBot` a disparu** : `.\scripts\bot.ps1 install`, puis `start`.
