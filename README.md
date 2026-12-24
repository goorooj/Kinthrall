# Kinthrall — ConanKindroidBridge

**Kinthrall** is the companion Python 3.11+ middleware for the **[ConanKindroidBridge](https://steamcommunity.com/sharedfiles/filedetails/?id=3853517294)** mod for **Conan Exiles Enhanced (UE 5.8.2)**. It links in-game thralls to [Kindroid](https://kindroid.ai/) AI companions for live 2-way local chat, autonomous actions, Living Settlements furniture use, emotes, and persistent world awareness.

- **Steam Workshop Mod (Core):** https://steamcommunity.com/sharedfiles/filedetails/?id=3853517294 (Workshop ID: `3853517294`)
- **Optional Devious Desires Addon:** https://steamcommunity.com/sharedfiles/filedetails/?id=3856342142 (Workshop ID: `3856342142`) — only install on servers/clients running **Devious Desires Enhanced** (`3731681816`)

> **Who needs this?**
> - **Players joining a Dedicated Server** only need the mod from [Steam Workshop (`3853517294`)](https://steamcommunity.com/sharedfiles/filedetails/?id=3853517294). They do **not** need Python or this bridge.
> - **Only the Dedicated Server host** (or a **Single-Player / Co-op host**) runs this bridge on the same machine as the game/server.

---

## Features

- **In-Game Thrall Linking:** Hold interact on any owned thrall and choose **Connect Kindroid** from the radial menu to enter a Kindroid ID and (optionally) your own Kindroid API key.
- **Per-Player API Key Privacy Choice (Local-Only vs 24/7 Server):** Players choose via an in-game checkbox whether to:
  - **Keep their API key strictly on their own PC** (*unchecked*): key is never sent to the server, prompts are sent directly from the player's client to `https://api.kindroid.ai` via UE5 `ModHttp` (no Python needed on players' PCs), and their Kin automatically goes offline when they close the game.
  - **Keep their Kin online 24/7** (*checked*): key travels over a Reliable Server RPC to `player_api_keys.json` (gitignored, redacted in logs) so the Kin stays alive even when the player logs off.
- **Live 2-Way Local Chat (Vanilla & Tot! Chat 2 Enhanced):** Nearby linked thralls hear Local Chat, respond in character under their real in-game names (updating live on rename), and can converse with each other autonomously. Automatically detects and integrates with **Tot! Chat 2 (Enhanced)** via its official `Tot_I_ChatChannelObserver` / `MainLocal` API when installed, with zero hard dependency for vanilla servers.
- **Autonomous Thrall Movement, Landmarks & Actions:** Kin-thralls read their live inventory (expanded to 20 slots by default for linked Kins), equip weapons/tools, follow/guard/scout, switch combat stances, and walk autonomously using Conan's native NavMesh/AI movement (supporting `[MOVE: WANDER]`, `[MOVE: NORTH 15m]`, global Exiled Lands landmarks in `locations.json`, and **per-player personal landmarks** saved in-game via `!landmark <Name>` or `[MARK: Name]` into `player_landmarks.json`).
- **Native Gathering, Workstation Crafting & Container Peek (v0.4.6):** Linked Kins harvest real Conan trees, rocks, ore nodes, and bushes with real tools (`[GATHER]`, with 90s stuck-node recovery and chained `[MOVE] + [GATHER]` via `ARRIVED`/`GATHER_COMPLETE` callbacks), peek inside nearby chests and benches within 8 m, store/take items (`[STORE]` / `[TAKE]`), and craft real vanilla Conan recipes at vanilla or modded workstations (`[CRAFT]`) with recipe & sub-ingredient hints.
- **24/7 World Awareness:** Supports idle heartbeats and off-grid travel simulation across named Exiled Lands and player-saved locations. See [`STEAM_MANUAL.txt`](STEAM_MANUAL.txt) for the complete player & host manual.
- **Optional Devious Desires Addon ([`Kinthrall_DeviousDesires` — Workshop `3856342142`](https://steamcommunity.com/sharedfiles/filedetails/?id=3856342142)):** Install this separate addon mod ONLY on servers/clients running **Devious Desires Enhanced** (`3731681816`), placed **after** both `Devious_Desires` and `ConanKindroidBridge` in your load order. It auto-registers with `ConanKindroidBridge` (zero extra `ModHttp.ini` setup, zero base-game overrides) and unlocks all 826 official Devious Desires animations: solo poses (`[POSE]`), layered arm poses (`[ARMS]`), layered eye/mouth expressions (`[FACE]`), synced 2-actor partner & carry scenes (`[PARTNER_POSE]` for Kin+Player and Kin+Kin with automatic break-out cleanup and live in-world feedback), and equipping collars/restraints from a thrall's inventory onto a partner (`[EQUIP_ON]`).
- **Localhost-Only Security:** Listens strictly on `http://127.0.0.1:8765`—no external firewall ports required.

---

## Quick Start (Windows Installer — Recommended!)

**No Python, no Git, no PowerShell, and no manual `ModHttp.ini` editing needed:**

1. Download **`Kinthrall_Setup.exe`** from the latest [**GitHub Release**](https://github.com/goorooj/Kinthrall/releases) and run the installer. *(If Windows SmartScreen warns about an unsigned app, click **More info → Run anyway**.)*
2. Open **Kinthrall Bridge** from the Desktop or Start Menu:
   - *(Optional)* Enter your fallback Kindroid API Key (`kn_...`) and click **Save Settings**.
   - Pick your auto-detected Conan Exiles or Dedicated Server folder and click **Patch ModHttp.ini (1-Click)**.
   - Click **▶ Start Bridge**, then launch Conan Exiles Enhanced!
3. All user settings, keys, Kins, and landmarks live in `%APPDATA%\Kinthrall`, so upgrading `Kinthrall_Setup.exe` preserves all your data. *(Dedicated server admins can also run `Kinthrall.exe --headless` from Task Scheduler or server scripts.)*

---

## Manual Setup (Python 3.11+ / Dedicated Server)

### 1. Install the Python Bridge on the Server Machine

Requires **Python 3.11+** on Windows.

```powershell
git clone https://github.com/goorooj/Kinthrall.git
cd Kinthrall
.\install_on_server.ps1
```

This creates a `.venv`, installs dependencies (`httpx`, `python-dotenv`, `pydantic`, `watchdog`), creates `.env` from `.env.example`, and runs `test_simulation.py`.

Next, open `.env` and set your fallback server API key:

```env
KINDROID_API_KEY=kn_your_key_here
```

*(Optional)* To store IPC scratch files on a small RAM disk instead of disk, run `.\setup_ramdisk.ps1` as Administrator (sets `IPC_DIR=R:/ConanBridge`).

### 2. Install the Mod & Whitelist Localhost HTTP

1. **Steam Workshop (Recommended):** Subscribe to **[Kindroid Bridge for Conan Exiles Enhanced (`3853517294`)](https://steamcommunity.com/sharedfiles/filedetails/?id=3853517294)** — or add `3853517294` to your Dedicated Server Launcher Mod List.
   *(Optional Devious Desires Addon: if your server runs Devious Desires Enhanced `3731681816`, also add **[Kinthrall - Devious Desires Addon (`3856342142`)](https://steamcommunity.com/sharedfiles/filedetails/?id=3856342142)** after both `3731681816` and `3853517294`.)*
   *(Manual alternative: copy `mod/ConanKindroidBridge.pak` — and optionally `mod/Kinthrall_DeviousDesires.pak` — from this repo into `<DedicatedServer>\ConanSandbox\Mods\` and add them to `modlist.txt`.)*
2. Copy **`ModHttp.ini`** from this repo into:
   ```text
   <DedicatedServer>\ConanSandbox\Saved\Config\WindowsServer\ModHttp.ini
   ```
   *(If `ModHttp.ini` already exists, append this block—keep the quotes around the URL so Unreal does not treat `//` as a comment):*
   ```ini
   [ConanKindroidBridge]
   AllowedOrigin="http://127.0.0.1:8765"
   ```

> **Single-Player / Co-op:** Copy `ModHttp.ini` to `<ConanExiles>\ConanSandbox\Saved\Config\Windows\ModHttp.ini` instead (or `WindowsEditor\ModHttp.ini` in the UE5 DevKit).

### 3. Run the Bridge & Server

```powershell
.\start_bridge.ps1
```

Confirm you see:

```text
Localhost HTTP bridge listening on http://127.0.0.1:8765
```

Then start your Conan Exiles Enhanced Dedicated Server (or Single-Player session).

---

## In-Game Usage

1. Hold interact on any thrall you own and open the radial menu.
2. Select **Connect Kindroid** (mind/speaking-head icon).
3. Enter your **Kindroid AI ID** (`ai_id` from Kindroid's API settings).
4. *(Optional)* Enter your personal **Kindroid API Key** (`kn_...`), and choose whether to check **Keep Kin online 24/7**:
   - **Unchecked (Local Only):** Your API key stays strictly on your own PC (approve `https://api.kindroid.ai` when Conan prompts you once) and your Kin goes offline when you close the game.
   - **Checked (Online 24/7):** Sends your key to the server's secure key vault so your Kin stays active 24/7 even while you are offline. Leave the key blank to use the server's default `.env` key.
5. Talk in **Local Chat**—nearby linked thralls will hear you, respond, and act on commands.

---

## Architecture Overview

```text
Conan Exiles Dedicated Server (ConanKindroidBridge.pak)
   │  ModController polls GET /outbox/lines & posts POST /inbox
   ▼  (127.0.0.1:8765 — localhost only, ModHttp.ini allowlisted)
Kinthrall Python Bridge (main.py)
   ├── http_bridge.py      Localhost HTTP server for UE5 ModHttp
   ├── ipc_bridge.py       Atomic file-based IPC queue (inbox/outbox)
   ├── world_engine.py     Routing, Kin-to-Kin chat, travel & heartbeat loop
   ├── parser.py           System prompt builder & action tag parser
   ├── registry.py         Persistent thrall ↔ Kindroid state (kin_registry.json)
   ├── key_vault.py        Server-side per-player API key store (player_api_keys.json)
   └── kindroid_client.py  Async Kindroid API client with per-player auth & cooldowns
```

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe test_simulation.py
```

---

## Security Notes

- **Never commit or share** `.env`, `player_api_keys.json`, or `kin_registry.json` (all are excluded in `.gitignore`).
- Player API keys are never persisted on thrall actors, replicated variables, or `kin_registry.json`, and are masked in all logs.

---

## License

MIT License — see [LICENSE](LICENSE).
