# syntax=docker/dockerfile:1
# Unified Zero-PHI MedCare CPU Container
#   - Target `core`:       Pure-CPU engine (36 MCP tools) + offline PDF intake + 8088 LAN reports
#   - Target `all-in-one`: Adds TigerVNC Xvnc + Openbox + xrdp (:3389, default medcare/medcare)
#                          + official Google Chrome + localhost CDP proxy (127.0.0.1:9223) + Playwright client

FROM ubuntu:24.04 AS core

ARG DEBIAN_FRONTEND=noninteractive
ARG APT_MIRROR=""

RUN set -eux; \
    if [ -n "${APT_MIRROR}" ]; then \
        if [ -f /etc/apt/sources.list.d/ubuntu.sources ]; then \
            sed -i "s|http://archive.ubuntu.com/ubuntu/|${APT_MIRROR%/}/|g; s|http://security.ubuntu.com/ubuntu/|${APT_MIRROR%/}/|g" /etc/apt/sources.list.d/ubuntu.sources; \
        elif [ -f /etc/apt/sources.list ]; then \
            sed -i "s|http://archive.ubuntu.com/ubuntu/|${APT_MIRROR%/}/|g; s|http://security.ubuntu.com/ubuntu/|${APT_MIRROR%/}/|g" /etc/apt/sources.list; \
        fi; \
    fi; \
    apt-get update -qq; \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        fonts-noto-cjk \
        git \
        locales \
        openssh-client \
        passwd \
        poppler-utils \
        procps \
        python3 \
        python3-pip \
        python3-venv \
        tini \
        util-linux; \
    locale-gen zh_CN.UTF-8 en_US.UTF-8; \
    rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    if getent group 1000 >/dev/null 2>&1; then \
        existing_grp="$(getent group 1000 | cut -d: -f1)"; \
        if [ "${existing_grp}" != "medcare" ]; then \
            groupmod -n medcare "${existing_grp}"; \
        fi; \
    else \
        groupadd -g 1000 medcare; \
    fi; \
    if getent passwd 1000 >/dev/null 2>&1; then \
        existing_user="$(getent passwd 1000 | cut -d: -f1)"; \
        if [ "${existing_user}" != "medcare" ]; then \
            usermod -l medcare -d /home/medcare -m "${existing_user}"; \
        fi; \
    else \
        useradd -m -u 1000 -g 1000 -s /bin/bash medcare; \
    fi; \
    usermod -g 1000 -G "" medcare; \
    if ! id -u browser >/dev/null 2>&1; then \
        useradd -o -u 1000 -g 1000 -M -d /home/medcare -s /bin/bash browser; \
    fi; \
    install -d -m 0755 -o 0 -g 0 /opt/medcare /data /run/medcare; \
    install -d -m 0700 -o 1000 -g 1000 \
        /data/cases /data/reports \
        /home/medcare \
        /home/medcare/.config \
        /home/medcare/.cache \
        /home/medcare/.local/share; \
    ln -sfn /home/medcare /home/browser; \
    chown -hR 1000:1000 /home/medcare /home/browser

COPY requirements.txt /opt/medcare/requirements.txt
RUN set -eux; \
    python3 -m venv /opt/medcare/.venv; \
    /opt/medcare/.venv/bin/python -m pip install --no-cache-dir --upgrade pip; \
    /opt/medcare/.venv/bin/python -m pip install --no-cache-dir -r /opt/medcare/requirements.txt; \
    /opt/medcare/.venv/bin/python -m pip check

COPY bin /opt/medcare/bin
COPY src /opt/medcare/src
COPY plugins /opt/medcare/plugins
COPY scripts /opt/medcare/scripts
COPY templates /opt/medcare/templates
COPY .devin/skills /opt/medcare/.devin/skills
COPY pyproject.toml LICENSE THIRD_PARTY_NOTICES.md AGENTS.md CHANGELOG.md README.md README.zh-CN.md /opt/medcare/

RUN set -eux; \
    chmod -R u=rwX,go=rX \
        /opt/medcare/bin \
        /opt/medcare/src \
        /opt/medcare/plugins \
        /opt/medcare/scripts \
        /opt/medcare/templates \
        /opt/medcare/.devin \
        /opt/medcare/pyproject.toml \
        /opt/medcare/requirements.txt \
        /opt/medcare/LICENSE \
        /opt/medcare/THIRD_PARTY_NOTICES.md \
        /opt/medcare/AGENTS.md \
        /opt/medcare/CHANGELOG.md \
        /opt/medcare/README.md \
        /opt/medcare/README.zh-CN.md; \
    chmod 0755 \
        /opt/medcare \
        /opt/medcare/bin/medcare \
        /opt/medcare/scripts/container-entrypoint.sh \
        /opt/medcare/scripts/medcare-lan-reports.py; \
    printf '#!/usr/bin/env bash\nexec /opt/medcare/bin/medcare "$@"\n' > /usr/local/bin/medcare; \
    chmod 0755 /usr/local/bin/medcare; \
    printf 'core\n' > /etc/medcare-image-target; \
    chmod 0644 /etc/medcare-image-target

WORKDIR /data

ENV LANG=zh_CN.UTF-8 \
    LC_ALL=zh_CN.UTF-8 \
    HOME=/home/medcare \
    XDG_CONFIG_HOME=/home/medcare/.config \
    XDG_CACHE_HOME=/home/medcare/.cache \
    MEDCARE_CONTAINER=1 \
    MEDCARE_PYTHON=/opt/medcare/.venv/bin/python \
    PYTHONPATH=/opt/medcare/src \
    PATH="/opt/medcare/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

VOLUME ["/data/cases", "/data/reports"]
EXPOSE 8088

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/medcare/scripts/container-entrypoint.sh"]


FROM core AS all-in-one

ARG APT_MIRROR=""
ARG CHROME_VERSION=""
ARG CHROME_DEB_URL="https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
ARG CHROME_DEB_SHA256=""
ARG INSTALL_PLAYWRIGHT_CLIENT="1"

RUN set -eux; \
    apt-get update -qq; \
    apt-get install -y --no-install-recommends \
        dbus \
        dbus-x11 \
        fonts-liberation \
        openbox \
        openssl \
        python3-aiohttp \
        tigervnc-common \
        tigervnc-standalone-server \
        tigervnc-tools \
        x11-xserver-utils \
        xrdp; \
    if [ -n "${CHROME_VERSION}" ]; then \
        eff_url="https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable/google-chrome-stable_${CHROME_VERSION}_amd64.deb"; \
    else \
        eff_url="${CHROME_DEB_URL}"; \
    fi; \
    curl -fsSL "${eff_url}" -o /tmp/google-chrome.deb; \
    if [ -n "${CHROME_DEB_SHA256}" ]; then \
        echo "${CHROME_DEB_SHA256}  /tmp/google-chrome.deb" | sha256sum -c -; \
    fi; \
    apt-get install -y --no-install-recommends /tmp/google-chrome.deb; \
    rm -f /tmp/google-chrome.deb; \
    rm -rf /var/lib/apt/lists/*; \
    if [ "${INSTALL_PLAYWRIGHT_CLIENT}" = "1" ]; then \
        /opt/medcare/.venv/bin/python -m pip install --no-cache-dir -r /opt/medcare/plugins/browser/requirements-browser-client.txt; \
        /opt/medcare/.venv/bin/python -m pip check; \
    fi; \
    install -d -m 0755 /var/run/dbus /var/run/xrdp /run/medcare-browser /usr/local/lib/medcare-browser; \
    install -d -m 0700 -o 1000 -g 1000 \
        /home/medcare/.config/openbox \
        /home/medcare/.config/google-chrome \
        "/home/medcare/.config/google-chrome/Crash Reports" \
        /home/medcare/.pki; \
    cp /opt/medcare/plugins/browser/image/xrdp.ini /etc/xrdp/xrdp.ini; \
    cp /opt/medcare/plugins/browser/image/openbox-rc.xml /etc/xdg/openbox/rc.xml; \
    cp /opt/medcare/plugins/browser/image/openbox-rc.xml /home/medcare/.config/openbox/rc.xml; \
    cp /opt/medcare/plugins/browser/image/cdp_proxy.py /usr/local/lib/medcare-browser/cdp_proxy.py; \
    chmod 0644 /etc/xrdp/xrdp.ini /etc/xdg/openbox/rc.xml /home/medcare/.config/openbox/rc.xml /usr/local/lib/medcare-browser/cdp_proxy.py; \
    chown -hR 1000:1000 /home/medcare /home/browser; \
    rm -f \
        /etc/xrdp/rsakeys.ini \
        /etc/xrdp/key.pem \
        /etc/xrdp/cert.pem \
        /etc/ssl/private/ssl-cert-snakeoil.key \
        /etc/ssl/certs/ssl-cert-snakeoil.pem; \
    find /etc/ssl/certs -maxdepth 1 -lname '*snakeoil*' -delete; \
    if find /etc/xrdp /etc/ssl/private \( -type f -o -type l \) \( -name 'rsakeys.ini' -o -name '*.key' -o -name 'key.pem' -o -name 'cert.pem' \) | grep -q .; then \
        echo "FATAL: baked RDP/TLS private key or certificate artifact remained in image layer" >&2; \
        exit 1; \
    fi; \
    printf 'all-in-one\n' > /etc/medcare-image-target; \
    chmod 0644 /etc/medcare-image-target

ENV DISPLAY=:99 \
    SCREEN_RES=1920x1080

EXPOSE 8088 3389

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/medcare/scripts/container-entrypoint.sh"]
