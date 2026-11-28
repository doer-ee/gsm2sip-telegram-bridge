#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
python3 tests/test_agi.py
python3 tests/test_receipts.py
