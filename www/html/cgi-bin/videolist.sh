#!/bin/bash

cat << EOF
HTTP/1.0 200 OK
Content-type: text/plain

EOF
{
  if [ -d /mutable/TeslaCam ]
  then
    find /mutable/TeslaCam -type l -printf '%P\n' 2>/dev/null
  fi
  if [ -d /backingfiles/bmw_composed/BMWComposed ]
  then
    find /backingfiles/bmw_composed/BMWComposed -type f -name '*.mp4' -printf 'BMWComposed/%P\n' 2>/dev/null
  fi
} | LC_ALL=C sort -u
