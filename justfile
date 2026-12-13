# List available recipes
default:
    @just --list

# Install the project with dev dependencies into .venv
install:
    uv sync

# Run the test suite
test *args:
    uv run pytest {{args}}

# Run tests with coverage (terminal + HTML report in htmlcov/)
cov *args:
    uv run pytest --cov --cov-report=term-missing --cov-report=html {{args}}

# Lint with ruff and type-check with pyrefly
lint:
    uv run ruff check .
    uv run pyrefly check

# Auto-fix lint issues that ruff can fix
lint-fix:
    uv run ruff check --fix .

# Format code with ruff
format:
    uv run ruff format .

# Check formatting without changing files
format-check:
    uv run ruff format --check .

# Show the current version and what each bump would produce
version:
    uv run bump-my-version show-bump

# Bump the version: just bump patch|minor|major
bump part:
    uv run bump-my-version bump {{part}}

# Check pinned container images (arr_installer/docker/images.toml) against upstream
images-check:
    uv run python -m arr_installer.docker.image_check

# Rewrite stale image pins in images.toml to the newest upstream versions
images-update:
    uv run python -m arr_installer.docker.image_check --update

# Stack dir: argument > $ARR_STACK_DIR > /etc/arr-stack/stack_dir > /opt/arr-stack
# Recreate all arr-stack containers so compose changes apply (needs sudo)
restart-stack stack_dir="":
    #!/usr/bin/env bash
    set -euo pipefail
    dir="{{stack_dir}}"
    if [ -z "$dir" ]; then dir="${ARR_STACK_DIR:-}"; fi
    if [ -z "$dir" ]; then dir="$(sudo cat /etc/arr-stack/stack_dir 2>/dev/null || true)"; fi
    if [ -z "$dir" ]; then dir="/opt/arr-stack"; fi
    echo "Recreating arr-stack containers in $dir"
    sudo env -u COMPOSE_FILE docker compose --project-directory "$dir" -f "$dir/docker-compose.yml" up -d --force-recreate --remove-orphans
    sudo env -u COMPOSE_FILE docker compose --project-directory "$dir" -f "$dir/docker-compose.yml" ps

# Test public en-US torrent indexers (Movies + TV) and pick which to add to Prowlarr (needs sudo)
prowlarr-indexers stack_dir="" *args:
    #!/usr/bin/env bash
    set -euo pipefail
    dir="{{stack_dir}}"
    if [ -z "$dir" ]; then dir="${ARR_STACK_DIR:-}"; fi
    if [ -z "$dir" ]; then dir="$(sudo cat /etc/arr-stack/stack_dir 2>/dev/null || true)"; fi
    if [ -z "$dir" ]; then dir="/opt/arr-stack"; fi
    # python -m works on installs made before this command existed (editable install)
    sudo "$dir/.venv/bin/python" -m arr_installer.configurators.prowlarr_indexers --stack-dir "$dir" {{args}}
