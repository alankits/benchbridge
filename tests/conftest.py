"""Tests talk to the API without signing in; tests/test_auth.py switches login on."""

import os

os.environ.setdefault("BENCH_AUTH", "off")
