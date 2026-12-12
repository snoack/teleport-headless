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

1. Choose how the tunnel is going to be used, and follow the section for it to adapt [`compose.yaml`](compose.yaml):

   | Who uses the tunnel                         | Setup                             | What sends traffic to it |
   |---------------------------------------------|-----------------------------------|--------------------------|
   | Other devices on your network               | [Gateway](#gateway) (macvlan)     | A route on your router   |
   | Only other containers                       | [Shared network](#shared-network) | Nothing to configure     |
   | Only the Docker host itself (e.g. a laptop) | [Bridge network](#bridge-network) | A route on the host      |

   Host networking isn't supported.

2. Start the container, create a Teleport invite link in UniFi Network, and pair the container with it:
   ```
   docker compose up -d
   docker compose exec teleport teleport pair https://teleport.ui.link/...
   ```
   Invite links only work once, so create a new one for each pairing. Pairing again replaces the previous pairing.

The container keeps its pairing in `./data`, and reconnects on its own.

Teleport's DNS servers aren't applied, so the site's host names are resolved through your own DNS (e.g. static DNS
records on your router). The DNS server that the container itself uses must not be in the site's networks, or the
container can't reconnect.

### Gateway

The container gets its own address on your network, and your router sends traffic for the site there. This is what
`compose.yaml` is set up for. It needs a wired network interface, since Wi-Fi doesn't accept a second MAC address.

1. In `compose.yaml`, adjust the `lan` network, and give the container a free address outside your router's DHCP range.
2. On your router, add a static route for each of the site's networks, with the container's address as the gateway.

If devices on other subnets than the container's (e.g. VLANs) should use the tunnel, too, set
[`LAN_ROUTES`](#lan_routes).

If the Docker host, or other containers on it, should use the tunnel, too, give the host its own macvlan interface, with
another free address, and route the site's networks through that. Otherwise, the host can't reach a macvlan container:

```
ip link add teleport-shim link eth0 type macvlan mode bridge
ip addr add 192.168.50.4/32 dev teleport-shim
ip link set teleport-shim up
ip route add 192.168.1.0/24 via 192.168.50.5 dev teleport-shim onlink
```

These commands don't persist across reboots. To make the setup permanent, configure the same in whatever manages the
host's network, e.g. with `nmcli` for NetworkManager (the default on Raspberry Pi OS).

### Shared network

Other containers use the tunnel by sharing this container's network. In `compose.yaml`, remove `networks` from the
service, and replace the `lan` network:

```yaml
services:
  teleport:
    # ...
    environment:
      LAN_ROUTES: 192.168.1.0/24

  app:
    # ...
    network_mode: service:teleport

networks:
  default:
    ipam:
      config:
        - subnet: 172.31.251.0/28
```

- Leave out [`LAN_ROUTES`](#lan_routes) if the other containers' internet traffic should use the tunnel, too. It still
  bypasses the tunnel while it's down.
- Keep the subnet small: the daemon probes every address of its networks.
- Publish the other containers' ports on the `teleport` service.
- When the `teleport` container restarts, restart the containers that share its network, too. They have no network until
  then.

### Bridge network

The Docker host reaches the site through the container. This also works on Wi-Fi. In `compose.yaml`, replace the
container's address and the `lan` network:

```yaml
services:
  teleport:
    # ...
    networks:
      lan:
        ipv4_address: 172.31.251.2

networks:
  lan:
    ipam:
      config:
        - subnet: 172.31.251.0/28
```

Keep the subnet small: the daemon probes every address of its networks. Then, on the host, add a route for each of the
site's networks:

```
ip route add 192.168.1.0/24 via 172.31.251.2 metric 1000
```

The metric is optional: it lets a direct route win while you're at the site. The route doesn't persist across reboots.
Don't use the container as the host's default gateway: the tunnel's own traffic would be routed back into it.

### `LAN_ROUTES`

The site's networks (IPv4, separated by commas), to only use the tunnel for those. Without it, everything that the
container sends outside its own subnet uses the tunnel, including replies to devices on other subnets.

It's usually not needed for a gateway or a bridge network, where the route on your router or host already decides what
goes through the tunnel.

## License

[GPL-3.0-or-later](LICENSE). WiFiman Desktop isn't part of this project or its image: it's downloaded from Ubiquiti
on first start, under Ubiquiti's terms.
