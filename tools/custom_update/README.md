# Custom remote-content updates for of-ps

Tooling and notes for hosting your **own** content updates (replaced or added
asset bundles, a bumped package version, optional code patch) on **your own**
of-ps instance. Nothing here talks to official servers; every URL the client
is told about is your private server.

Stdlib-only Python 3.10+ (no venv needed):

```bash
cd of-ps-main
python tools/custom_update/of_update.py info          # what does my server advertise?
python -m unittest discover -s tools/custom_update/tests
```

## 1. How the update pipeline works

The client (Unity/IL2CPP) uses **YooAsset** for remote content. A package
("`DefaultPackage`") is a manifest plus content-addressed bundle files.

```
client                           mitm / hosts / connect() hook            of-ps (http_server/server.py)
------                           -----------------------------            -----------------------------
POST /dispatch/client_hot_update ──► Redirect.py / patch_client.py ─────────► DispatchHandler.hot_update()
   ◄── { hotOssUrl, currentVersion, ... }                                        hotOssUrl      = <public_base>/Resources
                                                                                 currentVersion = Config.RES_VERSION
POST /dispatch/region_info       ──────────────────────────────────────────► DispatchHandler.region_info()
   ◄── { gate_tcp_ip/port, currentVersion, photo_share_cdn_url }
GET  <hotOssUrl>/<...>/PackageManifest_DefaultPackage*.{version,hash,bytes}
GET  <hotOssUrl>/<...>/<md5>.bundle                                          GET /Resources/{version}/{filename}
                                                                              -> resources/assets/<version>/<filename>
GET  /Packages/ForceUpdateConfig.json                                        -> resources/Packages/...
GET  /CodePatchTest/Assembly-CSharp.patch.bytes                              -> resources/CodePatchTest/...
```

Pieces in this repo:

| Piece | Where | Role |
|---|---|---|
| `hot_update()` | `http_server/handlers/dispatch_handler.py` | Returns `hotOssUrl` (always the local `/Resources`, never an official CDN) and `currentVersion` = `Config.RES_VERSION`. `ssServerUrl`, `payUrl` are local too. |
| `region_info()` | same file | Gate IP/port plus the **same** `currentVersion`. Keep them equal; both read `Config.RES_VERSION`. |
| `/Resources/{version}/{filename}` | `http_server/server.py` | Static file server rooted at `resources/assets/` (directory is created by you; it does not exist in a fresh checkout). Path-traversal checked. |
| `/Packages/{path}` | `http_server/server.py` | Stand-in for `cdn-of-global.inutan.com/Packages`. Only `ForceUpdateConfig.json` is used. Ships as `{"ChannelForceUpdateConfigs": []}` (nothing forced). |
| `/CodePatchTest/{path}` | `http_server/server.py` | Stand-in for the Volces `CodePatchTest` CDN. Empty by default (client logs "no data"). |
| `Config.RES_VERSION` | `config.py` | `"<base>_<package>"`, e.g. `2026-10-24-12-00-58_2026-11-23-15-53-19`. Now overridable with env `OF_RES_VERSION`. |
| `Config.RES_URL` | `config.py` | Built but **not used** by `dispatch_handler` (it derives `hotOssUrl` from `login_security.public_base_url()` instead). `OF_GATE_IP`, `OF_HTTP_PORT` and `login_security.ssl_enabled` therefore decide what clients are told. |
| `Redirect.py` (mitmproxy) | repo root of `of-ps-main` | Redirects any `*.inutan.com` host to `127.0.0.1:OF_HTTP_PORT`. `cdn-of.inutan.com` (the official resource CDN) is deliberately *excluded* (`rd_res = False`) because `hotOssUrl` already points at of-ps; flip `rd_res = True` only if you see a client still asking that host (it will be served from `resources/assets` too). `cdn-of-global` (Packages) and `cdn-photo-of` are redirected. |
| `patch_client.py`, `redir_connect.c`, `launch.sh` (workspace root) | | Client-side routing: Wine hosts entries for the CDN names, same-length URL rewrite in `global-metadata.dat` (incl. `CodePatchTest` HTTPS→HTTP), and an `LD_PRELOAD` `connect()` hook that sends public IPv4 :80/:443/:18881 traffic to of-ps. |

### Version strings

* `RES_VERSION = <base>_<package>`.
  * **base** (`2026-10-24-12-00-58`) equals the client's `OverField/version` file.
  * **package** (`2026-11-23-15-53-19`) equals `PackageManifest_DefaultPackage.version` and the
    `PackageVersion` inside the manifest. Custom updates bump this half.
* Format is `YYYY-MM-DD-HH-MM-SS`; `of_update.py new-version` prints one.
* The client caches manifests it has seen in
  `launcher_Data/yoo/DefaultPackage/ManifestFiles/PackageManifest_DefaultPackage_<pkg>.{bytes,hash}`
  and bundles in `.../CacheFiles/<hash[:2]>/<hash>/{__data,__info}`. Built-in copies live in
  `launcher_Data/StreamingAssets/yoo/DefaultPackage/<md5>.bundle`.

### What goes on the wire for a package version `V`

| File (under `resources/assets/<RES_VERSION>/`) | Content |
|---|---|
| `PackageManifest_DefaultPackage.version` | the string `V`, no newline |
| `PackageManifest_DefaultPackage_V.hash` | MD5 hex (32 chars) of the `.bytes` file |
| `PackageManifest_DefaultPackage_V.bytes` | YooAsset binary manifest, format `2.0.0` (see below) |
| `<file_hash>.bundle` | one per bundle; name = MD5 of the file, as listed in the manifest |

Bundles the client already has (built-in or cached, same hash) are not downloaded again, so an
update directory normally only needs the **changed/new** bundles.

### Manifest format (reverse-engineered, round-trip tested)

Little-endian; strings are `uint16 length + UTF-8`. Full spec in `yoo_manifest.py`.
Header: sign `0x00594F4F`, `"2.0.0"`, 3 flag bytes, `int32 name style`, build pipeline,
package name, package version. Then `int32 N` assets
(`address, asset_path, guid, tags[], int32 bundle_id`) and `int32 M` bundles
(`bundle_name, uint32 unity_crc, file_hash(md5), file_crc, int64 size, uint8 flags, tags[], int32 depend_ids[]`).

Checksums, verified against the real client files:

* `file_hash` = MD5 of the bundle file = its file name.
* `file_crc` = CRC32 of the file written as little-endian bytes in hex
  (CRC32 `0xF856DF87` → `"87df56f8"`).
* `.hash` file = MD5 of the manifest `.bytes`.
* `unity_crc` = Unity's own bundle CRC (`BuildPipeline.GetCRCForAssetBundle`). It cannot be computed
  outside Unity; `build` keeps the old value by default, or zeroes it with `--unity-crc zero`.

### ForceUpdateConfig / CodePatchTest

* `Packages/ForceUpdateConfig.json`: the client expects `{"ChannelForceUpdateConfigs": [...]}`.
  The per-entry schema is **not known** from this repo; leave the list empty. A non-empty list can
  make the client demand an app update.
* `CodePatchTest/Assembly-CSharp.patch.bytes`: an InjectFix (IFix) patch inside a UnityFS bundle
  (`tools/inspect_hotpatch.py` can dump one). Producing one needs Unity + the IFix toolchain for
  this exact client build; this repo only serves and inspects it.

### What is client-closed (assumptions)

* The exact URL the client builds from `hotOssUrl`. of-ps' route (`/Resources/{version}/{filename}`) and
  the repo's naming suggest `<hotOssUrl>/<currentVersion>/<file>`, which is what `build` stages. The
  server now logs every miss (`update CDN miss: /Resources/...`), so the first real request shows
  the true path. If it differs, move/alias the directory (`--alias`).
* When the client decides to re-fetch the manifest (it compares `currentVersion` with its cached
  package version). Bumping the package half of `RES_VERSION` is the intended trigger; if the client
  keeps using a cached manifest, delete that version's files from its `ManifestFiles/` folder.
* Bundles must be built with the same Unity version / scripting backend / shaders as the client.
  This tool packages bundles; it does not build them.

An existing example in this workspace: the client's `ManifestFiles` contains
`..._2026-11-24-18-31-00.bytes`, which differs from `..._2026-11-23-15-53-19.bytes` by exactly one
bundle (`...pbstaticconfigure.bundle`, 10 MB) plus the version string. `of_update.py diff` shows it.

## 2. Tool reference

`tools/custom_update/`

| File | Purpose |
|---|---|
| `of_update.py` | CLI (below) |
| `yoo_manifest.py` | manifest reader/writer + checksum helpers (importable) |
| `tests/test_yoo_manifest.py` | offline tests (round-trip, CRC encoding, `build`) |

Common options: `--client DIR` (default `../OverField`, auto-detected).

```text
info          advertised RES_VERSION/URLs, server dirs, client versions
init          create resources/assets, Packages/ForceUpdateConfig.json, CodePatchTest
inspect       manifest summary; --bundle NAME / --asset PATH to look things up
diff          changed/added/removed bundles and assets between two manifests
verify        every manifest bundle present in client/--dir with right size (--deep [--sample N]: md5+crc)
new-version   print a fresh package version
build         create a custom package version (see recipes)
check         validate staged files; --url http://host:port probes a running server
codepatch     stage a patch file into resources/CodePatchTest (+ --inspect)
```

## 3. Recipes

### A. Replace one asset bundle

```bash
cd of-ps-main
T=tools/custom_update/of_update.py

# find the bundle that holds an asset
python $T inspect ../OverField/launcher_Data/yoo/DefaultPackage/ManifestFiles/PackageManifest_DefaultPackage_2026-11-23-15-53-19.bytes \
    --asset UIAvatarTipsCharacterModelManager

# build version V from the client's installed manifest + your bundle
python $T build --replace assets_resbundle_ui_ui_asset_avatartipscharactermodel.bundle=/path/to/my.bundle
#   -> resources/assets/<base>_<new-version>/ with manifest, .hash, .version, <md5>.bundle
#   -> prints the OF_RES_VERSION line to use

OF_RES_VERSION="<printed value>" python main.py       # or edit RES_VERSION in config.py
python $T check --url http://127.0.0.1:21000
```

Several replacements: repeat `--replace`, or put files named exactly like the manifest bundle names in a
folder and use `--overlay DIR`.

### B. Add new content

```bash
python $T build \
  --add-bundle my_new_asset.bundle=/path/to/my_new_asset.bundle \
  --add-asset "Assets/ResBundle/Custom/Thing.prefab=my_new_asset.bundle"
```

New bundles start with no dependencies/tags (`depend_ids=[]`). If the bundle depends on others, the
client may need those loaded first; extend the bundle's `depend_ids` in a script using `yoo_manifest`.

### C. Self-contained CDN folder

By default only changed bundles are written. For a package that can serve a **fresh** client
(nothing cached), add `--full` (copies every unchanged bundle from the client's built-in/cache
folders, ~27 GB) or `--full --link` (symlinks). `verify <manifest>` tells you what is missing.

### D. Version bump only / different base

```bash
python $T build --version "$(python $T new-version)"          # nothing changed, new version
python $T build --base-manifest some.bytes --base-version 2026-10-24-12-00-58
```

### E. Code patch (advanced)

```bash
python $T codepatch /path/to/Assembly-CSharp.patch.bytes --inspect
```

Only stage patches you built yourself for your own client build.

## 4. Troubleshooting

* **Client asks something that 404s** → look for `update CDN miss:` in the of-ps log; that line is
  the real request path. Adjust with `--alias` or move files.
* **Client ignores the new version** → `info` and `check --url` must show the same
  `currentVersion` as the running server (the server reads `RES_VERSION` at start-up; restart after
  changing it). Clients that cached the old manifest may need that file removed.
* **`check` says N bundles not served** → expected for partial updates; the rest must already exist on
  the client. Use `--full` for clean installs.
* **Checksum failures in-game** → rebuild with `build` (it recomputes md5/CRC/size); never edit
  bundles after building.
* **Official CDN still contacted** → the client is not using the advertised `hotOssUrl` (e.g. stale
  patched metadata). Re-run `patch_client.py`, make sure the Wine hosts / `redir_connect` hook is active,
  or set `rd_res = True` in `Redirect.py`.
