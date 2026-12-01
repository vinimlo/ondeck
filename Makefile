PYTHON ?= python3

.PHONY: test lint e2e rehearse

test:
	$(PYTHON) -m pytest -q

lint:
	$(PYTHON) -m py_compile ondeck.py
	uvx ruff check ondeck.py tests tools

e2e:
	$(PYTHON) tools/e2e.py

rehearse:
	tools/rehearse-install.sh
