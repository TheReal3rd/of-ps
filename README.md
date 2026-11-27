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

## Gameplay fixes versus upstream

Upstream handlers often answered the packet but left the client UI stuck, charged the wrong cost, or wrote a flag the next login could not read. The fixes below are in the handlers and trackers, not only in the admin tools.

**Login, tutorial, and plaza**

- Login always returns to the plaza (`9999`). Garden Day (`1`) no longer sticks as the spawn scene. The last plaza channel is restored.
- Leaving the windmill tutorial (`id` 9) clears the tutorial gate before the heavy reward grant, and the reply is sent first. Upstream could block that response for 10–25 seconds and drop the player back into scene `100` on reconnect.
- Joining another player's plaza works when the client sends only `target_player_label` and `scene_id` 0. Open-world channels stay on channel `1`, so a player is not stranded on a private channel.
- Banned accounts are rejected before the session attaches. A second login kicks the previous session. Mute is applied again after login so chat stays blocked.
- Unlock tip panels (umbrella, glide, double jump, and similar) are marked seen after the first notice, so login does not reopen every tip.

**Quests and commissions**

- Accepting a commission pushes `QuestNotice` before progress advances, so the board shows it as accepted.
- Claim requires the quest to be completed. Old rows that were marked finished without a claim are repaired first. The official transition is Completed, then Finish after the reward.
- Daily quests keep the same roll for the rest of the day and top up to the configured count. The client gets the day-bonus slots it expects on `QuestNotice`.

**Characters, fashion, and actions**

- Appearance updates apply only the fields the client sent. An equipped vehicle is copied onto the scene player so the ride UI appears.
- Dye uses the private-server cost (default 1) instead of wiping a stack at the official cost of 5. Fixed dyes keep their color. Saving a dye grows the scheme list and refreshes the worn piece.
- Multiplayer emotes accept the live client's status values, check intimacy, and tell both players to play the animation. A decline is sent back to the requester.
- Vehicle seats are stored and replayed on the next scene load, the same way chairs already were.

**Life skills and fishing**

- Life-skill study can be force-finished without a follow-up notice that restarts the cooldown on the client. The response lists every owned skill so the client replaces its local copy.
- A new life level cannot start while the previous study timer is still running, unless the player pays to skip it.
- Fishing checks bait and stamina first, returns immediately, and only removes bait when a catch succeeds. Cancelling a cast does not still grant that cast's loot.

**Achievements, Master track, and shops**

- Achievement dates come from real finish times. Old rows that stored `1` as a boolean no longer show up as a fake date.
- Salvager Master unlock is one purchase. The character flag is set before `buy_times`, and a crash mid-buy no longer leaves the shop "already bought" while the track stays locked. Shop info heals that stuck state.
- Master rewards roll back the claim if the grant fails. The character card is refreshed so the reward index matches.
- Items granted with `give all` still register as abilities. Login does not treat that bag as permission to skip the tutorial.

**Gacha balls, chests, photos, and chat**

- Gacha-ball (activity turntable) pulls charge the discounted price, and only for pulls that succeed. A 10-pull that runs out of coins does not keep the cost of the pulls that did not happen. Emptying the theme grants the remaining slots.
- Pity is reported for special and guarantee banners, not only banners that have a guarantee pool id.
- Opened chests always drop something.
- Photo uploads store the original bytes and answer the CDN request as an image, including the thumbnail URL.
- Plaza likes name the owner and keep a separate daily budget for each owner.
- Chat commands are not broadcast as normal chat. A muted player can still use commands. Staff tags are shown to other players only. Chat history loads through `safe_pickle` instead of crashing on a bad blob.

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
