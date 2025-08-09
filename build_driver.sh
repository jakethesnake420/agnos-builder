#!/usr/bin/env bash
set -euo pipefail
set -x

# Config
DEFCONFIG=tici_defconfig
HOST="${HOST:-comma@192.168.1.157}"         # export HOST=comma@<device_ip>
SPI_DEV_ID="${SPI_DEV_ID:-}"                # e.g. export SPI_DEV_ID=spi0.0 to (un)bind that device
MOD_NAME="${MOD_NAME:-panda-spi}"           # module/driver name (matches /sys/bus/spi/drivers/<name>)
MOD_REL="${MOD_REL:-drivers/comma/panda}"   # module directory in kernel tree

# Paths
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null && pwd)"
TOOLS="$DIR/tools"
KSRC="$DIR/agnos-kernel-sdm845"
OUT="$KSRC/out"
KO="$OUT/$MOD_REL/${MOD_NAME}.ko"

cd "$DIR"

# Build Docker image and container (same flow as build_kernel.sh)
echo "Building agnos-meta-builder docker image"
export DOCKER_BUILDKIT=1
docker build -f Dockerfile.builder -t agnos-meta-builder "$DIR" \
  --build-arg UNAME="$(id -nu)" \
  --build-arg UID="$(id -u)" \
  --build-arg GID="$(id -g)"
echo "Starting agnos-meta-builder container"
CONTAINER_ID=$(docker run -d --user "$(id -u):$(id -g)" -v "$DIR:$DIR" -w "$DIR" agnos-meta-builder)

# Cleanup container on exit
trap 'echo "Cleaning up container:"; docker container rm -f "$CONTAINER_ID" >/dev/null 2>&1 || true' EXIT

# Clone kernel if not done already
if git submodule status --cached agnos-kernel-sdm845/ | grep -q "^-"; then
  echo "Cloning agnos-kernel-sdm845"
  git submodule update --init agnos-kernel-sdm845
fi

# Ensure toolchains are extracted on the host so the container can use them
"$TOOLS/extract_tools.sh"

# Ensure OUT is writable (fix leftovers from root builds)
docker exec "$CONTAINER_ID" bash -lc "mkdir -p '$OUT' || true"
if ! docker exec "$CONTAINER_ID" test -w "$OUT"; then
  docker exec -u root "$CONTAINER_ID" bash -lc "chown -R $(id -u):$(id -g) '$OUT'"
fi

build_module() {
  set -e
  cd "$KSRC"

  # Cross-compile setup (arm64 target)
  ARCH_HOST=$(uname -m)
  if [ "$ARCH_HOST" != "arm64" ] && [ "$ARCH_HOST" != "aarch64" ]; then
    export CROSS_COMPILE="$TOOLS/aarch64-linux-gnu-gcc/bin/aarch64-linux-gnu-"
    export CC="${CROSS_COMPILE}gcc"
    export LD="${CROSS_COMPILE}ld.bfd"
  fi
  export ARCH=arm64

  # Build environment
  export CCACHE_DIR="$DIR/.ccache"
  export KBUILD_BUILD_HOST="docker"
  export KCFLAGS="-w"

  # Prepare config (force sync with defconfig each run)
  make -C "$KSRC" O="$OUT" "$DEFCONFIG"

  # If building spidev specifically, ensure it's a module (not used for panda-spi)
  if [ "$MOD_NAME" = "spidev" ]; then
    if [ -x "$KSRC/scripts/config" ]; then
      "$KSRC/scripts/config" --file "$OUT/.config" --module CONFIG_SPI_SPIDEV
    else
      sed -i -E 's/^CONFIG_SPI_SPIDEV=.*/CONFIG_SPI_SPIDEV=m/' "$OUT/.config" || true
      grep -q '^CONFIG_SPI_SPIDEV=' "$OUT/.config" || echo 'CONFIG_SPI_SPIDEV=m' >> "$OUT/.config"
    fi
    make -C "$KSRC" O="$OUT" olddefconfig
  fi

  make -C "$KSRC" O="$OUT" modules_prepare

  # Ensure Module.symvers exists on first-time builds for correct symbol versions
  if [ ! -f "$OUT/Module.symvers" ]; then
    make -C "$KSRC" O="$OUT" -j"$(nproc --all)" modules
  fi

  # Build just the requested module directory/target
  make -C "$KSRC" O="$OUT" M="$MOD_REL" -j"$(nproc --all)" modules
}

# Run module build inside the container as the current user
docker exec "$CONTAINER_ID" bash -c "set -e; export DEFCONFIG='$DEFCONFIG' DIR='$DIR' TOOLS='$TOOLS' KSRC='$KSRC' OUT='$OUT' MOD_REL='$MOD_REL' MOD_NAME='$MOD_NAME' KO='$KO'; $(declare -f build_module); build_module"

# Host-side vermagic print (container may not have modinfo)
if command -v modinfo >/dev/null 2>&1; then
  modinfo "$KO" | sed -n 's/^vermagic/host-mod \0/p'
fi

# Push the KO to the device and hot-load it
scp "$KO" "$HOST:/tmp/"
ssh "$HOST" "SPI_DEV_ID='$SPI_DEV_ID' MOD_NAME='$MOD_NAME' bash -s" <<'EOF'
set -e
: "${MOD_PATH:=/tmp/${MOD_NAME}.ko}"          # passed in from scp step
: "${DRIVER_NAME:=panda-spi}"                 # spi_driver .driver.name (sysfs dir)
: "${SPI_DEV_ID:=}"                           # e.g. spi0.0

# Derive the actual *module* name (underscores), e.g. panda_spi
MODULE_NAME="$(modinfo -F name "$MOD_PATH" 2>/dev/null || true)"
if [ -z "$MODULE_NAME" ]; then
  # Fallback: convert dashes to underscores from filename
  MODULE_NAME="$(basename "$MOD_PATH" .ko | tr '-' '_')"
fi

sudo dmesg -C || true

# If a specific device is targeted, prep driver_override before load
if [ -n "$SPI_DEV_ID" ]; then
  echo "$DRIVER_NAME" | sudo tee "/sys/bus/spi/devices/$SPI_DEV_ID/driver_override" >/dev/null || true
  # If already bound to our driver, unbind so we can cleanly reload the module
  echo "$SPI_DEV_ID" | sudo tee "/sys/bus/spi/drivers/$DRIVER_NAME/unbind" >/dev/null || true
fi

# If loaded, remove old module (don’t ignore errors silently)
echo "MODULE_NAME=$MODULE_NAME"
if lsmod | awk '{print $1}' | grep -qw "$MODULE_NAME"; then
  sudo rmmod "$MODULE_NAME" || {
    echo "rmmod failed (module may be in-use). Open handles? Try: sudo fuser -v /dev/spi*"
    exit 1
  }
fi

# Load the new module
sudo insmod "$MOD_PATH"

# Rebind the device (to *our* driver, not spidev)
if [ -n "$SPI_DEV_ID" ]; then
  echo "$SPI_DEV_ID" | sudo tee "/sys/bus/spi/drivers/$DRIVER_NAME/bind" >/dev/null || true
fi

# Sanity info
lsmod | grep -E "^$MODULE_NAME" || true
ls -l /dev/spi* 2>/dev/null || true
dmesg | tail -n 120 || true
EOF

# Test driver if requested by the  --test flag
if [[ "$*" == *--test* ]]; then
  echo "Running driver test script..."
  TEST_SCRIPT="$DIR/test_panda_spi.sh"
  if [[ -f "$TEST_SCRIPT" ]]; then
    chmod +x "$TEST_SCRIPT"
    "$TEST_SCRIPT"
  else
    echo "Test script not found: $TEST_SCRIPT"
  fi
else
  echo "Skipping driver test script. Use --test to run it."
fi
echo "Module build and deployment complete."