FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
ARG APT_MIRROR=""
ARG CHROME_VERSION=""
ARG CHROME_DEB_URL="https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
ARG CHROME_DEB_SHA256=""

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
        dbus \
        dbus-x11 \
        fonts-liberation \
        fonts-noto-cjk \
        locales \
        openbox \
        procps \
        python3 \
        python3-aiohttp \
        tigervnc-common \
        tigervnc-standalone-server \
        tigervnc-tools \
        tini \
        x11-xserver-utils \
        xrdp; \
    locale-gen zh_CN.UTF-8 en_US.UTF-8; \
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
    rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    if getent passwd 1000 >/dev/null 2>&1; then \
        existing_user="$(getent passwd 1000 | cut -d: -f1)"; \
        if [ "${existing_user}" != "browser" ]; then \
            usermod -l browser -d /home/browser -m "${existing_user}"; \
        fi; \
    else \
        useradd -m -u 1000 -s /bin/bash browser; \
    fi; \
    if getent group 1000 >/dev/null 2>&1; then \
        existing_grp="$(getent group 1000 | cut -d: -f1)"; \
        if [ "${existing_grp}" != "browser" ]; then \
            groupmod -n browser "${existing_grp}"; \
        fi; \
    else \
        groupadd -g 1000 browser; \
    fi; \
    usermod -g 1000 browser; \
    install -d -m 0700 -o 1000 -g 1000 /data /data/profile /data/inbox /data/raw /home/browser/.config/openbox; \
    install -d -m 0755 /var/run/dbus /var/run/xrdp /usr/local/lib/medcare-browser; \
    if [ ! -f /etc/xrdp/rsakeys.ini ]; then \
        xrdp-keygen xrdp /etc/xrdp/rsakeys.ini; \
    fi

COPY xrdp.ini /etc/xrdp/xrdp.ini
COPY openbox-rc.xml /etc/xdg/openbox/rc.xml
COPY openbox-rc.xml /home/browser/.config/openbox/rc.xml
COPY cdp_proxy.py /usr/local/lib/medcare-browser/cdp_proxy.py
COPY entrypoint.sh /usr/local/bin/entrypoint.sh

RUN chown 1000:1000 /home/browser/.config/openbox/rc.xml && \
    chmod 0644 /etc/xrdp/xrdp.ini /etc/xdg/openbox/rc.xml /home/browser/.config/openbox/rc.xml /usr/local/lib/medcare-browser/cdp_proxy.py && \
    chmod 0755 /usr/local/bin/entrypoint.sh

ENV LANG=zh_CN.UTF-8 \
    LC_ALL=zh_CN.UTF-8 \
    DISPLAY=:99 \
    SCREEN_RES=1920x1080 \
    RDP_PASS_FILE=/run/medcare-browser/rdp-password

EXPOSE 3389 9223

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
