# List available recipes
default:
    @just --list

# Install the project with dev dependencies into .venv
install:
    uv venv --allow-existing
    uv pip install -e ".[dev]"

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
