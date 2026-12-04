PYTHON ?= python3

.PHONY: verify test mutate vectors bench

verify: test mutate

test:
	$(PYTHON) -m pytest -q

mutate:
	$(PYTHON) tests/mutate.py --workers 2

vectors:
	$(PYTHON) scripts/make_vectors.py

bench:
	$(PYTHON) scripts/bench.py
