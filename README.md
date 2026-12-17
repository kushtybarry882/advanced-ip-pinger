A fast, continuous RGB IP monitor with a cool banner — watches a host live and
keeps its console window always on top. Everything stays in the terminal.

## How it works

- Pings the host **over and over** (~20 pings/sec by default)
- Every ping line is timestamped and cycles a **rainbow RGB colour**; dead pings show red
- **Beeps and flashes the taskbar** the moment the host goes down
- Console **title bar shows live status** (host / UP / DOWN / loss / avg RTT)
- If **5 pings in a row fail**, it stops and prints a detailed report:
  - **Target** — host, IP, IP type, all resolved addresses, reverse DNS with forward-confirm check
  - **Location** — country, region, city, coordinates, timezone, ISP / Org / AS
  - **Performance** — pings sent, replies %, packet loss, success bar, min/avg/max, **jitter**, last TTL, **truecolor RTT sparkline**
  - **Uptime** — how long the host was alive, first/last reply, **flap counter**, longest dead streak, session time
  - **Status** — WENT DOWN at … or STILL ALIVE
  - **Ports** — open ports among common TCP ports
- Press **Ctrl+C** at any time to stop early and see the same report
- Console window is kept **always on top** so it stays visible over your browser

## Usage

```bash
# Interactive mode (just open / double-click the file)
python ip_pinger.py

# Monitor a single host
python ip_pinger.py 1.1.1.1

# Monitor several hosts (one at a time)
python ip_pinger.py 8.8.8.8 1.1.1.1

# Monitor hosts from a file
python ip_pinger.py -f hosts.txt

# Faster pings / custom port check
python ip_pinger.py 1.1.1.1 --delay 0.02 --ports 22,80,443,8080
```

## Options

| Option | Description |
|--------|-------------|
| `hosts` | IPs or hostnames to monitor (space or comma separated) |
| `-f, --file` | File with hosts (one per line) |
| `--delay` | Seconds between pings (default: 0.05 ≈ 20 ping/s) |
| `-t, --timeout` | Ping timeout in ms (default: 1000) |
| `--ports` | Comma separated TCP ports to check in the report |
| `--no-banner` | Skip the RGB banner |

## Example output

```
▸ TARGET
  Host            : 8.8.8.8
  IP address      : 8.8.8.8  (public)
  Resolves to     : 8.8.8.8
  Hostname        : dns.google  (confirmed)
▸ LOCATION
  Country         : United States (US)
  City            : Ashburn
  ISP             : Google LLC
  AS              : AS15169 Google LLC
▸ PERFORMANCE
  Packet loss     : 0.0%
  Success bar     : ████████████████████████
  Min / Avg / Max : 10.5 / 14.2 / 18.0 ms
  Jitter          : 2.5 ms
  RTT graph       : ▁▃▅█  (10.5 → 18.0 ms)
```
