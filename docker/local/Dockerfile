# Single-machine replica of the bundled server's SITL autotest service, for a
# developer workstation. Builds natively on Apple Silicon, linux/arm64 only,
# with the base image and every apt and pip package pinned.
#
# Same OS and toolchain generation as the bundled image's base
# (ardupilot/ardupilot-dev-chibios:v0.1.5 = Ubuntu 22.04: gcc 11.4, Python 3.10,
# glibc 2.35), and the Python package versions the bundled server ran
# (MAVProxy 1.8.74, pexpect 4.9.0), but pymavlink 2.4.50 for its 2.4.49, which
# cannot read the trees' MAVLink XML (T28; determinism/README.md, "Image
# pins"). That base image is published for x86-64 only, hence this separate
# recipe.
#
# Left out on purpose: CustomBuild + Redis (flight-controller firmware builds;
# need the x86-only ARM cross toolchain), the admin UI and Caddy (the autotest
# API serves its own /autotest/api/* paths), Tailscale and Cloudflare (would
# expose the service beyond this machine).
FROM ubuntu:22.04@sha256:477286735e8d748f06cd3ed2891148bf5cdd1cd1651f1ec6931b79b5d308c056

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONIOENCODING=utf-8 \
    DEBIAN_FRONTEND=noninteractive \
    TZ=Etc/UTC

USER root

RUN groupadd -g 999 ardupilot && \
    useradd -u 999 -g 999 -m ardupilot --shell /bin/bash

# Pinned (determinism/README.md, "Image pins"): every apt package as
# pkg=version, then every pip package under /usr/local, then the manifest whose
# sha256 is part of the image identity.
COPY docker/local/apt-pins.txt /tmp/apt-pins.txt
RUN apt-get update && xargs -a /tmp/apt-pins.txt apt-get install -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

COPY docker/local/requirements.txt /tmp/requirements.txt
RUN python3 -m pip install --no-cache-dir --no-deps -r /tmp/requirements.txt && python3 -m pip check

COPY docker/local/image-manifest.sh /usr/local/sbin/
RUN mkdir -p /etc/ardupilot && sh /usr/local/sbin/image-manifest.sh > /etc/ardupilot/image-manifest.txt

# SITL derives the board ID from /etc/machine-id; give the replica a fixed one.
RUN echo 0a9b1c2d3e4f50617283940a1b2c3d4e > /etc/machine-id

RUN mkdir -p /app/autotest /data/autotest-workdir /data/autotest-results \
        /data/buildlogs /data/shared-ardupilot /var/log/supervisor /etc/ardupilot

# Overlay mounts for per-test worktrees (falls back to cp if unavailable).
RUN printf 'ardupilot ALL=(root) NOPASSWD: /bin/mount, /bin/umount, /usr/bin/mount, /usr/bin/umount\n' \
        > /etc/sudoers.d/ardupilot-overlay && chmod 0440 /etc/sudoers.d/ardupilot-overlay

# git for the service user. RT-150: nothing is ever fetched from the jack7169
# account. The two submodules that old fork commits still point there (mavlink,
# DroneCAN/DSDL) resolve to the read-only local checkout's module stores
# (/host/extpos, see docker-compose.yml); any other jack7169 URL is dead.
# The settings are in /etc/ardupilot/gitconfig, which only root writes: the
# service user's global config includes it, and the processes the service
# runs the repository's code in, whose HOME is empty, get it as their global
# config (GIT_CONFIG_GLOBAL, _clean_env in docker/autotest/app.py).
RUN git config --file /etc/ardupilot/gitconfig --add safe.directory '*' && \
    git config --file /etc/ardupilot/gitconfig protocol.file.allow always && \
    git config --file /etc/ardupilot/gitconfig --add url./host/extpos/.git/modules/modules/mavlink.insteadOf https://github.com/jack7169/mavlink && \
    git config --file /etc/ardupilot/gitconfig --add url./host/extpos/.git/modules/modules/mavlink.insteadOf https://github.com/jack7169/mavlink.git && \
    git config --file /etc/ardupilot/gitconfig --add url./host/extpos/.git/modules/modules/DroneCAN/DSDL.insteadOf https://github.com/jack7169/DSDL && \
    git config --file /etc/ardupilot/gitconfig --add url./host/extpos/.git/modules/modules/DroneCAN/DSDL.insteadOf https://github.com/jack7169/DSDL.git && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf https://github.com/jack7169/ && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf git@github.com:jack7169/ && \
    gosu ardupilot git config --global include.path /etc/ardupilot/gitconfig

COPY docker/local/supervisord.conf /etc/ardupilot/supervisord.conf
COPY docker/local/gitconfig-check.sh /usr/local/sbin/
COPY docker/local/entrypoint.sh /entrypoint.sh
COPY --chown=ardupilot:ardupilot docker/autotest/app.py /app/autotest/
RUN chmod +x /entrypoint.sh && \
    chown -R ardupilot:ardupilot /data /app /var/log/supervisor

EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
CMD ["supervisord", "-c", "/etc/ardupilot/supervisord.conf"]
