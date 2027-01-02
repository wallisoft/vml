#!/bin/bash
# Run INSIDE the Ubuntu 22.04 build machine, once: what tools/build-local.sh needs there, with Python 3.12.
# (tools/build-old-base.sh sends this in and runs it when the machine has no Python 3.12 yet.)
set -e
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -q
sudo apt-get install -y -q software-properties-common
sudo add-apt-repository -y ppa:deadsnakes/ppa
sudo apt-get update -q
sudo apt-get install -y -q python3.12 python3.12-venv python3.12-dev python3-venv python3-dev build-essential patchelf ccache rsync \
  libxcb-cursor0 libgl1 libegl1 libxkbcommon0 libxkbcommon-x11-0 libfontconfig1 libdbus-1-3 libxcb-icccm4 libxcb-image0 \
  libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-xinerama0 libxcb-xkb1 libxrender1 libxi6 libsm6 \
  libnss3 libasound2 libxcomposite1 libxdamage1 libxtst6 unixodbc-dev libfuse2 fonts-dejavu-core
echo SETUP-DONE
