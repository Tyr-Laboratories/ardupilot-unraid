#!/bin/sh
# image-manifest.sh: print the replica image's manifest. The Dockerfile bakes
# it into /etc/ardupilot/image-manifest.txt, and that file's sha256 is part of
# the image's identity for comparing runs (determinism/README.md, "Image
# pins"): every dpkg package and pip package with its version, then the sha256
# of the compiler, assembler, linker and runtime libraries SITL builds with.
set -eu

echo '# dpkg-query -W'
dpkg-query -W
echo '# pip freeze --all'
python3 -m pip freeze --all
echo '# sha256'
for f in "$(gcc -print-prog-name=cc1plus)" "$(command -v as)" "$(command -v ld)" \
        "$(gcc -print-file-name=libc.so.6)" "$(gcc -print-file-name=libm.so.6)" \
        "$(gcc -print-file-name=libstdc++.so.6)" "$(gcc -print-file-name=libgcc_s.so.1)"; do
    sha256sum "$(readlink -f "$f")"
done
