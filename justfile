# Project contract — every repo answers the same verbs.
# Thin wrapper: the real logic lives in scripts/contract.sh so the same contract
# also works from CI and from an agent that never reads this file.
#
# If a repo needs something special, add scripts/dev/<verb>.sh — contract.sh
# prefers it and falls back to stack detection.

set shell := ["bash", "-uc"]

default:
    @just --list

# install dependencies, create .env from .env.example, seed fixtures
setup verb="setup":
    @scripts/contract.sh {{verb}}

# fast feedback: unit tests, < 5 s
test verb="test":
    @scripts/contract.sh {{verb}}

# integration / end-to-end: containers up, tests, containers down
e2e verb="e2e":
    @scripts/contract.sh {{verb}}

# start local services (podman compose)
up verb="up":
    @scripts/contract.sh {{verb}}

# stop local services, keep volumes
down verb="down":
    @scripts/contract.sh {{verb}}

# stop services and delete volumes (clean slate)
reset verb="reset":
    @scripts/contract.sh {{verb}}

# follow service logs
logs verb="logs":
    @scripts/contract.sh {{verb}}

# linters and format checks
lint verb="lint":
    @scripts/contract.sh {{verb}}

# formatters (writes)
fmt verb="fmt":
    @scripts/contract.sh {{verb}}

# environment report: tool versions, services, fixtures
doctor verb="doctor":
    @scripts/contract.sh {{verb}}
