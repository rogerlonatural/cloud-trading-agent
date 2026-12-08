#!/usr/bin/env bash
# Build/push the fubon-agent-app image from the repo-root Dockerfile.
# Base: python:3.12-slim-bookworm (linux/amd64) + fubon-neo from PyPI.
#
# Usage:
#   sh docker/agent_app/cloud_build_agent_app.sh [BUILD_VERSION]

set -euo pipefail

if [ -z "${1:-}" ]; then
    BUILD_VERSION=$(date '+%Y%m%d%H%M%S')
    echo "No BUILD_VERSION provided, generated: $BUILD_VERSION"
else
    BUILD_VERSION=$1
    echo "Using provided BUILD_VERSION: $BUILD_VERSION"
fi

PROJECT_ID=etensword-order-agent
SERVICE_NAME=fubon-agent-app
WORK_DIR=~/Workspace/cloud-trading-agent

# fubon-neo (>= 2.5.0) is installed from PyPI during the image build
# (see requirements.txt / Dockerfile); no wheel staging needed.

# NOTE: authenticate docker/GCR once:
# gcloud auth login
# gcloud auth configure-docker

cd "$WORK_DIR"

# Cloud Build runs on GCP x86_64 — avoids arm64 Mac emulation issues.
gcloud builds submit --timeout=3600 \
  --tag asia-east1-docker.pkg.dev/$PROJECT_ID/agents/$SERVICE_NAME:$BUILD_VERSION

echo "Pushed asia-east1-docker.pkg.dev/$PROJECT_ID/agents/$SERVICE_NAME:$BUILD_VERSION"
