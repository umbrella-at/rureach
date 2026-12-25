# A machine as a hoster gives it: systemd, curl, certificates. SUDO=1 adds sudo and an ordinary user.
ARG BASE=debian:12
FROM ${BASE}
ARG SUDO=0
ENV DEBIAN_FRONTEND=noninteractive container=docker
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends systemd systemd-sysv dbus curl ca-certificates iproute2 procps locales >/dev/null \
 && test -x /sbin/init \
 && if [ "$SUDO" = 1 ]; then apt-get install -y -qq --no-install-recommends sudo >/dev/null \
    && useradd -m -s /bin/bash -G sudo vps && echo 'vps ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/vps \
    && echo 'Defaults env_keep += "SSL_CERT_FILE"' > /etc/sudoers.d/rig; fi \
 && rm -rf /var/lib/apt/lists/* \
 && (systemctl mask systemd-resolved.service systemd-networkd.service getty@tty1.service >/dev/null 2>&1 || true)
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
