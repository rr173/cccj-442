.PHONY: help repro test compile serve clean

help:
	@echo "make repro   - run end-to-end reproduction (144 checks)"
	@echo "make test    - run unittest suite"
	@echo "make compile - byte-compile all Python files"
	@echo "make serve   - start server on 127.0.0.1:8000"
	@echo "make clean   - remove Python caches"

repro:
	bash scripts/run_repro.sh

test:
	PYTHONPATH=src python3 -m unittest discover -s tests -v

compile:
	PYTHONPATH=src python3 -m compileall -q src tests scripts app.py

serve:
	bash scripts/run_server.sh

clean:
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.pyc' -delete
