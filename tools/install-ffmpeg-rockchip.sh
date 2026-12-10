#!/bin/bash -eu
#
# Build ffmpeg with Rockchip MPP (hardware H.264/H.265 decode + encode) and
# RGA (hardware scaling) support, for the BMW composite step on RK3566 boards
# such as the Radxa Zero 3W.
#
# Follows https://github.com/nyanmisaka/ffmpeg-rockchip/wiki/Compilation and
# installs everything under /usr/local, leaving any distro ffmpeg in place
# (/usr/local/bin comes first in PATH). Takes a while on the board itself.
#
# Requires the Rockchip vendor kernel (provides /dev/mpp_service and
# /dev/rga), as shipped in Radxa's own OS images. Mainline kernels use the
# V4L2 hantro/rkvdec drivers instead, which MPP can't use.
#
# Usage: sudo tools/install-ffmpeg-rockchip.sh [build-dir]

if [[ $EUID -ne 0 ]]
then
  echo "run as root"
  exit 1
fi

for dev in /dev/mpp_service /dev/rga
do
  if [ ! -e "$dev" ]
  then
    echo "WARNING: $dev not found - this kernel may not support MPP/RGA; the build will"
    echo "         succeed but hardware encoding won't work until you run a vendor kernel."
  fi
done

BUILD=${1:-/root/ffmpeg-rockchip-build}
PREFIX=/usr/local
JOBS=$(nproc)

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get -y install git build-essential cmake meson ninja-build \
  pkg-config libdrm-dev libass-dev libfreetype-dev libfontconfig-dev fonts-dejavu-core

mkdir -p "$BUILD"
cd "$BUILD"

if [ ! -d rkmpp ]
then
  git clone -b jellyfin-mpp --depth=1 https://github.com/nyanmisaka/mpp.git rkmpp
fi
cmake -S rkmpp -B rkmpp_build \
  -DCMAKE_INSTALL_PREFIX="$PREFIX" \
  -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_SHARED_LIBS=ON \
  -DBUILD_TEST=OFF
make -C rkmpp_build -j "$JOBS"
make -C rkmpp_build install

if [ ! -d rkrga ]
then
  git clone -b jellyfin-rga --depth=1 https://github.com/nyanmisaka/rk-mirrors.git rkrga
fi
meson setup rkrga rkrga_build --reconfigure \
  --prefix="$PREFIX" \
  --libdir=lib \
  --buildtype=release \
  --default-library=shared \
  -Dcpp_args=-fpermissive \
  -Dlibdrm=false \
  -Dlibrga_demo=false
ninja -C rkrga_build install
ldconfig

if [ ! -d ffmpeg ]
then
  git clone --depth=1 https://github.com/nyanmisaka/ffmpeg-rockchip.git ffmpeg
fi
cd ffmpeg
PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig:${PKG_CONFIG_PATH:-}" ./configure \
  --prefix="$PREFIX" \
  --enable-gpl --enable-version3 \
  --enable-libdrm --enable-rkmpp --enable-rkrga \
  --enable-libass --enable-libfreetype --enable-libfontconfig \
  --disable-doc --disable-debug
make -j "$JOBS"
make install
ldconfig

echo
"$PREFIX/bin/ffmpeg" -hide_banner -encoders | grep rkmpp || true
"$PREFIX/bin/ffmpeg" -hide_banner -filters | grep rkrga || true
echo
echo "Done. Check with: /root/bin/bmwcam.py doctor"
