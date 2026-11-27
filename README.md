# of-ps

Private server for OverField. This tree is a fork of [byzp/of-ps](https://github.com/byzp/of-ps).

[中文介绍](./README_zh.md)

## What changed from the original

The original project is a Windows private server: compile `net.proto`, unpack `data.zip` into `resources`, run `python main.py`, and put mitmproxy in front of the official client. Login TLS is left off so that proxy can forward plain HTTP. Those pieces are still here.

This fork adds hosting and client-join behavior on top of that:

- **Admin panel on its own port.** `http://<host>:21110` (`OF_ADMIN_PORT`). It is not the game HTTP port `21000` and not the game TCP port `11033`. Sign in with an account listed in `admin.json`, using that account's game password. From the panel you can announce, send mail (pick items from `resources/item_id_names.tsv`), schedule console commands, kick, ban, mute, and run the same commands as the server console. `adminpanel` in the console prints the address.
- **Headless start.** Missing `tkinter` no longer stops the process. `python main.py --no-panel` (or `--headless`) skips the local control window.
- **Encrypted landing for remote players.** The game keeps talking to `127.0.0.1`. A landing process carries HTTP and game TCP to this server over TLS on port `21011` (`OF_RELAY_PORT`). The certificate is created on first start and pinned by the landing on first connect.
- **Optional game tunnel.** `server_options.json` can turn on a WireGuard split tunnel that binds only the game ports. Join from the launcher does not require it; the landing above is the path players use.
- **Login and HTTP hardening.** Passwords are PBKDF2 hashes, login tokens rotate, and attempts are rate-limited. CORS is an allowlist. Photo uploads accept image bytes (size-capped) and are served back with an image content type. Repeat views are cached in memory. `PhotoWall_Photo_Pattern` in the data tables is `3840`, `2160`, `100` so new photos are not forced down to 320×180 at quality 50. That table lives in `resources/data`, which is not committed; keep the change when you refresh `data.zip`.
- **Plaza likes.** Entering a plaza sends the owner's name, the like total, and how many likes you have left for that owner. The daily budget (`HomeLikesNum`, default 10) is counted per plaza owner. Liking one plaza does not spend the likes for another.
- **Gacha banner rotation.** Config Manager flag `GACHA_BANNER_ROTATE` (off by default). When on, two different limited banners replace the fixed event balls for the month. Next month's pair skips those two when other banners exist. Permanent banners stay.
- **Versioned update document.** `GET /Packages/ForceUpdateConfig.json` returns channel entries whose versions match the client and this server, with empty skip URLs, instead of sending players to a store.
- **HttpDNS.** `GET/POST /resolve` answers official hostnames with this server's reachable address.
- **Rewards.** A claimed reward that fails to grant is rolled back, so the claim is not consumed.
- **Roles and extra commands.** `admin` > `mod` > `player`. Admins are `admin.json`. Mods can be set in game. Added commands include `mail`, `announce`, `ban`, `unban`, `mute`, `unmute`, `setrole`, and `find`.
- **Packet trace.** While `PACKET_TRACE_ENABLED` is on, decoded game packets are appended under `.of-packet-trace/` (gitignored). `OF_PACKET_TRACE_DIR` overrides the folder.

## Deployment

### 1. Install Protocol Buffers

Compile `proto/net.proto` with `protoc`:

```bash
cd proto
protoc net.proto --python_out .
```

`cfg.proto` is only for asset conversion.

### 2. Download resources

Download the latest `data.zip` from the [upstream releases](https://github.com/byzp/of-ps/releases) and extract it into `resources/`. Field names in that zip match this code. After extracting, set `PhotoWall_Photo_Pattern` in `resources/data/GlobalConfig.json` to `3840`, `2160`, `100` if you want full-size photos.

`resources/data` and `resources/assets` are gitignored.

### 3. Install dependencies

Python 3.10 or newer.

```bash
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\Activate.ps1
pip install -r requirements-server.txt
pip install -r requirements-client.txt
```

### 4. Start the server

```bash
python main.py --no-panel
```

Leave the window open. Game HTTP is `21000`. Game TCP is `11033`. The admin panel is `21110`. The encrypted landing is `21011`.

Useful environment variables: `OF_HTTP_PORT`, `OF_GAME_PORT`, `OF_ADMIN_PORT`, `OF_ADMIN_HOST`, `OF_RELAY_PORT`, `OF_GATE_IP`.

Copy `admin.json` into place and list admin accounts by `username` and `uuid` before using the panel. `server_options.json` is created from defaults on use and is not committed.

### 5. Client

On Linux, the launcher next to this folder patches the client and, for a remote server, starts the local landing. mitmproxy plus `Redirect.py` is still the upstream Windows path:

```bash
mitmdump --mode local:launcher.exe,PCSDKUI.exe,QtWebEngineProcess.exe,ZFGameBrowser.exe --set connection_strategy=lazy -s ./Redirect.py
```

Install the mitmproxy CA from `mitm.it` if you use that proxy. Do not turn login TLS on while `Redirect.py` is forwarding plain HTTP to this process.

## Console commands

`help` in the server console prints the full list. Targets are `me`, `all`, or a player id.

```
give me gold 100
mail all 108 100 | Maintenance Reward | Thanks for waiting.
announce Server maintenance in 10 minutes.
ban 1000001 2h Griefing
mute 1000001 30m Spam
save
adminpanel
stop
```

## Optional interconnection

To link two servers over KCP:

```bash
python utils/kcp/setup.py build_ext --inplace
```

If links drop often, raise `KCP_MINRTO` in `utils/kcp/_kcp.c` and rebuild.
