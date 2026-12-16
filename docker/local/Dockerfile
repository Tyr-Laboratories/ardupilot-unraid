# Single-machine replica of the bundled server's SITL autotest service, for a
# developer workstation. Builds natively on Apple Silicon (linux/arm64) and on
# x86-64.
#
# Same OS and toolchain generation as the bundled image's base
# (ardupilot/ardupilot-dev-chibios:v0.1.5 = Ubuntu 22.04: gcc 11.4, Python 3.10,
# glibc 2.35), and the Python package versions the bundled server ran
# (pymavlink 2.4.49, MAVProxy 1.8.74, pexpect 4.9.0). That base image is
# published for x86-64 only, hence this separate recipe.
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

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential ccache g++ gawk git make wget curl ca-certificates rsync \
        python3 python3-dev python3-pip python3-setuptools python3-wheel \
        libtool libxml2-dev libxslt1-dev pkg-config lsb-release tzdata \
        procps psmisc xterm sudo openssh-client supervisor gosu \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m pip install --no-cache-dir \
        fastapi==0.104.1 uvicorn==0.40.0 pydantic==2.5.0 httpx \
        pymavlink==2.4.49 MAVProxy==1.8.74 pexpect==4.9.0 ptyprocess \
        empy==3.3.4 future lxml pyserial numpy pyparsing psutil \
        geocoder dronecan wsproto tabulate pyyaml

# Dev tools for the determinism dev loop (docker/local/determinism/devbox.sh),
# pinned: astyle, then pytest and flake8 (the fork's pre-commit rev) with
# their dependencies.
RUN apt-get update && apt-get install -y --no-install-recommends \
        astyle=3.1-2build1 \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m pip install --no-cache-dir \
        pytest==8.3.5 flake8==7.3.0 mock==5.2.0 iniconfig==2.3.1 mccabe==0.7.0 \
        packaging==26.4 pluggy==1.7.0 pycodestyle==2.14.0 pyflakes==3.4.0 tomli==2.5.0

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
RUN gosu ardupilot git config --global --add safe.directory '*' && \
    gosu ardupilot git config --global protocol.file.allow always && \
    gosu ardupilot git config --global --add url./host/extpos/.git/modules/modules/mavlink.insteadOf https://github.com/jack7169/mavlink && \
    gosu ardupilot git config --global --add url./host/extpos/.git/modules/modules/mavlink.insteadOf https://github.com/jack7169/mavlink.git && \
    gosu ardupilot git config --global --add url./host/extpos/.git/modules/modules/DroneCAN/DSDL.insteadOf https://github.com/jack7169/DSDL && \
    gosu ardupilot git config --global --add url./host/extpos/.git/modules/modules/DroneCAN/DSDL.insteadOf https://github.com/jack7169/DSDL.git && \
    gosu ardupilot git config --global --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf https://github.com/jack7169/ && \
    gosu ardupilot git config --global --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf git@github.com:jack7169/

COPY docker/local/supervisord.conf /etc/ardupilot/supervisord.conf
COPY docker/local/entrypoint.sh /entrypoint.sh
COPY --chown=ardupilot:ardupilot docker/autotest/app.py /app/autotest/
RUN chmod +x /entrypoint.sh && \
    chown -R ardupilot:ardupilot /data /app /var/log/supervisor

EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
CMD ["supervisord", "-c", "/etc/ardupilot/supervisord.conf"]
