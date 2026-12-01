# airtap-sync: build the single-file executable and run the usual development tasks.
#
#   make              build dist/airtap-sync (dist/airtap-sync.exe on Windows)
#   make test         run the tests
#   make clean        remove build output and caches
#
# Needs a POSIX shell and `touch`/`rm` (Git Bash, MSYS2 or Linux). The executable is built for the
# platform `make` runs on. The first run creates .venv and installs the dependencies into it.

# $(OS) is not always exported to make, so also look at what the shell reports.
ifneq ($(filter Windows_NT,$(OS))$(filter MINGW% MSYS% CYGWIN%,$(shell uname -s 2>/dev/null)),)
PYTHON ?= python
VPY := .venv/Scripts/python.exe
EXE := dist/airtap-sync.exe
else
PYTHON ?= python3
VPY := .venv/bin/python
EXE := dist/airtap-sync
endif

DEPS := .venv/.deps-installed
SOURCES := $(wildcard src/airtap_sync/*.py src/airtap_sync/*/*.py) \
	$(wildcard packaging/*.py packaging/*.spec) pyproject.toml
PYCACHES := $(wildcard src/*/__pycache__ src/*/*/__pycache__ tests/__pycache__ \
	tests/*/__pycache__ packaging/__pycache__ scripts/__pycache__)

.DEFAULT_GOAL := all
.PHONY: all build venv test lint fmt check clean distclean help

all: build

build: $(EXE) ## build the single-file executable (default)

$(EXE): $(DEPS) $(SOURCES)
	$(VPY) packaging/build.py
	@echo "built: $(EXE)"

venv: $(DEPS) ## create .venv and install the dependencies

$(VPY):
	$(PYTHON) -m venv .venv

# Reinstalled when pyproject.toml changes, which also refreshes the version the executable reports.
$(DEPS): $(VPY) pyproject.toml
	$(VPY) -m pip install -e ".[dev]"
	touch $@

test: $(DEPS) ## run the tests (not the slow end-to-end ones)
	$(VPY) -m pytest -q

lint: $(DEPS) ## ruff check and format check
	$(VPY) -m ruff check .
	$(VPY) -m ruff format --check .

fmt: $(DEPS) ## apply ruff fixes and formatting
	$(VPY) -m ruff check --fix .
	$(VPY) -m ruff format .

check: lint test ## lint, then test

clean: ## remove build output (build/, dist/) and caches; keeps .venv and runtime data
	rm -rf build dist .pytest_cache .ruff_cache $(PYCACHES)

# Runtime data next to config.toml (state.db, cache/, reports/, logs/) is never touched here.
distclean: clean ## clean, and also remove .venv and the egg-info
	rm -rf .venv src/airtap_sync.egg-info

help: ## list the targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/^([a-z-]+):.*## (.*)/  make \1\t\2/'
