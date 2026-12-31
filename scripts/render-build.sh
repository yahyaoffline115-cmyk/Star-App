#!/usr/bin/env bash
# Build Star for Render: install the API, make sure there is a model, build the dashboard.
set -euo pipefail
cd "$(dirname "$0")/.."

pip install -r backend/requirements.txt

if [ ! -f backend/model/model.txt ]; then
  echo "No trained model in backend/model yet."
  echo "Training a stand-in on generated data. The app labels it as fake data until the real model is committed."
  pip install -r backend/requirements-dev.txt
  python backend/ml/make_fixture.py --rows 20000 --out /tmp/star-fixture.csv
  python backend/ml/train.py --data /tmp/star-fixture.csv --out backend/model --replay-legit 1500 --stand-in
fi

cd frontend
npm ci
npm run build
