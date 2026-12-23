# The bundled server: CustomBuild (firmware builds) + Redis, the admin UI, the
# SITL autotest service and Caddy in one x86-64 container.
#
# The base keeps the ARM cross toolchain CustomBuild needs. It is pinned by
# digest, every pip package under /usr/local is pinned in requirements.txt, and
# the image manifest records the rest (docker/local/determinism/README.md,
# "Image pins"). The autotest service gets what the local replica
# (docker/local) gives it: root's git config with RT-150's URL rewrites, the
# clean environment's checks, overlay mounts, a fixed /etc/machine-id, and the
# replica's pip versions except where CustomBuild pins its own (packaging 25.0
# and requests 2.31.0, where the replica has 26.4 and 2.34.2) and pyserial,
# which here is the base's apt package (3.5, the replica's version) rather
# than a /usr/local one; CustomBuild and the admin UI add their own packages.
FROM ardupilot/ardupilot-dev-chibios:v0.1.5@sha256:456c77a6567649a59146e005bdf035f77cf4daeab9a6430362715d2742008ad7

# Force UTF-8 everywhere so Python subprocesses can print Unicode (em-dashes in
# ArduPilot test docstrings, etc.) without crashing with 'ascii' encoder errors.
ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONIOENCODING=utf-8

USER root

# Create ardupilot user before package installs (redis-server claims GID 999 otherwise)
RUN groupadd -g 999 ardupilot && \
    useradd -u 999 -g 999 -m ardupilot --shell /bin/bash

# System packages: redis, supervisor, gosu, process tools, SITL X11 deps,
# openssh-client so git can fetch the deploy-key remote, python3-cairo for the
# base's python3-gi (pip check), then Caddy from its own repository, pinned.
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3-dev \
    python3-cairo \
    procps \
    psmisc \
    xterm \
    redis-server \
    supervisor \
    gosu \
    sudo \
    curl \
    gnupg \
    openssh-client \
    debian-keyring \
    debian-archive-keyring \
    apt-transport-https \
    && curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg \
    && curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends caddy=2.11.9 \
    && rm -rf /var/lib/apt/lists/*

# Every pip package under /usr/local, pinned: the autotest service's at the
# replica's versions (docker/local/requirements.txt: pymavlink 2.4.50, MAVProxy
# 1.8.74, pexpect 4.9.0), CustomBuild's and the admin UI's at their pins.
COPY docker/bundled/requirements.txt /tmp/requirements.txt
RUN python3 -m pip install --no-cache-dir --no-deps --disable-pip-version-check -r /tmp/requirements.txt \
    && python3 -m pip check

COPY docker/local/image-manifest.sh /usr/local/sbin/
RUN mkdir -p /etc/ardupilot && sh /usr/local/sbin/image-manifest.sh > /etc/ardupilot/image-manifest.txt

# SITL derives the board ID from /etc/machine-id: the replica's fixed one.
RUN echo 0a9b1c2d3e4f50617283940a1b2c3d4e > /etc/machine-id && \
    mkdir -p /var/lib/dbus && ln -sf /etc/machine-id /var/lib/dbus/machine-id

# Create application directories
RUN mkdir -p \
    /app/custombuild \
    /app/admin \
    /app/autotest \
    /workdir \
    /data/custombuild-base/configs \
    /data/autotest-workdir \
    /data/autotest-results \
    /data/buildlogs \
    /data/shared-ardupilot \
    /var/log/supervisor \
    /etc/ardupilot

# Overlay mounts for per-test worktrees (falls back to cp if unavailable).
RUN printf 'ardupilot ALL=(root) NOPASSWD: /bin/mount, /bin/umount, /usr/bin/mount, /usr/bin/umount\n' \
        > /etc/sudoers.d/ardupilot-overlay && chmod 0440 /etc/sudoers.d/ardupilot-overlay

# The deploy key belongs to apgit alone (the entrypoint copies it to
# /run/ap-git-key and masks /data/ssh). The service user, and every test and
# build it starts, fetches with it only through ap-git-ssh, as apgit.
COPY docker/bundled/config/ap-git-ssh /usr/local/sbin/ap-git-ssh
RUN useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin apgit && \
    chmod 0755 /usr/local/sbin/ap-git-ssh && \
    printf 'ardupilot ALL=(apgit) NOPASSWD: /usr/local/sbin/ap-git-ssh\n' > /etc/sudoers.d/ardupilot-git-ssh && \
    chmod 0440 /etc/sudoers.d/ardupilot-git-ssh

# git, for root and the service user alike: /etc/ardupilot/gitconfig, which
# only root writes (gitconfig-check.sh; docker/local/README.md). The base's
# /etc/gitconfig goes, so the clean environment (_clean_env in
# docker/autotest/app.py) reads no system config, as on the replica.
# - RT-150: nothing is ever fetched from the jack7169 account. The two
#   submodules the fork's .gitmodules still points there (mavlink,
#   DroneCAN/DSDL) resolve to the Tyr Laboratories forks, which hold the
#   pinned commits; every other jack7169 URL goes to a dead path.
# - Pushes to GitHub go to a dead path: the server only ever fetches.
# - The tyr-laboratories remote is fetched over SSH with the deploy key, by
#   ap-git-ssh as apgit (ssh.variant simple: git passes it the host and the
#   command alone).
RUN rm -f /etc/gitconfig && \
    git config --file /etc/ardupilot/gitconfig --add safe.directory '*' && \
    git config --file /etc/ardupilot/gitconfig --add url.https://github.com/Tyr-Laboratories/mavlink.git.insteadOf https://github.com/jack7169/mavlink && \
    git config --file /etc/ardupilot/gitconfig --add url.https://github.com/Tyr-Laboratories/mavlink.git.insteadOf https://github.com/jack7169/mavlink.git && \
    git config --file /etc/ardupilot/gitconfig --add url.https://github.com/Tyr-Laboratories/DSDL.git.insteadOf https://github.com/jack7169/DSDL && \
    git config --file /etc/ardupilot/gitconfig --add url.https://github.com/Tyr-Laboratories/DSDL.git.insteadOf https://github.com/jack7169/DSDL.git && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf https://github.com/jack7169/ && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf http://github.com/jack7169/ && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf git@github.com:jack7169/ && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf ssh://git@github.com/jack7169/ && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf git://github.com/jack7169/ && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/push-disabled/.pushInsteadOf https://github.com/ && \
    git config --file /etc/ardupilot/gitconfig --add url.file:///nonexistent/push-disabled/.pushInsteadOf git@github.com: && \
    git config --file /etc/ardupilot/gitconfig core.sshCommand '/usr/bin/sudo -n -u apgit /usr/local/sbin/ap-git-ssh' && \
    git config --file /etc/ardupilot/gitconfig ssh.variant simple && \
    chmod 0644 /etc/ardupilot/gitconfig && \
    printf '[include]\n\tpath = /etc/ardupilot/gitconfig\n' > /root/.gitconfig && \
    gosu ardupilot git config --global include.path /etc/ardupilot/gitconfig

# Config files (paths relative to build context = repo root)
COPY docker/bundled/config/supervisord.conf /etc/ardupilot/supervisord.conf
COPY docker/bundled/config/Caddyfile /etc/ardupilot/Caddyfile
COPY docker/bundled/config/remotes.json /etc/ardupilot/remotes.json
COPY docker/local/gitconfig-check.sh /usr/local/sbin/
COPY docker/bundled/config/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Copy custombuild app + builder (from submodule)
COPY --chown=ardupilot:ardupilot custombuild/ /app/custombuild/

# Override custombuild templates with custom versions
COPY --chown=ardupilot:ardupilot docker/templates/ /app/custombuild/web/templates/

# Copy admin service (app.py expects /app/templates and /app/static)
COPY --chown=ardupilot:ardupilot docker/admin/app.py /app/admin/
COPY --chown=ardupilot:ardupilot docker/admin/templates/ /app/admin/templates/
COPY --chown=ardupilot:ardupilot docker/admin/static/ /app/admin/static/
# Admin app.py has hardcoded /app/templates and /app/static paths
RUN ln -s /app/admin/templates /app/templates && \
    ln -s /app/admin/static /app/static

# Copy CLI tool (served for download)
COPY --chown=ardupilot:ardupilot ap-build /app/admin/ap-build

# Copy autotest service
COPY --chown=ardupilot:ardupilot docker/autotest/app.py /app/autotest/

# Set ownership on data directories
RUN chown -R ardupilot:ardupilot /data /app /workdir /var/log/supervisor

EXPOSE 8000

VOLUME ["/data"]

ENTRYPOINT ["/entrypoint.sh"]
CMD ["supervisord", "-c", "/etc/ardupilot/supervisord.conf"]
