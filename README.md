# ImmersivePoker

Real-time Texas Hold'em No-Limit for LAN play, with a PC table view and phone-first player view. The server is a single FastAPI app with WebSocket updates and a full game engine (blinds, betting rounds, showdown, rebuys, and tournament flow).

## Highlights

- Fast, synchronized gameplay on any device with a modern browser
- PC table view for the room display and phone view for private hands and actions
- Built-in tournament loop with blinds, rebuys, victory screen, and leaderboard
- Optional internet play via Cloudflare Tunnel (cloudflared)

## Requirements

- Windows (scripts are Windows-focused)
- Python 3.9+ and pip

## Quickstart (LAN only)

### 1) Create and activate a venv

PowerShell:

```powershell
python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
.\.venv\Scripts\Activate.ps1
```

Command Prompt:

```bat
python -m venv .venv
.\.venv\Scripts\activate.bat
```

### 2) Install dependencies

```bash
pip install "uvicorn[standard]" fastapi treys websockets
```

### 3) Run the server

```bash
python poker.py
```

The console prints:

- Session code (4 letters)
- PC table view: http://`<your-ip>`:8000/table
- Player join page: http://`<your-ip>`:8000/join

Open the table view on the PC and the join page on each phone.

## Windows scripts (one-click setup)

### lancer-poker.ps1 (recommended for internet play)

This script:

- Creates .venv and installs dependencies if missing
- Adds a Windows firewall rule for port 8000
- Kills any process already listening on 8000
- Starts the FastAPI server
- Starts Cloudflare Tunnel and prints the public URL

Run it as admin:

```powershell
.\lancer-poker.ps1
```

### Lancer-poker.bat

This is a convenience wrapper that opens PowerShell and runs lancer-poker.ps1:

```bat
Lancer-poker.bat
```

Note: The PowerShell script requires cloudflared.exe in the project root, so it is best used for internet mode. For LAN-only play, run poker.py directly.

## Internet mode (Cloudflare Tunnel)

1) Download Cloudflare Tunnel for Windows.
2) Rename the binary to cloudflared.exe.
3) Place cloudflared.exe next to poker.py.
4) Run lancer-poker.ps1 (or Lancer-poker.bat).

The script prints:

- LAN URLs for local devices
- A public trycloudflare.com URL for remote players

Manual tunnel (optional, in a separate terminal):

```powershell
.\cloudflared.exe tunnel --url http://localhost:8000
```

Use the public URL with /table and /join appended.

## Deep dive: how the game works

### Server lifecycle

- A 4-letter SESSION_CODE is generated at startup.
- background_ticker() runs every 0.5s to:
  - advance blind levels
  - auto-start the next hand
  - resolve victory and leaderboard phases
  - broadcast state to all clients

### Game state machine

The Game class drives everything. Phases are:

- waiting -> preflop -> flop -> turn -> river -> showdown
- victory -> leaderboard -> waiting (new tournament)

Key logic:

- start_hand() posts blinds, deals hole cards, and sets the first player to act.
- handle_action() applies fold/check/call/raise/all-in and updates current_bet and min_raise.
- _street_complete() checks if all active players have acted and matched the bet.
- _next_street() collects bets, deals community cards, and can chain streets if everyone is all-in.
- _showdown() builds side pots and uses treys to score each remaining hand.
- Rebuys are handled by a vote at the end of a hand. (One rebuy by person and none in case of 1v1 because refusing a rebuy in a 1v1 config is basically a win so don't bother lmao)

### Public vs private state

- public_state() is sent to the table view. It includes board cards, pot, bets, seats, and visible statuses. Hole cards are hidden until showdown.
- private_state(pid) is sent only to a player. It includes hole cards, legal actions, to-call, min/max raise, and the player-only rebuy/vote UI state.

### WebSocket topology

- Table view: /ws/table
  - Receives public state only
  - Does not send actions
- Player view: /ws/player/{pid}?token=...
  - Receives private state for that player
  - Sends actions as JSON {action, amount}

### PC table view

The PC view is a single HTML page served at /table. It:

- Renders seats around an oval table with role chips (D/SB/BB)
- Shows board cards, pot size, and bet chips
- Animates bet collection into the pot using pending_collect
- Displays hand history, winner banners, rebuy requests, and the victory/leaderboard overlays
- Hosts the configuration dialog for blind structure and starting stack

### Phone player view (card-like UI)

Players join at /join, receive a pid/token pair, then get redirected to /play.

The phone UI:

- Shows large card faces with suit icons to mimic a real hand
- Highlights your turn and lists only legal actions
- Provides a raise slider, manual input, and quick-bet buttons
- Shows a mini board, pot, to-call, and blind timer
- Displays rebuy requests and vote buttons

Dev-only cheat mode: entering a raise amount of precisely 2611 chips enables a card-swap UI and calls /api/cheat/swap. This is useful for testing and should be disabled for real games (or kept a secret if you wanna tweak the odds 😈)

## API reference (boring, don't read unless you wanna fork)

- GET /table: PC table view
- GET /join: join screen
- GET /play: phone player view
- POST /api/config: set starting stack and blind structure
- POST /api/join: join a game with code and name
- POST /api/start: start the first hand
- POST /api/leave: leave the table
- POST /api/rebuy/request: request a rebuy
- POST /api/rebuy/vote: vote on a rebuy request
- POST /api/cheat/swap: dev-only card swap
- WS /ws/table: table stream (public state)
- WS /ws/player/{pid}: player stream (private state)

## Configuration model

- starting_stack: initial chips for each player
- blind_structure: list of levels with {sb, bb, duration}
  - duration is in seconds (the UI lets you enter minutes)

## Security notes

(I coded the whole game in a single night during a boys trip because we wanted to play Poker without cards nor chips at our disposal so it's not secured at all.)

- This is designed for trusted LAN environments.
- The join code and per-player token are not a full security model.
- If exposing to the internet, keep the URL private and consider running only for private events.

## Contributing

Issues, pull requests and forks are welcome and appreciated.

## License

MIT
