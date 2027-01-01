PYTHON ?= python3.11
export LORE_VERSION

.PHONY: build package
# Make forwards command-line TARGET values (including empty ones) to build.py.
# Leave it unset for native builds.
build package:
	$(PYTHON) tools/build.py $@

.PHONY: protocol
protocol:
	$(PYTHON) -c "from pathlib import Path; Path('target').mkdir(exist_ok=True)"
	$(PYTHON) -m tarfile -c target/maxloreserver-proto.tar.gz proto

.PHONY: dev live stop restart logs
stop restart logs:
	@$(PYTHON) tools/dev.py $@

ifeq ($(MAKECMDGOALS),dev live)
live: dev
dev:
	@$(PYTHON) tools/dev.py live
else
live:
	@echo "Use make dev live for foreground output." >&2; exit 2
dev:
	@$(PYTHON) tools/dev.py dev
endif

dev/local.toml:
	@umask 077 && mkdir -p dev && cp -n packaging/local.toml "$@"

-include oss/maintenance.mk
