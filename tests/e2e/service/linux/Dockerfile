# A Debian machine with systemd as PID 1, for the service-manager tier (CORE-E2E-28, 31,
# 32, 33). Built and run by tests/e2e/service/run_linux.sh; never installs anything on the
# host. The kickagents code is copied in at run time, not baked into the image.
FROM debian:12-slim
ENV DEBIAN_FRONTEND=noninteractive container=docker
RUN apt-get update \
 && apt-get install -y --no-install-recommends systemd systemd-sysv dbus dbus-user-session \
      libpam-systemd python3 procps ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && rm -f /etc/systemd/system/*.wants/* /lib/systemd/system/multi-user.target.wants/getty* \
 && systemctl mask systemd-firstboot.service systemd-udevd.service getty.target console-getty.service
STOPSIGNAL SIGRTMIN+3
CMD ["/lib/systemd/systemd"]
