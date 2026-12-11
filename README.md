# teleport-headless

Runs [UniFi Teleport](https://help.ui.com/hc/en-us/articles/5246403561495) headless in a Docker container that acts as a
gateway to a remote UniFi site. Devices on your network reach the site through it, without a Teleport client of their
own, and without sending the rest of their traffic through the site.

## Requirements

- Docker with Compose, on amd64 or arm64.
- The WireGuard kernel module on the host (included in most kernels, including Raspberry Pi OS).
- On arm64: a kernel with 4 KB memory pages (check with `getconf PAGESIZE`). A Raspberry Pi 5 uses 16 KB pages by
  default: add `kernel=kernel8.img` to `/boot/firmware/config.txt` and reboot.

## Setup

1. Adapt [`compose.yaml`](compose.yaml) to your network, set `LAN_ROUTES` to the remote site's networks, and start it.
2. In UniFi Network, create a Teleport invite link, and pair the container with it:
   ```
   docker compose exec teleport teleport pair https://teleport.ui.link/...
   ```
   Invite links only work once, so create a new one for each pairing. Pairing again replaces the previous pairing.
3. On your router, add a static route for each of the site's networks, with the container's address as the gateway.

The container keeps its pairing in `./data`, and reconnects on its own.

## Networking

Other devices use the container as their gateway, so it needs an address they can reach. The sample `compose.yaml`
gives it its own address on the LAN with a macvlan network, which needs a wired interface.

A macvlan container can't be reached from its own host. To use the tunnel from the Docker host itself, or from other
containers, either give the host its own macvlan interface on the same port, with a route for the site's networks
through the container, or put the container on a bridge network instead (see the alternative in `compose.yaml`).

Teleport's DNS servers aren't applied, so devices resolve the site's host names through your own DNS (e.g. static DNS
records on your router).

## License

[GPL-3.0-or-later](LICENSE). WiFiman Desktop isn't part of this project or its image: it's downloaded from Ubiquiti
on first start, under Ubiquiti's terms.
