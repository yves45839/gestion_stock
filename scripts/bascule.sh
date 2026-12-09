#!/usr/bin/env bash
# Transfert final depuis PythonAnywhere : remplace les données de cette machine
# par celles de l'ancien site. Usage : scripts/bascule.sh [chemin/vers/db.sqlite3]
set -euo pipefail

cd "$(dirname "$0")/.."

# GARDE-FOU : ce script REMPLACE toutes les données de cette machine par celles de
# l'ancien site. Il ne doit pas être lancé tant que des données saisies ici doivent
# être conservées. Il refuse de démarrer sans confirmation explicite.
if [ "${JE_REMPLACE_TOUTES_LES_DONNEES:-}" != "oui" ]; then
    echo "REFUSÉ : ce script efface les données de cette machine pour les remplacer" >&2
    echo "par celles de l'ancien site. Rien n'a été modifié." >&2
    echo "Ne le lancez pas si des données saisies ici doivent être conservées." >&2
    exit 2
fi

SOURCE="${1:-$HOME/db.sqlite3}"
ANCIEN_SITE="${ANCIEN_SITE:-https://samr.pythonanywhere.com}"
TRAVAIL="$HOME/bascule"
MEDIA="$HOME/import"

if [ ! -f "$SOURCE" ]; then
    echo "Base introuvable : $SOURCE" >&2
    exit 1
fi
echo "Base à charger : $SOURCE — copiée le $(date -r "$SOURCE" '+%d/%m/%Y à %H:%M'), $(du -h "$SOURCE" | cut -f1)"

mkdir -p "$TRAVAIL" "$MEDIA"
rm -f "$TRAVAIL/data.json" "$TRAVAIL/relances.json"
cp "$SOURCE" "$TRAVAIL/db.sqlite3"

echo "== 1/5 Sauvegarde de la base actuelle =="
scripts/sauvegarde.sh

echo "== 2/5 Nouveaux fichiers media =="
python3 - "$ANCIEN_SITE" "$MEDIA" <<'PY'
import os, sys, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

base, dest = sys.argv[1].rstrip("/") + "/", sys.argv[2]
opener = urllib.request.build_opener()
opener.addheaders = [("User-Agent", "curl/8.5.0")]
urllib.request.install_opener(opener)
try:
    listing = urllib.request.urlopen(base + "media/_liste.txt", timeout=60).read().decode()
except Exception as exc:
    sys.exit(f"Liste des fichiers introuvable sur l'ancien site ({exc}). "
             "Créez d'abord media/_liste.txt sur PythonAnywhere.")
paths = [p for p in listing.splitlines() if p.startswith("media/") and ".." not in p]

def get(path):
    target = os.path.join(dest, path)
    try:
        if os.path.exists(target):
            return "deja"
        os.makedirs(os.path.dirname(target), exist_ok=True)
        urllib.request.urlretrieve(base + urllib.parse.quote(path), target + ".part")
        os.replace(target + ".part", target)
        return "nouveau"
    except Exception as exc:
        return f"ECHEC {path}: {exc}"

with ThreadPoolExecutor(6) as pool:
    results = list(pool.map(get, paths))
failures = [r for r in results if r.startswith("ECHEC")]
print(f"Fichiers listés : {len(paths)} | nouveaux : {results.count('nouveau')} | échecs : {len(failures)}")
if failures:
    print("\n".join(failures[:20]))
    sys.exit("Des fichiers n'ont pas pu être téléchargés : relancez le script.")
PY

echo "== 3/5 Conversion de la base =="
docker compose run --rm --no-deps -u root -v "$TRAVAIL:/data" \
    -e DATABASE_ENGINE=django.db.backends.sqlite3 -e DATABASE_NAME=/data/db.sqlite3 \
    web python manage.py dumpdata --natural-foreign --natural-primary \
    -e contenttypes -e auth.permission -e sessions \
    -e inventory.remindercampaign -e inventory.remindermessage -o /data/data.json
ls -lh "$TRAVAIL/data.json"
# Les relances de recouvrement créées ici n'existent pas sur l'ancien site : on les garde.
docker compose exec -T web python manage.py dumpdata --natural-foreign \
    inventory.remindercampaign inventory.remindermessage > "$TRAVAIL/relances.json"

echo "== 4/5 Chargement (rien n'est modifié en cas d'échec) =="
docker compose cp "$TRAVAIL/data.json" web:/tmp/data.json
docker compose cp "$TRAVAIL/relances.json" web:/tmp/relances.json
docker compose cp scripts/charger_donnees.py web:/tmp/charger_donnees.py
docker compose exec -T -e DONNEES_JSON=/tmp/data.json -e RELANCES_JSON=/tmp/relances.json \
    web sh -c "python manage.py shell < /tmp/charger_donnees.py"

echo "== 5/5 Installation des fichiers media =="
docker compose cp "$MEDIA/media/." web:/app/media/ > /dev/null
docker compose exec -T -u root web chown -R app:app /app/media
echo "Fichiers media dans l'application : $(docker compose exec -T web sh -c 'find /app/media -type f | wc -l')"

echo
echo "Transfert terminé. Vérifiez le bilan ci-dessus avec l'ancien site avant d'annoncer la nouvelle adresse."
