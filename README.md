# Kinthrall — ConanKindroidBridge

**Kinthrall** is the companion Python 3.11+ middleware for the **ConanKindroidBridge** mod for **Conan Exiles Enhanced (UE 5.8.2)**. It links in-game thralls to [Kindroid](https://kindroid.ai/) AI companions for live 2-way local chat, autonomous actions, and persistent world awareness.

> **Who needs this?**
> - **Players joining a Dedicated Server** only need the `ConanKindroidBridge.pak` mod (e.g., from Steam Workshop). They do **not** need Python or this bridge.
> - **Only the Dedicated Server host** (or a **Single-Player / Co-op host**) runs this bridge on the same machine as the game/server.

---

## Features

- **In-Game Thrall Linking:** Hold interact on any owned thrall and choose **Connect Kindroid** from the radial menu to enter a Kindroid ID and (optionally) your own Kindroid API key.
- **Per-Player API Key Vault:** Players can supply their own Kindroid API keys in-game via a masked input field. Keys travel directly Client → Server over a Reliable Server RPC, are stored strictly server-side in `player_api_keys.json` (gitignored, redacted in logs), and fall back to the host's `.env` key when left blank.
- **Live 2-Way Local Chat:** Nearby linked thralls hear Local Chat, respond in character under their real in-game names (including renamed thralls), and can converse with each other autonomously.
- **Autonomous Thrall Control:** Thralls read their live inventory, equip weapons from their backpack, follow/guard/scout, and switch combat engagement stances based on conversation and nearby threats.
- **24/7 World Awareness:** Supports idle heartbeats and off-grid travel simulation across named Exiled Lands locations (`locations.json`).
- **Localhost-Only Security:** Listens strictly on `http://127.0.0.1:8765`—no external firewall ports required.

---

## Quick Start (Dedicated Server)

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

1. Copy **`mod/ConanKindroidBridge.pak`** from this repo into:
   ```text
   <DedicatedServer>\ConanSandbox\Mods\ConanKindroidBridge.pak
   ```
   and add it to `<DedicatedServer>\ConanSandbox\Mods\modlist.txt`.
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
4. *(Optional)* Enter your personal **Kindroid API Key** (`kn_...`). Leave blank to use the server's default key in `.env`.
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
