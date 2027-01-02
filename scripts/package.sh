#!/usr/bin/env bash
# Builds dist/lambda.zip (code + dependencies for Lambda, arm64, Python 3.13)
# and the wheel the EC2 import workers install.
set -euo pipefail
cd "$(dirname "$0")/.."

rm -rf build dist
mkdir -p build/lambda dist

python -m pip wheel . --no-deps --wheel-dir dist --quiet
arm64=(--target build/lambda --implementation cp --python-version 3.13 --only-binary=:all:
  --platform manylinux_2_28_aarch64 --platform manylinux2014_aarch64)
python -m pip install --quiet "${arm64[@]}" --require-hashes -r requirements.lock
python -m pip install --quiet "${arm64[@]}" --no-deps dist/tallybox-*.whl

# boto3 and botocore ship with the Lambda runtime; leaving ours out keeps the package small.
rm -rf build/lambda/boto3* build/lambda/botocore* build/lambda/s3transfer*
find build/lambda -name '__pycache__' -type d -prune -exec rm -rf {} +

(cd build/lambda && zip -qr ../../dist/lambda.zip .)
ls -lh dist
