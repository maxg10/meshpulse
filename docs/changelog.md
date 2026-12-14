# Changelog

## v2.9.10
- New: Firmware update over Wi-Fi for ESP32 radios connected over TCP, with the
  same Update button and banner as the USB update. Tested on a Heltec V3,
  2.7.21 to 2.7.26.
  - Needs firmware 2.7.18 or newer on the radio (the first with Meshtastic
    OTA) and the meshtastic library 2.7.11 or newer on the MeshPulse host.
  - The app image `firmware-<board>-<version>.bin` is taken from the release
    package (never the `.factory.bin`) and checked: ESP32 image mark, and
    the chip id must match the board (an ESP32-S3 image only for an
    ESP32-S3 radio).
  - MeshPulse lets go of its TCP connection (an ESP32 keeps one client),
    saves the radio's settings, sends the image with `meshtastic
    --ota-update` (progress in the banner, stopped after 10 minutes), waits
    for the radio to come back, then checks its version and settings.
  - An ESP32 needs a moment after one connection closes before it takes the
    next: every step waits 10 s for it. Calls that hang are stopped and
    tried again.
  - No udev rule and no power check needed: nothing is written on the host,
    so this works from the Docker image too.
  - There is no bootloader drive to fall back on. If MeshPulse restarts in
    the middle, it reports it and points to USB and the web flasher instead
    of trying again.
- Change: install.sh installs or updates the meshtastic library to 2.7.11 or
  newer for the MeshPulse user when it is missing or older, and leaves a
  newer one alone. If pip fails and an older one is there, MeshPulse keeps
  running with it (only Wi-Fi updates need the newer one). The Docker image
  asks for the same minimum.
- Fix: After a firmware update the listener connected twice (with a
  "Reconnect requested" traceback in the log). It now connects once.
- Fix: The version check after an update also reads `--info` when a radio
  does not answer `--device-metadata` (firmware 2.7.21 on a Heltec V3).

## v2.9.9
- New: Firmware check. Once a day MeshPulse asks GitHub for the newest stable
  Meshtastic firmware (alpha builds and revoked releases are skipped) and the
  Meshtastic hardware list for the radio's chip family. Mesh Info shows
  "⬆ 2.7.26 available" next to the firmware version, with a link to the
  release. These are the only new outgoing requests (api.github.com,
  api.meshtastic.org); `"firmware_check": false` in config.json turns them off.
- New: Firmware update for nRF52 radios connected over USB: boards with the
  usual UF2 bootloader, tested on the Seeed Wio Tracker L1 (2.7.15 to 2.7.26).
  An Update button next to the new version; about two minutes, and the map
  shows each step in a banner.
  - The release package is downloaded from GitHub and checked against the
    SHA-256 GitHub publishes. Only the .uf2 for this exact board is used; when
    a board has several builds, the radio's own build name picks it, or the
    dialog asks.
  - The radio's settings are saved first (`--export-config`), then its
    bootloader is started (`--enter-dfu`) and the image is written straight
    to the bootloader drive. Only the drive of this radio (same USB serial
    number) is written. The radio's version and settings are checked after.
  - No sudo while MeshPulse runs: install.sh adds a udev rule
    (`/etc/udev/rules.d/60-meshpulse-uf2.rules`) that makes UF2 bootloader
    drives, and no other disk, writable for the MeshPulse user. Run
    `./install.sh` after updating, as always.
  - Not offered while a preset scan runs, while the Raspberry Pi reports
    under-voltage, over TCP, or from the Docker image (no udev there).
    During an update, requests that talk to the radio are refused and the
    serial watchdog waits. Starting an update is an admin action.
  - If MeshPulse restarts with the radio waiting in its bootloader, it writes
    the same checked image again.
  - Files are kept in `~/.local/share/meshpulse/firmware`, outside the web
    root: the saved settings hold the channel keys.
  - ESP32 radios (update over Wi-Fi) come later.

## v2.9.8
- Fix: Over TCP, a message sent from the map or by a plugin (BBS, MeshMUD)
  could be lost while the map said it was sent. Each send opened a second TCP
  client, queued the packet and closed the client at once, before the radio
  had taken it. Messages now go through the live connection, one at a time;
  "success" means the radio accepted the packet. Plugins get send errors
  instead of a silent return, so BBS no longer marks store-and-forward mail as
  delivered after a failed send. By @vibesource (#9).
- Fix: Traceroute over TCP ran the meshtastic CLI as a second TCP client and
  often timed out. It now goes through the live connection and answers in
  about a second, with both directions and SNR. By @vibesource (#12).

## v2.9.7
- Fix: Over TCP, packets from senders the connection did not know yet were
  thrown away. MeshPulse connects over TCP without the radio's node list, so the
  meshtastic library leaves `fromId` empty until it has met a node, and after a
  reconnect that is nearly everyone: positions, telemetry, node info, neighbour
  reports and text messages never reached the map, the statistics or plugins.
  With nothing reaching the statistics, a busy mesh also looked silent and the
  listener reconnected every 90 s. The sender now falls back to the packet's
  numeric `from`. Radios on USB were not affected. By @vibesource (#8, #11).
- New: `tests/` with the first unit tests
  (`python3 -B -m unittest discover -s tests -p 'test_*.py'`).

## v2.9.6
- Fix: Switching the connection away from TCP (to USB, or to another address)
  did nothing while the TCP radio was unreachable, switched off or out of WiFi.
  The TCP listener kept retrying and never saw the change, so the connection
  went back to TCP. It now lets go within a second.

## v2.9.5
- New: Preset scan. MeshPulse moves its radio through other LoRa presets, a
  few minutes on each, and counts what it hears there: nodes (heard directly or
  only through the mesh), packets, channel utilization and the radio's own
  receive counters. Then it puts the radio back exactly as it was. The Preset
  Scout plugin is the screen for it.
  - Listen-only: `lora.tx_enabled` is off for the whole scan, so the radio
    sends and relays nothing, and MQTT on the radio is off, so another mesh is
    never published under this gateway. Both come back afterwards.
  - The original settings go to disk before anything changes. Putting them
    back is checked setting by setting, retried until it works, and done at
    start-up if MeshPulse stopped in the middle of a scan.
  - While the radio scans, packets go to the scan only: not to the map,
    stats.db, plugins or the MQTT proxy. Nodes first met in a scan stay out of
    the map's node list.
  - Every settings change waits for a connection that holds for 20 s (a Tracker
    L1 reboots up to 50 s after the CLI). A link that looks connected but hands
    over nothing is caught: after 60 s of silence the scan asks the radio for
    its metadata (answered over USB, nothing goes on the air), after 150 s it
    reconnects and gives the preset the lost time back.
  - Only presets that fit the region are offered (EU_868 is 250 kHz wide, so
    the 500 kHz TURBO presets are left out). A radio on custom LoRa settings is
    not scanned, since they could not be put back exactly.
  - Starting and stopping a scan are admin actions. A banner on the map says
    what the radio is doing while a scan runs. Finished scans are kept in
    stats.db (`preset_scans`, the last 50).
- Plugins: `api.presetScan` on the map: `refresh()`, `start(presets, dwellS)`,
  `stop()`, `history(id)`, `onMessage(cb)` and `state()`.

## v2.9.4
- Plugins: `api.nodes.addFilter(fn)`, `removeFilter()` and `refilter()` on the
  map. A plugin's filter runs at the end of the core's filter chain and hides a
  node by returning `false`; markers, lines, the No GPS list, Mesh Info and
  other plugins follow it. The mapper's own node always stays, and a filter
  that throws hides nothing. The Circles plugin is built on it.
- Plugins: `api.config.save(updates, cb)` lets a map plugin store its settings
  on the host, through the same protected `save_plugin_config` the Config page
  uses, so the admin password applies. Other open pages get
  `onConfigUpdate()`. A manifest setting with `"type": "hidden"` is kept out of
  the Config page, for data a plugin edits in its own panel.

## v2.9.3
- Plugins: `api.packets.onPacket(cb)` on the map, called for every packet this
  mapper's radio hears, live, with `from_id`, `portnum`, `snr`, `rssi`, `hops`
  and `relay`. The core sends a `packet_batch` WebSocket message once a second
  with everything heard in that second. Until now only the most recent
  `packet_event` of each second went out, so the rest never reached a browser.
- New: Every plugin panel can be collapsed. The bar the core adds to each panel (the
  ⠿ grip) gets a ▾ button; a collapsed panel shrinks to that bar with the plugin's
  name, and the map stays usable with many plugins on. Remembered per browser,
  works in the phone drawer too. It only hides the panel: the plugin keeps running.
  Plugins need no change.
- Fix: With no browser connected, old packet events piled up and the next page
  to open got them as if they were live. The queue is now emptied every second
  either way, and an event older than 5 s is never sent.

## v2.9.2
- Plugins: on_message gets `pki` (DM encrypted and signed with the sender's
  PKI key, firmware 2.5+). Only then is `from_id` more than a claim: on a
  channel, anyone who knows the PSK can send as any node. The plugin guide
  now says so, and that `is_dm` only means "not a broadcast" (compare `to_id`
  with `get_tracker_info()['node_id']` to answer only your own node's DMs).

## v2.9.1
- New: Optional admin password (Config → 🔒 Security). MeshPulse trusts its
  LAN, so anyone who could open the map could also install a plugin, restore a
  backup, read the channel keys or transmit as your node. With a password set,
  the map, statistics and messages stay open, and everything that changes the
  system, reads its secrets or goes out over the air (plugins, settings,
  channels, backup and restore, clearing stats, favourites, remote admin,
  sending messages, traceroute, position requests) asks for it first. Without
  one, nothing changes.
  - `get_config` is protected too: it returns the channel PSKs.
  - Only a PBKDF2-SHA256 hash is stored, in `config.json` (0600). The password
    never appears in the log.
  - A browser that logs in stays unlocked for 14 days. Changing the password
    or "Sign out every browser" ends every session, including open ones.
  - Five wrong passwords from one address within 10 minutes lock it out for
    5 minutes.
  - Forgot it? Remove `admin_password_hash` from `config.json` over SSH and
    restart the service.
- Security: A node name could run JavaScript in the browser. Node names come
  from the air, and the DM, traceroute and Admin buttons put them into an
  `onclick` attribute escaping only apostrophes; a 30-character long name such
  as `x"><img src=x onerror=…>` ran in every open map. Those arguments are now
  JSON-encoded and HTML-escaped, and the DM list, favourites, channel name and
  plugin install messages escape what they show.
- Security: Plugin ids are checked. `uninstall_plugin` deleted whatever
  directory `plugins/<id>` resolved to, so a WebSocket message with
  `x/../../..` removed the service user's home directory; a package with such
  an id did the same on install. Ids must now be `author/name` from letters,
  digits, `.`, `_` and `-`, and stay inside the plugins directory.
- Security: Restoring a backup only writes what a backup contains
  (`config.json`, `nodes.json`, `stats.db`, `plugins/enabled.json`,
  `plugins/<author>/<name>/config.json`). A crafted archive could previously
  write any file the service can write, including code.
- Security: `stats.db` is owner-only (0600), like `config.json`. It sits in the
  web root, so the web server gave it, with the remote admin audit and client
  addresses, to anyone on the network.
- Security: Leaflet and Chart.js load with Subresource Integrity, and Chart.js
  is pinned to 4.6.1 instead of whatever version the CDN serves today.
- Fix: Restoring a backup and installing a plugin from a file work at any
  size. A WebSocket message may be 64 KB at most, and anything bigger was
  dropped without a word, so a full backup (with `stats.db`) or a larger
  plugin package never arrived. The Config page now sends files in 40 KB
  pieces, each acknowledged, with a progress display; the Pi writes them to an
  owner-only temp file instead of memory. Up to 512 MB for a backup and 32 MB
  for a plugin, checked against free disk space first. Restoring `stats.db`
  also failed in a worker thread (the WAL anchor connection was tied to the
  main thread) and left `stats.db.restore` behind; both fixed.
- Security: The WebSocket server stops a message over 128 KB before reading
  it (it buffered up to 10 MB per message and connection, then ignored
  anything over 64 KB anyway). Messages between 64 and 128 KB get an
  `error: message_too_large` answer instead of silence.
- Security: Files written by a restore (`stats.db`, `config.json`) are
  owner-only from the first byte, and the temp file of a plugin upload no
  longer takes its name from the client.
- Perf: `stats.db` runs in WAL mode with `synchronous=NORMAL`. Logging a
  packet on a Raspberry Pi 2 SD card: 28.9 ms → 5.3 ms median, 66 → 6.5 ms
  p95, and that is time spent holding the lock the rest of the core waits on.
- Fix: A full backup copied `stats.db` as a live file, which could catch a
  write half done and, with WAL, miss recent rows. It now takes a consistent
  snapshot, and restore clears the old WAL before swapping the file in.
- Cleanup: The `relayed_by_us` index is gone (the flag was never true for a
  real packet, and the index cost a write on every insert).
- Fix: Updating a plugin deleted its database. The upgrade kept `config.json`
  and a `data/` directory, but not `data.db`, the file `get_database()`
  creates, so every plugin using the documented API (and its `-wal`/`-shm`
  files) started from scratch after an update.
- Plugins: `on_position` now carries `via_mqtt`, `speed` (m/s), `heading`
  (degrees from true north), `precision_bits` and `pos_time` (the sender's GPS
  time). The guide had promised speed and heading for a long time; the core
  never sent them. `None` when the sender's position flags leave a field out.

## v2.9.0
- New: Remote admin, read-only. A 🛠 Admin button in a Meshtastic node's popup
  (and 🛠 in the No GPS list) opens a window that reads that node's settings over
  the mesh: owner, firmware, device, LoRa, position, power, network, display,
  Bluetooth, security, MQTT, telemetry, neighbor info, store & forward and range
  test. Each section is one PKC-encrypted admin request sent through the live
  radio connection (no serial release, no CLI subprocess); a console under the
  window shows every request, step and round-trip time. Measured against a direct
  neighbour from a Pi 2: 1.2 to 1.5 s per section, against 7 s for the CLI path.
  The target must list the tracker's public key as one of its admin keys
  (firmware 2.5+); when it does not, the window says so and shows the key to
  paste. If the tracker's own NodeDB has dropped the target's public key (it holds
  80 nodes on a Wio Tracker L1, far fewer than a city mesh), MeshPulse first swaps
  node info with the target to get it. Private keys are never sent to the browser.
  Nothing is written to the remote node yet. New WebSocket request
  `remote_admin_get`.
- New: Remote admin can write. ✏️ Edit turns a section into a form generated
  from the firmware's own protobuf definitions (types, enum options, defaults);
  Review shows old → new for every changed field, Apply sends the whole section
  back with the session key from a fresh read, and 20 s later MeshPulse reads it
  again and marks each field ✓ or ✗. Reboot is a two-click button. Writing is
  off unless `remote_admin_write: true` is set in `config.json`, every write is
  recorded in `admin_audit` in `stats.db`, and fields that could cut a node off
  the mesh are locked with the reason shown: LoRa radio parameters, Security,
  Network, Bluetooth, device role, licensed mode, power saving. The guards are
  a policy table in the backend, meant to be opened up as remote configuration
  grows towards full coverage.
- New: Remote admin writes can be armed from the GUI for a limited time.
  Config > 🛠 Remote Admin arms them for 15, 30, 60 or 120 minutes, after which
  they switch off by themselves; "Disarm now" ends it early. The Admin window
  shows a banner with the countdown, and Edit only appears while armed. Arm and
  disarm are recorded in `admin_audit` with the client address, and the tab
  lists the last ten admin actions. Arming lives in memory, so a restart
  disarms. `remote_admin_write: true` in `config.json` still enables writes
  permanently.
- New: Public key store (`node_keys` in `stats.db`). Every key seen in NodeInfo
  packets or in the radio's NodeDB is kept, because the radio holds 80 nodes and
  drops keys constantly in a city mesh. Before an admin request, a dropped key is
  handed back with `add_contact`, which is what the phone apps do before every DM,
  and which also pins the node so it is not evicted again. Asking the node for its
  node info is only the last resort: firmware ignores a NodeInfo request from
  anyone it heard in the last 12 hours. A node announcing a different key than
  before is logged (`[KEYS]`), the first brick of impersonation detection.
- New: Hourly traffic rollup in `stats.db`, kept indefinitely. Every complete
  hour is folded into `traffic_hourly` (RF and MQTT packets, distinct senders,
  RF-only SNR/RSSI/hops, growth of the node's own firmware counters: received,
  duplicates, bad CRC, transmitted, relayed, plus channel utilisation) and
  `traffic_hourly_port` (per portnum). Until now everything older than three days
  was deleted, so no trend longer than that could ever be shown. The first run
  backfills from whatever raw data is still there. Firmware counter resets
  (node reboot) are handled; gaps longer than two hours are dropped, not
  smeared into a fake spike.
- New: Raw history retention is configurable, `stats_retention_days` in
  `config.json`, default 30 days (was a hardcoded 3). The "packets (7 days)" tile
  and chart now actually have seven days to show.
- Perf: `packets` index `(from_id)` replaced by `(from_id, portnum, ts)`. The
  "last relay" subquery of the Stats summary ran in 4.95 s on a Pi 2 with 30 days
  of traffic, every minute, holding the lock packet logging waits on; 0.47 s now.
- Perf: Pruning deletes `packets` in bounded chunks, so lowering the retention
  cannot freeze packet logging for half a minute.
- New: Every packet the radio hands over is counted, not just four ports. Until
  now only NODEINFO, POSITION, TELEMETRY and TEXT reached `stats.db`, roughly a
  third of what the node decoded; ROUTING, TRACEROUTE, NEIGHBORINFO, RANGE_TEST,
  ADMIN and the rest were invisible, and so was traffic on channels this node has
  no key for (now `ENCRYPTED`). Expect the Stats totals to jump: the mesh did not
  get busier, the counter got honest.
- Fix: TELEMETRY and TEXT packets were logged with `via_mqtt` hardcoded to false
  and no hops or SNR. MQTT telemetry counted as radio traffic and could raise
  "too frequent telemetry" anomalies against nodes that are not even in range.
- New: Traffic History card at the top of Stats, with 24h / 7d / 30d / 1y ranges
  from the hourly rollup. It sets what MeshPulse logged (RF and MQTT) against
  what the node's radio actually heard (firmware counters, duplicates removed),
  and charts channel utilisation (average and peak), duplicate and bad-CRC
  rates, and the packet type mix, with range totals on top and a CSV export.
  Hours with no data stay gaps; days with fewer than 24 recorded hours are drawn
  lighter and starred. Served by a new WebSocket request, `get_traffic_history`,
  which reads only the rollup, a few hundred rows at most, never the raw tables.
- Fix: `install.sh` reported "web server NOT FOUND" when run over ssh. lighttpd
  and apache2 live in `/usr/sbin`, which is not on a non-login shell's PATH on
  Debian, so the check failed although the server was running.
- Fix: A packet that arrived with its hop limit used up was logged with unknown
  hops: protobuf leaves zero-valued fields out of the dict, so `hopLimit` was
  missing and the hop count was dropped, for exactly the packets that travelled
  furthest. On Pimesh1, 5 to 8% of RF positions and node infos had no hop count;
  this was one cause (firmware too old to send `hopStart` is the other).

## v2.8.3
- Fix: `api.links` invented direct links. Its test for "heard by our own radio"
  was a bare `hops === 0`, with no check of which network the node belongs to or
  whether the packet arrived over MQTT — while the core's own test, a few hundred
  lines away, has always branched on both. Meshcore reports `out_path_len`, where
  zero means an established outbound path rather than zero radio hops, so a
  Meshcore contact could enter a plugin's graph as a direct RF neighbour of the
  local node; a Meshtastic node heard through MQTT could do the same, although
  that packet reached somebody else's radio. The edge list is Meshtastic-only and
  MQTT-free now, and the developer guide says so.

## v2.8.2
- Fix: `api.nodes.getTracker()` returned `null` to every plugin that ever called
  it. It read `window._trackerNodeId`, a global nothing in the codebase assigns;
  the tracker's id actually arrives on the connection status message and lives in
  `trackerInfo`. It reads that now, keeping the global as an override. A plugin
  asking "which node is this mapper's own radio" was quietly told "none", and
  anything built on the answer silently fell back to a guess.

## v2.8.1
- Fix: On phones the zoom control ended up underneath the search bar. 2.8.0
  removed a `.leaflet-top` margin that double-counted the desktop top bar — and
  that margin was also, by accident, what kept the zoom buttons clear of the
  search field on mobile. The clearance is now stated on purpose in the mobile
  media query rather than inherited from a bug.
- Fix: A plugin whose `enable` failed left its button saying "Enabling..." for
  the rest of the session. The error was shown, but the list was only re-rendered
  on success, so the plugin looked like it was still working on it.

## v2.8.0
- Feature: Map panels can be moved. `api.panels.register()` now injects a drag
  grip and the core keeps owning placement: on desktop dragging the grip floats
  a panel anywhere on the map, clamped so at least 48px of it stays reachable
  and never under the top bar; in the mobile drawer the same grip reorders the
  list instead, because a panel dragged off a 390px screen is a panel you cannot
  get back. That order applies to the desktop column too. Positions and order
  live in localStorage per panel, double-clicking a grip returns one panel to
  the column, and a Reset layout button appears once anything has moved. One
  pointer stream through setPointerCapture, so mouse, touch and pen take the
  same path, and `touch-action: none` on the grip stops the map panning and the
  drawer scrolling underneath the gesture.
- Fix: The plugin panel host overlapped the Leaflet zoom control on every
  desktop width. It was pinned at `top: 125px` "below the zoom control (which
  occupies ~54-114px)"; the control actually occupied 98-163px, because the 44px
  top bar was subtracted twice — `#map` already carries `margin-top: 44px` and
  `.leaflet-top` added another 44px inside the map. The stray offset is gone and
  the host no longer guesses: the top-left control stack is measured at runtime
  and published as `--panel-top`, re-measured on resize and through a
  ResizeObserver, so a plugin that adds its own control to that corner pushes
  the panels down by itself.
- Feature: `api.links` — plugins can finally see which node hears which. The
  core has held the mesh's edges all along (neighbour reports, plus everything
  heard at zero hops) and drawn lines with them, but never handed them over.
  `getAll()` returns an undirected edge list, each pair once and id-ordered,
  with `kind` and the reported SNR; `onUpdate()` fires when a neighbour report
  changes the picture.
- Fix: The release-notes dialog showed Markdown as literal characters —
  `**bold**` with the asterisks and backticks around code. Heading hashes, bold
  markers, inline backticks and fence lines are stripped now, and a link keeps
  its words. Italics are deliberately left alone: a single asterisk is too easy
  to confuse with one in prose.
- Fix: `#map` was `100vh` tall with a 44px top margin — 44px more than the
  window — so the map page always had a little vertical scroll. The top bar is
  part of the viewport, so it is subtracted. Phones already overrode both values
  and are unaffected.

## v2.7.3
- Feature: The app says what it is and who made it. The wordmark in the top bar
  links to meshpulse.app, and the version beside it opens a dialog with the
  release notes of the version actually running, followed by an About block:
  version, licence, copyright, and links to the site, the plugin store and the
  repository. Until now the only way out of the app was a GitHub button that
  appeared solely while an update was pending, so an installation someone else
  had set up gave its user no route back to the project.
- Refactor: `showUpdateBanner()` built a release-notes dialog and threw it away
  whenever no update happened to be available. That dialog is now a standalone
  `showReleaseModal()` called by both the banner and the version chip. Notes
  come from the release tagged with the running version and are cached per
  version in `sessionStorage`; everything from `## Updating` onwards is dropped,
  because install instructions belong on GitHub; and the dialog still opens with
  its About block when the fetch fails, since an offline Pi is the normal case,
  not an error.
- Fix: On phones the top bar hid the entire version span to make room, which
  also hid the new dialog's only entry point. Only the page name is dropped now;
  the version stays, and is tappable.
- Fix: Stats dragged the whole document sideways on a 320px phone. A grid item's
  automatic minimum size is its content's min-content width, so a Chart.js
  canvas reporting 300px kept even a single `1fr` track from shrinking, and the
  Most Active Nodes table is 343px wide on its own. Grid children may now
  shrink, canvases are capped at the card width, and a card scrolls content that
  really is wider than the screen.
- Fix: The telemetry notice in Config still said "Meshtastic Mapper" — the last
  string left over from the rename.
- Fix: `backend/meshpulse.py` carried its shebang on line 17, below the licence
  header, where it does nothing, beside a `#ver 2.3.0` comment that stopped
  being true many releases ago.

## v2.7.2
- Fix: The stylesheet cache key is derived from the file, not maintained by hand.
  `styles.css?v=2.6.1-2` was written into four HTML files and had to be bumped
  manually; it stayed at 2.6.1 across four releases, so browsers paired new
  markup with an old stylesheet. The HTML now carries a `__ASSET_HASH__`
  placeholder that install.sh and the Docker entrypoint replace with a hash of
  styles.css when copying to the web root — it changes exactly when the file
  changes, and never otherwise. The repo keeps the placeholder, so nothing has to
  be committed on deploy and `git reset --hard` has nothing to undo.
- Fix: A `/dev/serial/by-id/` path stretched the Mesh Info panel across the map.
  The panel is now width-capped, and the connection line shows the device name
  with the full path in its tooltip. It also no longer prints "(Auto)" next to
  an explicitly configured port, which claimed the opposite of the truth.
- Feature: The main connection picks its device from the same list. Mesh Info's
  Connection section showed the configured port as text with a hardcoded
  "(Auto)" beside it and offered no way to change it — switching radios meant
  editing config.json by hand and restarting. It is now a dropdown of the
  devices the machine has, with Auto-detect as the first entry; choosing one
  switches the connection the same way the USB/TCP selector already did.
  Devices an enabled plugin has configured are listed but not selectable, and a
  configured device that is currently unplugged stays selected and marked "not
  present" so a rescan cannot silently reset it to auto-detect.
- Feature: Serial ports are picked from a list instead of typed from memory.
  A new `list_serial_ports` WebSocket message enumerates `/dev/serial/by-id/`
  entries (falling back to ttyUSB/ttyACM where by-id is absent), each with the
  name the device reports for itself and the plugin already using it, if any.
  Plugin config gained a `device` field type that renders this as a dropdown:
  devices claimed by another plugin are shown as taken and cannot be selected,
  and a configured path that is currently unplugged stays in the list marked
  "not present" rather than silently disappearing. The Meshcore plugin uses it
  (1.2.0); on an older core the field degrades to the plain text box it was.
- Fix: `subscribe_plugin` is handled instead of logged as an unknown message.
  The plugin API documents that `broadcast_ws(channel=...)` reaches only the
  clients subscribed to that channel, but the backend had nowhere to record a
  subscription — it answered "Unknown message type" and sent every channel
  message to every open browser. Subscriptions are now tracked per connection
  and dropped when it closes, `unsubscribe_plugin` is understood, and a channel
  broadcast goes only to its subscribers. A broadcast with no channel still
  reaches everyone, as before.
- Fix: Mesh Info's Max range tooltip was written in Polish; all UI text is
  English.
- Fix: Updating a plugin no longer wipes its settings and data. `install()`
  removed the plugin directory before unpacking the new package, taking
  `config.json` and any database with it — so a Meshcore update silently cleared
  the configured device path ("Not configured — set the serial device path") and
  a BBS update would have taken the board database. The package format was
  already built for this (build.sh ships neither file, specifically to avoid
  clobbering user settings); only the install side was missing. Runtime state is
  now moved aside and restored around the replacement, and a package that does
  ship its own config keeps precedence.
- Fix: `config.json` is no longer served to the web. It lives in the web root
  because that is where the backend keeps its state, but it is storage, not a
  public asset — the frontend never fetches it (settings travel over the
  WebSocket) while it can hold a broker host, credentials and the coverage API
  key. lighttpd now denies `/meshpulse/config.json` (both in the Docker image
  and in the config install.sh writes), and the backend chmods the file to 600
  whenever it saves it, so a web server running as its own user cannot read it
  even where that rule is missing.
- Fix: install.sh created `config.json` in the repo — the one place nothing
  reads it — and announced it as if that were the live config. It now creates
  `/var/www/html/meshpulse/config.json` (owner-only) and, if a repo-root
  config.json is lying around from an earlier install, says out loud that it is
  being ignored.
- Fix: `on_connect` and `on_disconnect` are actually dispatched. Both have been
  in the documented plugin API since the hook system landed, but nothing ever
  called them, so a plugin needing the radio had to do its work in `on_enable` —
  which runs while the interface is still connecting. MQTT Proxy hit this on
  every cold start, roughly five seconds before the tracker was up, and reported
  it as "Make sure tracker is connected". `on_connect` now fires after
  `set_interface()` (so `get_tracker_config()` works inside the hook) and again
  after each reconnect; `on_disconnect` fires when the link drops. A plugin
  raising inside either hook cannot break the connection loop.
- Fix: Serial auto-detection picked `/dev/ttyUSB0` purely because it is first in
  the candidate list — no check of what the device is, or whether anything else
  is already using it. With a Meshcore companion on USB and the Meshtastic
  tracker on ACM, core grabbed the plugin's radio and spoke protobufs at it: the
  tracker went unserved (`Local node ID: None`, `Connection status: failed`,
  MQTT Proxy unable to read its config) while the plugin lost replies mid-frame
  and reported "no response from meshcore node". Auto-detection now skips any
  device an enabled plugin has configured for itself, comparing through realpath
  so a `/dev/serial/by-id/...` symlink shadows the `ttyUSB` it resolves to. An
  explicit `port` in config.json is still honoured as-is, shared or not.
- Fix: Config file confusion made silent. The live config is `/var/www/html/
  meshpulse/config.json` while `config.json.example` ships next to the source,
  so editing a copy in the repo looks right and changes nothing — `load_config()`
  swallowed every error and fell back to defaults without a word. Startup now
  prints which file is in use, warns when a `config.json` sits in the repo root
  where nothing will read it, and reports a malformed config as an error instead
  of quietly ignoring your settings. `config.json.example` says where it belongs.
- Fix: A node with no GPS fix is no longer plotted in the Atlantic. Six checks
  rejected coordinates at exactly `(0, 0)`, which let near-zero junk through —
  a real node on this network reports `(0.026214, 0.026214)`, both values
  identical, about 3 km from Null Island. Harmless as a stray marker, but it
  became the farthest known node and took over Network reach with 5061 km. All
  six checks now reject anything within half a degree of (0, 0): wide enough for
  a stalled receiver's output, still 500 km of open water short of land, so a
  genuine node near the equator (Quito, Libreville) is unaffected. Nodes saved
  before this fix are re-checked when `nodes.json` is loaded, so a bogus position
  already on disk is stripped at the next restart instead of surviving on the map
  until its TTL expires. The NodeDB backfill — which replays whatever the
  tracker's own node database remembers, on every connect — checks positions too;
  without that it walked the rejected coordinates straight back in after each
  restart.
- Feature: Network reach, a second metric next to Max range. Max range stays a
  radio measurement (`hops == 0`) and, with real data, applies only to
  Meshtastic: Meshcore's companion API cannot say whether an advert arrived
  directly — an advertisement event carries a public key and nothing else, and
  a contact's `out_path_len` describes an outbound route that only exists once
  you have talked to that node (on a listening-only companion it is -1 for every
  contact). Network reach answers the question that data can answer — how far
  the network extends, through any number of repeaters — under a name that does
  not claim to be antenna performance. Shown per network, and only where it
  differs from Max range, so the same figure never appears twice under two
  names. MQTT-sourced nodes are excluded from both.
- Feature: Per-network Max range in Mesh Info. The panel now shows one row per
  network, each measured from that network's OWN local node — Meshtastic from
  the tracker (`hops == 0`, MQTT excluded), Meshcore from the companion node
  (`hops_away == 0`). Rows follow the map's visual language: circle = Meshtastic,
  diamond = an injected network, colour left neutral because on the map colour
  means node age. A row is shown only while its network layer checkbox is ticked.
- Feature: Two optional `inject_node()` fields for plugins — `net_self` marks a
  network's own local node, `hops_away` gives radio hops from it (0 = direct).
  A network that supplies neither is simply not measured: nodes reached through
  repeaters never get counted as radio range.
- Compat: `max_distance_km` and `farthest_node` keep their existing Meshtastic
  meaning in `nodes.json` and the `stats_update` WebSocket message; the new
  `max_distance_by_net` map is additive, so stats.html and third-party plugins
  need no changes.

## v2.7.1
- Fix: Docker stored nothing the application used. The entrypoint wrote
  config.json and nodes.json to `/var/www/html/meshtastic` and the compose file
  mounted the volume there, while the backend reads and writes
  `/var/www/html/meshpulse`. `TRACKER_HOST` never reached the backend, the
  volume persisted nothing, and the frontend files the entrypoint synced were
  unreachable behind the legacy redirect. Both now use `/var/www/html/meshpulse`
  — the same named volume mounted at the correct path, so existing data carries
  over untouched. **Users with their own `docker-compose.yml` must update the
  mount path.**
- Fix: Docker plugin installs are persistent — a second volume covers
  `/app/plugins`, the plugin install directory and `enabled.json`, which lived
  only in the container layer and vanished on container recreate.
- Fix: `install.sh` applied `chown -R` to the web root *before* syncing plugin
  assets, and that sync creates its directories under `sudo`. Everything it
  wrote stayed root-owned, so installing a plugin from the UI failed with
  permission denied on a fresh install — the service runs unprivileged and a
  non-root process cannot chown its way out. Ownership is now applied last.
- Fix: The plugin update badge no longer lies. The store check ran once, 60 s
  after startup, and cached its result forever: the badge stayed lit after the
  user updated the plugin it pointed at, and a long-running instance never heard
  about a new plugin release at all. The store snapshot now refreshes every 6 h
  and the badge is derived on demand, so it clears the moment a plugin is
  updated. The comparison scans the plugin directory instead of the loaded
  instances, so frontend-only plugins are checked too.
- Feature: Plugin page tabs open in a new tab (`rel="noopener noreferrer"`), so
  the map keeps its WebSocket and node state instead of being torn down and
  rebuilt on return. A manifest can opt out per page with `"target": "_self"`.
- Fix: The mobile navbar scrolls sideways instead of squeezing labels — it
  assumed a fixed four links, and plugins add tabs at runtime.
- Fix: The Docker entrypoint reads the version from the backend instead of
  announcing "v2.6.0" on every start.

## v2.7.0
- Feature: `api.nodes.getVisible()` / `getVisibleNoPosition()` / `onFilterChange(cb)` —
  the map's filter chain (MQTT, licensed, Meshtastic/Meshcore, direct, unknown
  hops, routers) ran into a function-local variable that no plugin could see, so
  overlays kept drawing nodes the user had filtered off the map. The visible set
  is now module state and plugins are notified when it changes. `getAll()` keeps
  its meaning — everything, unfiltered — so nothing existing breaks.
- Feature: `frontend.pages[]` in a plugin manifest renders navbar tabs. The field
  had existed since the BBS plugin shipped but no core code ever read it; the
  only route into the navbar was `api.ui.addNavItem()` from plugin JavaScript,
  which a backend-only plugin has no way to call. Tabs render on all four pages,
  labels are set with `textContent`, and paths that are absolute,
  protocol-relative or contain `..` are refused.
- Feature: `on_ws_request(data, channel, reply)` plugin hook — plugins could push
  to browsers but never answer one, so anything request-shaped had to be
  broadcast to every open browser. `reply()` targets the requesting client. The
  base class delegates to `on_ws_message()`, so listen-only plugins are
  unaffected.
- Fix: Plugin CSS/JS is loaded with `?v=<manifest version>`. The URL used to be
  identical across plugin releases, so after upgrading a plugin from the store a
  browser could keep serving the previous version's code from cache — the store
  reported success and the fix never appeared.
- Fix: The frontend requests `/meshpulse/` instead of the pre-rebranding
  `/meshtastic/`. Writes and reads now agree on one path: `install.sh` deploys to
  `/var/www/html/meshpulse` and the plugin manager writes plugin assets there,
  while every navbar link, the stats `nodes.json` fetch and all plugin asset URLs
  still asked for `/meshtastic/` and worked only through a redirect rule. Any
  deployment behind a different web server, or without that rule, served the map
  with all its plugins 404ing. The legacy redirect stays for old bookmarks.
- Fix: The mobile drawer close button no longer grazes the screen edge;
  `env(safe-area-inset-right)` keeps it clear of the notch cutout in landscape.
- Docs: `api.panels`, `api.nodes.getVisible`, `frontend.pages[]` and the
  WebSocket request/response pattern documented in the plugin developer guide.
  `register_api_route()` is marked NOT IMPLEMENTED — it stores routes that
  nothing dispatches, because MeshPulse runs no HTTP application server.
- Store: `homepage`/`repository` for elevation-map, weather-overlay, bbs and
  mqtt-proxy pointed at repos archived after the monorepo migration; changelogs
  had fallen behind the shipped versions; documentation links were missing.
- Chore: dropped `build-plugins.sh`, which packaged plugins from a directory
  layout that no longer exists.

## v2.6.1
- Feature: Generic plugin-panel mobile system — plugin control panels no longer
  cover the map on phones. Panels live top-left on desktop and inside a new
  "Map Layers" bottom drawer (🗺️ FAB) on mobile. The same DOM nodes are moved
  between the two homes, so plugin state and event listeners are preserved.
- Feature: New `api.panels.register(el)` / `api.panels.unregister(el)` plugin API —
  the supported way for a plugin to add a control panel and have core place it
  correctly on both desktop and mobile.
- Compat: Plugins that predate `api.panels` and use `api.map.addControl()` are
  adopted into the mobile drawer automatically (matched on core's own
  `.leaflet-plugin-control` wrapper), so weather-overlay 1.0.1 and
  elevation-map 1.0.2 work on mobile with no plugin changes.
- Fix: Legend panel is hidden on mobile — it covered the filter controls and
  duplicated information already shown in node popups.

## v2.6.0
- Feature: Plugin node-injection API — `inject_node()` in the plugin API (core
  `inject_external_node()`) lets plugins add nodes from non-Meshtastic sources
  to the main node store. Injected nodes get TTL cleanup, nodes.json persistence,
  WebSocket broadcast and map rendering automatically. New `node_inject`
  permission string.
- Feature: Multi-network support — nodes carry a `net` field (absent/'MT' =
  Meshtastic, 'MC' = Meshcore). Non-Meshtastic nodes render as diamond markers;
  Meshtastic/Meshcore layer toggles in Mesh Info (persisted in localStorage).
- Feature: TCP connection accepts `host:port` (default 4403) — supports
  meshtasticd virtual nodes listening on custom ports.
- Feature: Supply-chain security — SBOM generation on release (CycloneDX + SPDX
  via Syft), OpenSSF Scorecard workflow, SECURITY.md, Dependabot updates.
- Fix: Node popup showed "SNR: null dB" for nodes without SNR; now shows a dash.

## v2.5.4
- Feature: Weather Overlay plugin — environment sensor data (temperature, humidity,
  pressure) as map labels and heatmap overlay. Labels visible at zoom >= 10,
  heatmap with absolute temperature scale (0°C=blue, 40°C=red). Metric choice
  persists across refreshes. Available in Plugin Store.
- Fix: Plugin installation via UI now copies frontend assets to web root
  immediately (no need to re-run install.sh after installing a plugin).
- Fix: Plugin web root directory created with correct ownership (no more
  Permission denied on fresh installs).
- Fix: install.sh now syncs all installed plugin frontend assets to web root
  on every run.
- Fix: Duplicate plugin asset copy block removed from install.sh.

## v2.5.3
- Feature: NodeDB backfill on connect — hardware model, position, and device
  metrics are read from the tracker's local NodeDB immediately after connecting,
  so node popups show hw_model from the first second (no waiting hours for
  over-the-air NodeInfo broadcasts). Adds ~80 nodes with hardware info on startup
  on a typical installation.
- Fix: Traceroute panel on mobile overflowed off-screen right edge; now centred
  and fully visible on narrow viewports.

## v2.5.2
- Feature: CSV export across the whole Stats page — every table and chart panel
  (Most Active Nodes, Recent Anomalies with a Suggested Fix column, all 7 charts,
  plus a combined Radio Stats History export) and an "Export All Nodes" button.
  Generic downloadCSV() helper with UTF-8 BOM for emoji-safe node names.
- Feature: Node hardware & richer telemetry — popups now show hardware model,
  short name, licensed (HAM) flag, per-node channel utilization / air-util-TX,
  GPS sats-in-view, and full environment metrics (humidity, pressure, etc.).
- Feature: "Show only licensed" filter in Mesh Info (persisted in localStorage).
- Improvement: Map line contrast — direct and neighbor links now drawn with a
  dark casing/halo via dedicated Leaflet panes; traceroute sits on its own top
  pane so it stays visible over the direct-line bundle; butt line caps so lines
  end cleanly at node markers.
- Fix: Node telemetry fields (battery, voltage, temperature, etc.) no longer
  flicker/disappear when a NodeInfo or position packet rebuilds the node entry
  (sticky-field preservation).

## v2.4.9-stable
- Traceroute reliability overhaul: replaced blocking `sendTraceRoute()` with non-blocking
  `sendData()` + `asyncio.Event` + automatic retry (2 attempts, 45 s each). No more hangs.
- Traceroute UX: per-attempt countdown (`🔍 Attempt 1/2... (45s)`), better timeout messages,
  frontend safety timeout extended to 110 s.
- Smart packet provenance tags: hardcoded `[TCP]` replaced with `[USB/TCP→radio/relay×N/mqtt]`
  format showing both connection type and packet route.
- Frontend: `📡` (radio) / `🌐 MQTT` icons next to "Hops:" in node popups and no-GPS panel.
- Fix: `[TCP] parse error` in except blocks renamed to `[ERROR]` (fired on serial too).

## v2.4.8-stable
- Fix: node counter (#cnt) now correctly respects "Show only direct"
  and "Hide unknown hops" filters for the no-GPS nodes section.
  Previously filteredNoGps was filtered after the counter was already
  rendered, causing the count to be inflated (e.g. "220 (11+209)"
  instead of "12 (11+1)" in direct-only mode).

## v2.4.7-stable
- External Notification: added 8 missing fields (alert_message_buzzer,
  alert_message_vibra, alert_bell_buzzer, alert_bell_vibra,
  use_i2s_as_buzzer, output, output_buzzer, output_vibra) and
  regrouped UI into General / Triggers / Output Configuration
  sub-sections with English tooltips. Existing legacy fields kept
  with "(legacy)" labels for compatibility.
- Fix: needsReboot logic now covers all module configs (not just
  lora/device). Module configs only load at boot, so changes to
  any module now correctly prompt for reboot. Affected sections:
  mqtt, serial_module, ext_notification, store_forward, range_test,
  canned_message, paxcounter, audio, neighbor_info, detection_sensor,
  ambient_lighting, remote_hardware, network, bluetooth, security,
  power.

## v2.4.6-stable
- Fix: Plugin re-enabled automatically after update — was getting
  stuck as disabled because install() called disable() but never
  re-enabled after extracting the new version
- Fix: "Installing plugin... up to 60s" message now persists until
  install actually finishes — was disappearing after 5s due to
  generic showAlert auto-dismiss timeout, leaving user staring at
  empty status bar during the actual install

## v2.4.5
- Fix: update tracker name in nodes[] when long_name changes

## v2.4.4
- Fix: plugin send_mesh_message uses get_running_loop() for correct event loop
- Fix: plugin serial send wrapped in asyncio.wait_for with timeout and logging
- Fix: plugin._mapper updated on mapper restart
- Fix: CLI config commands use actual detected serial port (not hardcoded ttyACM0)
- Fix: neighborinfo saved via Python API instead of CLI
- Fix: [USB] label for serial packets instead of [TCP]
- Fix: pre-select DM recipient when clicking Send Message on map
- Fix: ROUTER_CLIENT and CLIENT_HIDDEN in device role dropdown
- Feature: plugin documentation link on plugin cards
- Feature: auto-check plugin updates on startup with badge and toast notification
- Feature: progress feedback during plugin install/enable
- UI: Relay Activity card above hourly charts

## v2.4.3
- Fix: Relayed (24h) card now shows real relay count from firmware numTxRelay delta (radio_stats_history) — replaces always-zero Python API detection
- Feature: New Relay Activity (24h) panel — total relayed, avg/hour, avg/min, peak hour, hourly bar chart
- Remove: Relay Flow section — replaced by Relay Activity with real data
- Feature: Auto-check for plugin updates on startup (60s delay) — shows badge and toast notification when updates available

## v2.4.2
- Fix: Relayed (24h) now uses firmware numTxRelay delta from radio_stats_history — accurate relay count instead of always-zero Python API detection
- Remove: TX Relay Trend chart — replaced by TX Relay delta widget in Radio Stats History
- Cleanup: removed dead relayed_nodes and topology queries from backend stats

## v2.4.0
- Fix: `showAlert` undefined in `stats.html` ws.onmessage — crashed Full Reset handler, preventing NoGPS nodes from being cleared (fix was in dev, now released)
- Fix: `save_nodes_json()` → `save_nodes()` typo in backend full_reset handler (fix was in dev, now released)
- Feature: Live Network Monitor panel in Stats — real-time Packets/min (60s sliding window), Active Nodes (15min window), Live SNR/RSSI scrolling chart, Channel Pulse widget
- Feature: TX Relay Trend chart (24h) replacing empty "Relayed Through Your Node" table — shows numTxRelay history from localStats snapshots
- Backend: New `radio_stats_history` SQLite table — stores every localStats snapshot with timestamp, 7-day retention
- Backend: New `packet_event` WebSocket message — lightweight per-packet broadcast enabling real-time frontend widgets

## v2.3.0-stable
- Feature: MQTT Proxy plugin — MQTT client proxy for trackers without WiFi (uplink, downlink, implicit ACK)
- Feature: Plugin Store — browse and install plugins from meshtastic.world/plugins directly in Config → Plugins
- Feature: Plugin update detection — shows "Update" button when newer version available in store
- Feature: Plugin auto-dependency install — pip install requirements.txt on plugin enable
- Feature: Backup & Restore — quick (config + plugin settings) and full (+ nodes + stats) with ZIP download/upload
- Feature: Checkbox state persistence — all Mesh Info filter checkboxes saved to localStorage
- Feature: Elevation Map plugin checkbox state persistence across page refresh
- Feature: Version single source of truth — frontend reads version from backend via WebSocket, no hardcoded strings
- Feature: Plugin Store page at meshtastic.world/plugins
- Feature: Separate plugin repositories — plugins distributed via GitHub releases
- Improvement: Plugin architecture docs updated — on_mqtt_proxy hook, API methods table, MQTT proxy section
- Improvement: Added missing telemetry fields — numTxRelayCanceled, heapFreeBytes, heapTotalBytes
- Improvement: Docker image updated with plugin system support (mapper/ module)
- Fix: protobuf MessageToDict compatibility (always_print_fields_with_no_presence / including_default_value_fields)
- Fix: protobuf camelCase field names (mqttClientProxyMessage)
- Fix: pubsub mqttclientproxymessage listener signature

## v2.2.0
- Feature: Plugin system — install, enable, disable, uninstall plugins from web UI
- Feature: Plugin API — MeshPlugin base class with 11 hooks (on_message, on_node_update, on_position, on_telemetry, on_neighborinfo, on_connect, on_disconnect, on_node_expire, on_ws_client_connect, on_ws_client_disconnect)
- Feature: Frontend Plugin API — MapperAPI proxy with map, nodes, messages, WebSocket, UI, and storage access
- Feature: Plugins tab in Config — manage installed plugins, upload .meshplugin files
- Feature: Plugin namespace isolation — each plugin's layers, controls, storage are automatically prefixed
- Feature: Plugin config persistence — auto-generated settings UI from plugin manifest
- Feature: Clear All Statistics button on Stats page (stats only or full reset with nodes)

## v2.1.1-stable
- Feature: Anonymous telemetry — opt-out daily ping with version, platform, OS, arch, uptime. No personal data collected. Disable in Config → Coverage tab
- Feature: Export nodes to CSV — download all nodes as CSV file from Stats page
- Feature: Sortable columns in Most Active Nodes table on Stats page
- Feature: Bad packets percentage displayed next to Avg SNR in Mesh Info panel (shows when radio stats data is available)
- Feature: Tooltip on Antenna Alt field explaining height Above Ground Level
- Fix: Coverage simulation time hint changed from ~30s to ~60s
- Meta: Privacy policy updated on meshtastic.world to document telemetry data collection
- Meta: Telemetry admin dashboard at meshtastic.world/mcsadmin.html

## v2.1.0-stable
- Feature: RF Coverage overlay — terrain-aware propagation map overlaid directly on the Leaflet map via Coverage Server API (coverage.meshtastic.world). Plasma colormap, opacity slider, coverage legend
- Feature: Coverage tab in Config — server URL, API key, antenna gain, height AGL, test connection button
- Feature: Ignored Nodes — manage ignored/blocked nodes in Config → Device tab. Set/remove ignored nodes, see current ignore list
- Feature: Mobile responsive UI — bottom drawer panels for MeshInfo and NoGPS, floating action buttons (FAB), fullscreen map, two-row navbar in portrait mode
- Feature: PWA support — manifest.json, service worker with static asset caching, app icons, "Install as App" banner on mobile
- Feature: update.sh — one-command update script (git pull + install + restart)
- Feature: Radio Health memory — stats remember last non-zero values instead of resetting to 0/0, shows "updated Xm ago" timestamp
- Feature: Project website at meshtastic.world
- Fix: Tracker marker always rendered on top of other node markers (custom Leaflet pane with higher z-index)
- License: Changed from MIT to GPL-3.0, added GPL headers to all source files, added GitHub Sponsors funding config
- Meta: Added .github/FUNDING.yml for GitHub Sponsors

## v2.0.11
- Feature: Radio vs MQTT packet breakdown in Stats — Packets (24h) card now shows split between radio and MQTT received packets with percentages
- Feature: okay_to_mqtt checkbox in Config → MQTT tab — controls whether your node packets can be forwarded to MQTT by other nodes
- Fix: Docker image now supports Apple Silicon (arm64) — multi-platform build (linux/amd64 + linux/arm64)
- Fix: Docker frontend files always updated on container restart — fresh HTML/CSS copied from image on startup (fixes stale version after docker compose pull)

## v2.0.10
- Fix: Docker volume no longer overwrites frontend files on container update — fresh HTML/CSS copied from image on every startup
- Fix: entrypoint.sh version string updated

## v2.0.9
- Fix: WebSocket JSON parse errors no longer crash message handlers in config.html, stats.html, messages.html (try/catch added, matching index.html pattern)
- Fix: Device disconnect banner in config.html now clears automatically when device reconnects
- Fix: MapReportSettings field name corrected: `publish_secs` → `publish_interval_secs` (fixes MQTT Map Reporting save error)
- Fix: Map Reporting publish interval minimum set to 3600s (firmware enforced minimum)
- Fix: MQTT config persistence after device reboot — added write delay before reboot, config reloads automatically after reconnect
- Fix: Relay node name collision in Stats "Via" column — last-byte relay IDs (≤0xFF) no longer falsely resolved to wrong node names
- Fix: Config page shows yellow "Device disconnected" banner during serial reconnect cycle
- Fix: showAlert() auto-dismisses success/info alerts after 5s; warning/error alerts persist until resolved
- Feature: MQTT Uplink/Downlink toggles per channel in Config → Channels tab
- Feature: Config → MQTT tab now includes `okay_to_mqtt` field

## v2.0.8
- Power/MQTT/Display/Modules config tabs in config.html
- Device disconnect indicator (yellow "reconnecting" status)
- Fix: config checkboxes no longer reset after save (AttributeError on missing firmware fields)
- All config fields use `getattr(obj, field, default)` — safe across firmware versions
- Removed automatic `get_config` reload after save

## v2.0.7
- XSS fix: `escHtml()` in all frontend files
- Security: `sanitize_str/message/node_id()` for all radio input, `safe_json()` + 64KB WS limit
- Auto-update check via GitHub API (once per session)
- Stats WS message size reduced ~120KB → ~15KB
- Fix: topology zoom/pan, visibility handler, WS handshake log noise

## v2.0
- `frontend/config.html` — full device config (Device/LoRa/Position/Telemetry/Network/BT/Channels/Favorites)
- `frontend/messages.html` — standalone messages page
- Full channel editor with PSK management
- `TCPMeshtasticInterface` proxy class
- Unread badge on Messages nav via `BroadcastChannel`
- Three-layer node dedup (`_dedup_nodes()`)

## v1.19
- Serial uses Python Meshtastic API (`SerialMeshtasticInterface`) — no more subprocess
- `_run_serial()`, `_on_serial_packet()`, `_handle_traceroute_packet()`
- Traceroute works without pausing listener (serial + TCP)
- `Via` column in Most Active Nodes
- DM button in Messages + No-GPS panel, TR button in No-GPS panel

## v1.16
- `TCPMeshtasticInterface` class wrapping `meshtastic.tcp_interface.TCPInterface`
- `_run_tcp()` + `_on_tcp_packet()` — TCP listener via Python API (no CLI subprocess)
- Packet parsers: `parse_node_info/position/telemetry/text_from_packet()`

## v1.13
- Traceroute: `run_traceroute()`, `parse_traceroute_output()`, serial/TCP handling
- Earth curvature correction in `checkLOS()` (`R_eff = 8500000m`)
- `source` field on nodes: `'memory'`/`'live'`
- Default TTL changed: 7 days → 48 hours

## v1.12
- TCP connection support (`--host` flag), runtime USB↔TCP switching
- Config persistence (`config.json`), `connection_status` WS message
- Radio Stats panel with localStats telemetry

## v1.11
- LOS panel with terrain profile, Chart.js, Open-Elevation API
- `checkLOS()` with Fresnel zone (868MHz), `fresnelRadius()`, `interpolatePoints()`

## v1.10
- Own tracker blue marker, distance in popup, role field, "Hide unknown hops" filter

## v1.9 — v1.8
- Safari detection + WS delays
- Direct connection lines (SNR color-coded), heat map (leaflet.heat)
