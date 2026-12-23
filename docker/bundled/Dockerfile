# The bundled server: CustomBuild (firmware builds) + Redis, the admin UI, the
# SITL autotest service and Caddy in one x86-64 container.
#
# The base keeps the ARM cross toolchain CustomBuild needs. It is pinned by
# digest, every pip package under /usr/local is pinned in requirements.txt, and
# the image manifest records the rest (docker/local/determinism/README.md,
# "Image pins").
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
    /var/log/supervisor \
    /etc/ardupilot

# Copy config files (paths relative to build context = repo root)
COPY docker/bundled/config/supervisord.conf /etc/ardupilot/supervisord.conf
COPY docker/bundled/config/Caddyfile /etc/ardupilot/Caddyfile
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

# Allow ardupilot user to run mount/umount for overlay fs (autotest worktrees)
RUN echo 'ardupilot ALL=(root) NOPASSWD: /bin/mount, /bin/umount' > /etc/sudoers.d/ardupilot-overlay

# Mark data dirs as safe for git (ownership may differ between host and container)
RUN git config --global --add safe.directory /data/autotest-workdir/ardupilot && \
    git config --global --add safe.directory /data/custombuild-base/ardupilot && \
    git config --global --add safe.directory /data/shared-ardupilot && \
    git config --global --add safe.directory /workdir/ardupilot
# Copy global gitconfig to ardupilot user too
RUN cp /root/.gitconfig /home/ardupilot/.gitconfig && chown ardupilot:ardupilot /home/ardupilot/.gitconfig

# Set ownership on data directories
RUN chown -R ardupilot:ardupilot /data /app /workdir /var/log/supervisor

EXPOSE 8000

VOLUME ["/data"]

ENTRYPOINT ["/entrypoint.sh"]
CMD ["supervisord", "-c", "/etc/ardupilot/supervisord.conf"]
