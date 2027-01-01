# syntax=docker/dockerfile:1

FROM debian:trixie-slim

ARG TARGETARCH

# Everything runs natively, except for WiFiman's daemon, which only exists for
# amd64. Elsewhere, it runs under qemu's user mode, with amd64's C library.
# Only the daemon: qemu can't do the kernel calls that wg and iptables use, so
# those must be native.
#
# procps: the daemon stops the tunnel unless `ps` finds a process named
# wifiman-desktop (the UI).
RUN if [ "$TARGETARCH" != amd64 ]; then \
      dpkg --add-architecture amd64; \
      emulation="qemu-user libc6:amd64"; \
    fi \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates conntrack iproute2 iptables patch procps python3 python3-aiohttp python3-watchfiles \
      tini wireguard-tools $emulation \
 && rm -rf /var/lib/apt/lists/*

# The wg-quick patches (MTU and LAN-only routing), pinned to a commit. Changing
# it makes existing volumes download and patch WiFiman Desktop again.
ENV TELEPORT_MTU_FIX_COMMIT=cb4f441ed945e3f1a1648b176173c2824cf36702
ADD https://github.com/snoack/teleport-mtu-fix.git#${TELEPORT_MTU_FIX_COMMIT} \
    /usr/share/teleport-headless/teleport-mtu-fix

# The WiFiman Desktop version to download from Ubiquiti on first start. Here,
# after the package installation, so that changing it doesn't redo that.
ENV WIFIMAN_VERSION=1.3.3

COPY LICENSE /usr/share/teleport-headless/
COPY teleport.py /usr/local/bin/teleport
COPY shims/ /usr/local/sbin/

# The daemon keeps its state next to its binaries, and needs a machine ID, so
# both live in the /data volume.
RUN ln -s /data/wifiman-desktop /usr/lib/wifiman-desktop \
 && rm -f /etc/machine-id && ln -s /data/machine-id /etc/machine-id

VOLUME /data

HEALTHCHECK --interval=30s --timeout=30s --start-period=5m \
    CMD ["teleport", "status", "--quiet"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["teleport", "run"]
