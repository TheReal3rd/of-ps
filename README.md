# of-ps

Private server for OverField **1.0.9** global (build `ef00bcd296e82ea4ebeeced2acc8d6e0`, Unity **2021.3.45f2**). Resource package `2026-10-24-12-00-58_2026-11-23-15-53-19`. This tree is a fork of [byzp/of-ps](https://github.com/byzp/of-ps). Game data in `resources/` still comes from that project's releases. Do not mix in data from other builds.

Python 3.10 or newer. From this directory:

```bash
python -m venv venv
venv/bin/pip install -r requirements-server.txt
venv/bin/python main.py
```

`proto/net_pb2.py` is generated with `protoc` from `proto/net.proto` when it is missing. `python main.py --no-panel` skips the local control panel. The launcher in the parent folder starts the process for host mode.

Default ports, all over plain TCP or HTTP unless noted:

| Port | Use |
| --- | --- |
| 21000 | HTTP dispatch, login, photos, and client resources |
| 11033 | Game |
| 21011 | TLS landing. Joiners reach the two ports above through this |
| 21110 | Admin panel. Not a game port |

`server_options.json` and `admin.json` are created on first start when they are missing. They are not committed.

## Differences from the original

Original join path is mitmproxy (`Redirect.py`) on the player PC. This fork does not use that.

- Remote players use the launcher landing. Their game stays on `127.0.0.1`. Traffic to this host is TLS on port `21011`, then forwarded to local HTTP and game ports. The relay certificate is created under `data/relay/` on first use.
- Login replies (`1002`, `1004`, `1006`) and ping replies (`1008`) keep sequence 0, as upstream does. Login and ping run on the receive thread. Every other packet on a connection is answered in arrival order, so one reply cannot pass another.
- A resumed login (`is_reconnect`) is rejected. The client opens a new login instead of replaying the previous socket's sequence.
- New accounts can be created with a username and password while email login is off. New characters start in the tutorial scene (`100`) until that gate is cleared.
- Admin commands, announcements, schedules, mail, and player actions are on port `21110`.
- `/give all` grants bag items, then unlocks every chat sticker and every emote.
- Photos are stored and served at their original size from `/cn_prod_main`.
- Two gacha-ball machines are chosen for the current calendar month. Their open time is local midnight on the 1st and their close time is local midnight on the next 1st. The launcher downloads that banner. A scheduled `reboot` at the month change pushes the new window to players who are still online, then restarts the server. Plaza likes are controlled from `server_options.json`. A JSON log is written by default to `logs/YYYY-MM-DD-log.json`.
- TLS for the HTTP login port stays off unless `server_options.json` turns it on. Game files are not given HTTPS URLs.

## Layout

```
main.py              process entry
config.py            ports, versions, gameplay constants
handlers/            one module per game packet
http_server/         dispatch, login, photos, resources
network/             game TCP, packet order, relay
proto/               net.proto and generated Python
server/              scene state and notices
utils/               accounts, commands, admin panel, options
tools/               maintenance scripts
resources/           game data from the upstream release
data/relay/          TLS landing certificate (created locally)
logs/                debug log when debug mode is on
```

Live files stay out of git: `player.db`, `server_options.json`, `admin.json`, certificates, photos, and logs.
