#!/bin/sh
# Optional: local meaning-match for hone. Creates ~/.hone/venv (or $HONE_HOME/venv) with fastembed,
# then downloads the model once (BAAI/bge-small-en-v1.5). After that nothing needs the network.
set -eu
home="${HONE_HOME:-$HOME/.hone}"
py="${PYTHON:-python3}"
"$py" -m venv "$home/venv"
"$home/venv/bin/pip" install -q --disable-pip-version-check fastembed
here=$(cd "$(dirname "$0")/.." && pwd)
"$here/bin/hone" embed
