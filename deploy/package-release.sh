#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname -- "${BASH_SOURCE[0]}")/.."
sha="${1:?pass full source Git SHA}"
out="${2:?pass a release output directory}"
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
mkdir -p "$out"
out="$(realpath "$out")"
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
pkg="$work/package"
mkdir -p "$pkg/backend" "$pkg/frontend" "$pkg/wheels"
revision="$(cd backend && uv run --locked --no-dev python -c '
from alembic.config import Config
from alembic.script import ScriptDirectory
print(ScriptDirectory.from_config(Config("alembic.ini")).get_current_head())
')"
[[ "$revision" =~ ^[A-Za-z0-9_]+$ ]]
cp -a backend/app backend/pyproject.toml backend/uv.lock backend/alembic.ini backend/alembic deploy/provision_smoke.py "$pkg/backend/"
find "$pkg/backend" -type d -name __pycache__ -prune -exec rm -rf -- {} +
(cd backend && uv export --quiet --locked --no-dev --no-emit-project --format requirements-txt --output-file "$pkg/backend/requirements-release.txt")
python -m pip download --only-binary=:all: --require-hashes --dest "$pkg/wheels" -r "$pkg/backend/requirements-release.txt"
cp -a frontend/dist "$pkg/frontend/"
python - "$pkg" "$sha" "$revision" <<'PY'
import json, sys
from pathlib import Path
pkg, sha, revision = Path(sys.argv[1]), *sys.argv[2:]
index = pkg / "frontend/dist/index.html"
html = index.read_text(encoding="utf-8")
assert html.count("</head>") == 1
index.write_text(html.replace("</head>", f'<meta name="neorouter-build" content="{sha}">\n</head>'), encoding="utf-8")
(pkg / "release.json").write_text(json.dumps({"build_sha": sha, "schema_revision": revision}), encoding="utf-8")
PY

# Exercise the exact offline install path used by the target before publishing.
uv venv --seed --python "$(python -c 'import sys; print(sys.executable)')" "$work/verify"
"$work/verify/bin/python" -m pip --disable-pip-version-check install --no-index --only-binary=:all: --require-hashes --find-links "$pkg/wheels" -r "$pkg/backend/requirements-release.txt"
(
  cd "$pkg/backend"
  export NEOROUTER_ENV=production NEOROUTER_DATA_DIR="$work/data" NEOROUTER_BUILD_SHA="$sha"
  export NEOROUTER_DATABASE_URL="sqlite:///$work/data/package-smoke.sqlite"
  export NEOROUTER_ENCRYPTION_KEY="$("$work/verify/bin/python" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
  export NEOROUTER_BOOTSTRAP_SMOKE_KEY="$("$work/verify/bin/python" -c 'import secrets; print("nr_"+secrets.token_urlsafe(32))')"
  export NEOROUTER_ADMIN_PASSWORD="$("$work/verify/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')"
  "$work/verify/bin/python" -m alembic upgrade head
  "$work/verify/bin/python" -m provision_smoke
  "$work/verify/bin/python" - <<'PY'
import os
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app, client=("127.0.0.1", 49152)) as client:
    sha = os.environ["NEOROUTER_BUILD_SHA"]
    headers = {"Authorization": "Bearer " + os.environ["NEOROUTER_BOOTSTRAP_SMOKE_KEY"]}
    assert client.get("/v1/models", headers=headers).json() == {"object": "list", "data": []}
    assert client.get("/health/ready").json()["build_sha"] == sha
    assert f'<meta name="neorouter-build" content="{sha}">' in client.get("/").text
print("Packaged API, provisioned smoke Key and matching console SHA: OK")
PY
)

tar -C "$pkg" -czf "$out/neorouter-$sha.tar.gz" .
(cd "$out" && sha256sum "neorouter-$sha.tar.gz" > "neorouter-$sha.sha256")
