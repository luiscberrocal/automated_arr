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

# Stop and delete a stack (containers, configs, secrets, state; never media) to reinstall it; --yes skips the prompt (needs sudo)
clean-stack stack_dir="" *args:
    #!/usr/bin/env bash
    set -euo pipefail
    dir=""
    yes=0
    for a in {{stack_dir}} {{args}}; do
        case "$a" in
            -y|--yes) yes=1 ;;
            -*) echo "Unknown option: $a" >&2; exit 2 ;;
            *) dir="$a" ;;
        esac
    done
    pointer="$(sudo cat /etc/arr-stack/stack_dir 2>/dev/null || true)"
    if [ -z "$dir" ]; then dir="${ARR_STACK_DIR:-}"; fi
    if [ -z "$dir" ]; then dir="$pointer"; fi
    if [ -z "$dir" ]; then dir="/opt/arr-stack"; fi
    dir="$(realpath -m "$dir")"
    if ! sudo test -d "$dir"; then echo "No stack directory at $dir" >&2; exit 1; fi
    # Guard against deleting a directory that is not an arr-stack
    if ! sudo test -f "$dir/state.json" && ! sudo test -f "$dir/docker-compose.yml"; then
        echo "$dir has no state.json or docker-compose.yml; refusing to delete it" >&2
        exit 1
    fi
    echo "This deletes $dir (configs, secrets, state.json, .venv) and its containers."
    echo "Media folders are not touched."
    if [ "$yes" -ne 1 ]; then
        read -r -p "Type the directory name ($(basename "$dir")) to confirm: " answer
        if [ "$answer" != "$(basename "$dir")" ]; then echo "Aborted."; exit 1; fi
    fi
    if sudo test -f "$dir/docker-compose.yml"; then
        echo "Stopping containers..."
        sudo env -u COMPOSE_FILE docker compose --project-directory "$dir" -f "$dir/docker-compose.yml" down --remove-orphans || true
    fi
    echo "Deleting $dir..."
    sudo rm -rf -- "$dir"
    # Per-install files in /etc/arr-stack belong to the recorded stack only
    if [ -n "$pointer" ] && [ "$(realpath -m "$pointer")" = "$dir" ]; then
        echo "Removing /etc/arr-stack/stack_dir and per-install keys..."
        sudo rm -f /etc/arr-stack/stack_dir /etc/arr-stack/.jellyfin_apikey /etc/arr-stack/.gluetun.env
    fi
    if grep -q "# BEGIN ARR-STACK MANAGED MOUNT" /etc/fstab 2>/dev/null; then
        echo "Note: /etc/fstab still has the managed NAS mount block, and the Docker"
        echo "drop-in arr-mounts.conf may exist. Left in place; remove them by hand if unwanted."
    fi
    echo "Done. Reinstall with: sudo ./install.sh --stack-dir $dir"
