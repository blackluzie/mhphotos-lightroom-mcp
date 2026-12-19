#!/bin/sh
# Update this checkout to the latest main and rebuild the service and the Lightroom plug-in.
# Usage: scripts/update-mac.sh [--yes]   (--yes skips the question about a running catalog check)
set -eu
repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$repo_dir"
branch=$(git rev-parse --abbrev-ref HEAD)
[ "$branch" = main ] || { echo "Dieser Ordner steht auf '$branch', nicht auf main. Nichts geändert." >&2; exit 1; }
if [ "${1:-}" != --yes ]; then
  printf 'Der Neustart des Dienstes unterbricht eine laufende Katalog-Prüfung (ab Plugin 0.1.33 setzt der nächste Start sie fort). Fortfahren? [j/N] '
  read -r answer
  case "$answer" in j|J|y|Y) ;; *) echo 'Abgebrochen, nichts geändert.'; exit 0 ;; esac
fi
before=$(git rev-parse --short HEAD)
git pull --ff-only
echo "Stand: $before -> $(git rev-parse --short HEAD)"
"$repo_dir/scripts/rebuild-mac.sh" --apply --start
echo 'Fertig. Jetzt in Lightroom: Datei > Zusatzmodul-Manager > MHPhotos > "Zusatzmodul neu laden".'
