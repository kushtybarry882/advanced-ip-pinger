"""
IP PINGER
Fast continuous RGB IP monitor with a cool banner.
Pings a host over and over, cycling RGB colours on every ping.
When 5 pings in a row fail, it stops and shows a detailed report.
Works on Windows (and Linux/macOS). Requires Python 3.8+.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import ipaddress
import json
import platform
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from typing import List, Optional

# ---------------------------------------------------------------------------
# RGB / ANSI colour helpers
# ---------------------------------------------------------------------------

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"

# Windows: enable ANSI/VT100 processing so colours actually render.
if platform.system() == "Windows":
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
    mode = ctypes.c_uint32()
    kernel32.GetConsoleMode(handle, ctypes.byref(mode))
    mode.value |= 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    kernel32.SetConsoleMode(handle, mode)


def set_always_on_top() -> None:
    """Keep the console window on top of all other windows (Windows only)."""
    if platform.system() != "Windows":
        return
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = kernel32.GetConsoleWindow()
        if hwnd == 0:
            return
        # HWND_TOPMOST = -1 ; SWP_NOMOVE | SWP_NOSIZE = 0x0003
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0003)
    except Exception:
        pass


def set_console_title(title: str) -> None:
    """Update the console window title (xterm-compatible on other platforms)."""
    try:
        if platform.system() == "Windows":
            ctypes.windll.kernel32.SetConsoleTitleW(title)
        else:
            sys.stdout.write(f"\x1b]2;{title}\x07")
            sys.stdout.flush()
    except Exception:
        pass


def alert_on_down() -> None:
    """Beep and briefly flash the taskbar button when the host goes down."""
    try:
        sys.stdout.write("\a")
        sys.stdout.flush()
    except Exception:
        pass
    if platform.system() != "Windows":
        return
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return
        user32.MessageBeep(0x00000030)  # MB_ICONEXCLAMATION

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("hwnd", ctypes.c_void_p),
                ("dwFlags", ctypes.c_uint),
                ("uCount", ctypes.c_uint),
                ("dwTimeout", ctypes.c_uint),
            ]

        FLASHW_ALL = 0x00000003
        FLASHW_TIMERNOFG = 0x0000000C
        info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd,
                          FLASHW_ALL | FLASHW_TIMERNOFG, 4, 120)
        user32.FlashWindowEx(ctypes.byref(info))
    except Exception:
        pass


set_always_on_top()

# Force UTF-8 output so RGB codes + symbols don't crash on Windows (cp1252).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass


def rgb(r: int, g: int, b: int) -> str:
    """Return an ANSI true-colour foreground escape sequence."""
    return f"\x1b[38;2;{r};{g};{b}m"


def wheel(pos: int) -> tuple[int, int, int]:
    """Rainbow colour wheel. pos 0-255 -> (r, g, b)."""
    pos = pos % 256
    if pos < 85:
        return (255 - pos * 3, pos * 3, 0)
    if pos < 170:
        pos -= 85
        return (0, 255 - pos * 3, pos * 3)
    pos -= 170
    return (pos * 3, 0, 255 - pos * 3)


def gradient(text: str, start: int = 0, step: int = 8) -> str:
    """Apply a rainbow gradient across a string."""
    out: List[str] = []
    for i, ch in enumerate(text):
        r, g, b = wheel((start + i * step) % 256)
        out.append(f"{rgb(r, g, b)}{ch}")
    return "".join(out) + RESET


GREEN = rgb(0, 255, 120)
RED = rgb(255, 40, 40)
ORANGE = rgb(255, 120, 0)
YELLOW = rgb(255, 220, 0)


# ---------------------------------------------------------------------------
# Fast native ping (Windows: IcmpSendEcho, no subprocess overhead)
# ---------------------------------------------------------------------------

if platform.system() == "Windows":
    import ctypes

    try:
        _iphlpapi = ctypes.windll.iphlpapi
        _iphlpapi.IcmpCreateFile  # attribute check
    except Exception:
        _iphlpapi = ctypes.windll.icmp

    class IP_OPTION_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("Ttl", ctypes.c_ubyte),
            ("Tos", ctypes.c_ubyte),
            ("Flags", ctypes.c_ubyte),
            ("OptionsSize", ctypes.c_ubyte),
            ("OptionsData", ctypes.c_char_p),
        ]

    class ICMP_ECHO_REPLY(ctypes.Structure):
        _fields_ = [
            ("Address", ctypes.c_ulong),
            ("Status", ctypes.c_ulong),
            ("RoundTripTime", ctypes.c_ulong),
            ("DataSize", ctypes.c_ushort),
            ("Reserved", ctypes.c_ushort),
            ("Data", ctypes.c_char_p),
            ("Options", IP_OPTION_INFORMATION),
        ]


@dataclass
class PingResult:
    host: str
    success: bool
    rtt_ms: Optional[float] = None
    ip: Optional[str] = None
    ttl: Optional[int] = None
    error: Optional[str] = None


def _icmp_ping_windows(host: str, timeout_ms: int) -> PingResult:
    ip = socket.gethostbyname(host)  # raises on bad hostnames -> resolved by caller
    dest = ctypes.c_ulong(struct.unpack("<I", socket.inet_aton(ip))[0])
    handle = _iphlpapi.IcmpCreateFile()  # type: ignore[attr-defined]
    try:
        request = b"IP PINGER FAST"
        request_size = len(request)
        reply_len = ctypes.sizeof(ICMP_ECHO_REPLY) + request_size + 8  # type: ignore[name-defined]
        reply_buffer = ctypes.create_string_buffer(reply_len)
        options = IP_OPTION_INFORMATION(128, 0, 0, 0, None)  # type: ignore[name-defined]
        ret = _iphlpapi.IcmpSendEcho(  # type: ignore[attr-defined]
            handle,
            dest,
            request,
            request_size,
            ctypes.byref(options),
            reply_buffer,
            reply_len,
            timeout_ms,
        )
        if ret > 0:
            reply = ctypes.cast(
                reply_buffer, ctypes.POINTER(ICMP_ECHO_REPLY)  # type: ignore[name-defined]
            ).contents
            if reply.Status == 0:  # IP_SUCCESS
                return PingResult(
                    host=host, success=True,
                    rtt_ms=float(reply.RoundTripTime),
                    ip=ip, ttl=int(reply.Options.Ttl) or None,
                )
        return PingResult(host=host, success=False, ip=ip)
    finally:
        try:
            _iphlpapi.IcmpCloseHandle(handle)  # type: ignore[attr-defined]
        except Exception:
            pass


def _subprocess_ping(host: str, timeout_ms: int) -> PingResult:
    """Fallback: system ping command."""
    system = platform.system()
    try:
        if system == "Windows":
            cmd = ["ping", "-n", "1", "-w", str(timeout_ms), host]
            creationflags = 0
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                creationflags = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=(timeout_ms / 1000.0) + 2, creationflags=creationflags,
            )
            text = proc.stdout
            host_ip = None
            m = re.search(r"\[([\d.]+)\]", text) or re.search(r"reply from ([\d.]+)", text, re.I)
            if m:
                host_ip = m.group(1)
            m = re.search(r"time[<=](\d+)\s*ms", text, re.I)
            ttl_m = re.search(r"ttl[=<](\d+)", text, re.I)
            ttl = int(ttl_m.group(1)) if ttl_m else None
            if m:
                return PingResult(host=host, success=True, rtt_ms=float(m.group(1)), ip=host_ip, ttl=ttl)
            if re.search(r"Reply from", text, re.I):
                return PingResult(host=host, success=True, ip=host_ip, ttl=ttl)
            return PingResult(host=host, success=False, ip=host_ip)
        else:
            timeout_sec = max(1, timeout_ms / 1000.0)
            cmd = ["ping", "-c", "1", "-W", str(int(timeout_sec)), host]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec + 2)
            text = proc.stdout
            m = re.search(r"time[=<]([\d.]+)\s*ms", text, re.I)
            ip = None
            m2 = re.search(r"\(([\d.]+)\)", text)
            if m2:
                ip = m2.group(1)
            ttl_m = re.search(r"ttl=(\d+)", text, re.I)
            ttl = int(ttl_m.group(1)) if ttl_m else None
            if m:
                return PingResult(host=host, success=True, rtt_ms=float(m.group(1)), ip=ip, ttl=ttl)
            if re.search(r"bytes from", text, re.I):
                return PingResult(host=host, success=True, ip=ip, ttl=ttl)
            return PingResult(host=host, success=False, ip=ip)
    except Exception:
        return PingResult(host=host, success=False, error="ping failed")


def ping_once(host: str, timeout_ms: int = 1000) -> PingResult:
    """Ping once, as fast as possible."""
    try:
        if platform.system() == "Windows":
            return _icmp_ping_windows(host, timeout_ms)
        return _subprocess_ping(host, timeout_ms)
    except socket.gaierror:
        return PingResult(host=host, success=False, error="name resolution failed")
    except Exception:
        return _subprocess_ping(host, timeout_ms)


# ---------------------------------------------------------------------------
# Host info helpers (DNS, geo, ports)
# ---------------------------------------------------------------------------

COMMON_PORTS = [21, 22, 23, 25, 53, 80, 110, 139, 143, 443, 445,
                1433, 1521, 3306, 3389, 5432, 5900, 6379, 8080, 8443]


def resolve_ip(host: str) -> Optional[str]:
    try:
        return socket.gethostbyname(host)
    except Exception:
        return None


def resolve_all(host: str) -> List[str]:
    try:
        infos = socket.getaddrinfo(host, None)
        addrs: List[str] = []
        for fam, _, _, _, sockaddr in infos:
            addr = sockaddr[0]
            if addr not in addrs:
                addrs.append(addr)
        return addrs
    except Exception:
        return []


def reverse_dns(ip: str) -> Optional[str]:
    try:
        return socket.gethostbyaddr(ip)[0]
    except Exception:
        return None


def forward_confirms(ip: str, hostname: str) -> bool:
    """True if resolving the reverse-DNS hostname maps back to ip."""
    try:
        infos = socket.getaddrinfo(hostname, None)
        return any(str(i[4][0]) == ip for i in infos)
    except Exception:
        return False


def ip_type(ip: str) -> str:
    try:
        addr = ipaddress.ip_address(ip)
        if addr.is_loopback:
            return "loopback"
        return "private" if addr.is_private else "public"
    except ValueError:
        return "unknown"


def geo_lookup(ip: str) -> Optional[dict]:
    """Lightweight geo/ISP lookup (public IPs only). Fails silently offline."""
    try:
        addr = ipaddress.ip_address(ip)
        if addr.is_private or addr.is_loopback:
            return None
    except ValueError:
        return None
    try:
        url = (
            f"http://ip-api.com/json/{ip}"
            "?fields=status,country,countryCode,regionName,city,zip,"
            "lat,lon,timezone,isp,org,as"
        )
        with urllib.request.urlopen(url, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if data.get("status") == "success":
            return data
    except Exception:
        pass
    return None


def scan_common_ports(ip: Optional[str], ports: Optional[List[int]] = None,
                      timeout: float = 0.35, workers: int = 25) -> List[int]:
    """Check which common TCP ports are open. Returns list of open ports."""
    if not ip:
        return []
    ports = ports or COMMON_PORTS
    open_ports: List[int] = []

    def check(port: int) -> None:
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                open_ports.append(port)
        except Exception:
            pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(check, ports))
    return sorted(open_ports)


def format_duration(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def sparkline(values: List[float], width: int = 46) -> str:
    """Render a truecolor block sparkline of a series of values."""
    if not values:
        return DIM + "(no data)" + RESET
    if len(values) > width:
        indices = [int(i * (len(values) - 1) / (width - 1)) for i in range(width)]
        sample = [values[i] for i in indices]
    else:
        sample = list(values)
    mn, mx = min(sample), max(sample)
    if mx == mn:
        col = GREEN
        return col + ("▂" * len(sample)) + RESET + DIM + f"  (flat {mn:.1f} ms)" + RESET

    blocks = "▁▂▃▄▅▆▇█"
    out: List[str] = []
    for v in sample:
        t = (v - mn) / (mx - mn)  # 0 = best, 1 = worst
        r = int(t * 255)
        g = int((1 - t) * 255)
        b = 60
        idx = min(len(blocks) - 1, int(t * (len(blocks) - 1)))
        out.append(f"{rgb(r, g, b)}{blocks[idx]}")
    return "".join(out) + RESET + DIM + f"  ({mn:.1f} → {mx:.1f} ms)" + RESET


def loss_bar(success_pct: float, width: int = 24) -> str:
    filled = int(round((success_pct / 100.0) * width))
    filled = max(0, min(width, filled))
    col = GREEN if success_pct >= 90 else (YELLOW if success_pct >= 50 else RED)
    return col + "█" * filled + RESET + DIM + "░" * (width - filled) + RESET


# ---------------------------------------------------------------------------
# Banner
# ---------------------------------------------------------------------------

BANNER = r"""
  ____          _             __  __           _       _   _
 |  _ \        | |           |  \/  |         | |     | | (_)
 | |_) |_   _  | | ___   ___ | \  / | ___   __| | __ _| |_ _  ___ ___
 |  _ <| | | | | |/ _ \ / _ \| |\/| |/ _ \ / _` |/ _` | __| |/ __/ __|
 | |_) | |_| | | | (_) | (_) | |  | | (_) | (_| | (_| | |_| | (__\__ \
 |____/ \__,_| |_|\___/ \___/|_|  |_|\___/ \__,_|\__,_|\__|_|\___|___/

                            FAST  •  RGB  •  IP  PINGER
"""


def print_banner(phase: int = 0) -> None:
    lines = BANNER.strip("\n").split("\n")
    for i, line in enumerate(lines):
        if line.strip() == "":
            print()
            continue
        print(gradient(line, start=(phase + i * 4) % 256))
    print()


# ---------------------------------------------------------------------------
# Continuous monitor
# ---------------------------------------------------------------------------

@dataclass
class MonitorStats:
    host: str
    total_pings: int = 0
    received: int = 0
    rtts: List[float] = field(default_factory=list)
    first_alive: Optional[datetime.datetime] = None
    last_alive: Optional[datetime.datetime] = None
    went_down_at: Optional[datetime.datetime] = None
    started_at: Optional[datetime.datetime] = None
    stopped_by_user: bool = False
    ip: Optional[str] = None
    last_ttl: Optional[int] = None
    flaps: int = 0
    longest_dead_streak: int = 0
    _current_dead_streak: int = 0
    _last_state: Optional[str] = None

    @property
    def loss(self) -> float:
        if self.total_pings == 0:
            return 0.0
        return ((self.total_pings - self.received) / self.total_pings) * 100.0

    @property
    def success_pct(self) -> float:
        if self.total_pings == 0:
            return 0.0
        return (self.received / self.total_pings) * 100.0

    @property
    def avg_rtt(self) -> Optional[float]:
        return sum(self.rtts) / len(self.rtts) if self.rtts else None

    @property
    def min_rtt(self) -> Optional[float]:
        return min(self.rtts) if self.rtts else None

    @property
    def max_rtt(self) -> Optional[float]:
        return max(self.rtts) if self.rtts else None

    @property
    def jitter(self) -> Optional[float]:
        if len(self.rtts) < 2:
            return None
        diffs = [abs(self.rtts[i] - self.rtts[i - 1]) for i in range(1, len(self.rtts))]
        return sum(diffs) / len(diffs)

    def note_result(self, result: PingResult) -> None:
        self.total_pings += 1
        state = "up" if result.success else "down"
        if result.success:
            self.received += 1
            self._current_dead_streak = 0
            if result.rtt_ms is not None:
                self.rtts.append(result.rtt_ms)
            if result.ttl is not None:
                self.last_ttl = result.ttl
        else:
            self._current_dead_streak += 1
            self.longest_dead_streak = max(self.longest_dead_streak,
                                           self._current_dead_streak)

        # Flaps: up -> down transitions
        if self._last_state == "up" and state == "down":
            self.flaps += 1
        self._last_state = state


def monitor_host(host: str, delay: float = 0.05, timeout_ms: int = 1000) -> MonitorStats:
    """Ping forever until 5 pings fail in a row (or user hits Ctrl+C), then report."""
    stats = MonitorStats(host=host)
    stats.started_at = datetime.datetime.now()
    stats.ip = resolve_ip(host)

    print(f"{BOLD}Monitoring {host}{RESET}{DIM}  —  Ctrl+C to stop  —  auto-stops after 5 dead pings{RESET}\n")

    consecutive_failures = 0
    first_failure_at: Optional[datetime.datetime] = None
    wheel_pos = 0

    try:
        while True:
            result = ping_once(host, timeout_ms)
            stats.note_result(result)
            wheel_pos = (wheel_pos + 8) % 256
            host_col = rgb(*wheel(wheel_pos))
            stamp = f"{DIM}{datetime.datetime.now():%H:%M:%S}{RESET}"

            if result.success:
                consecutive_failures = 0
                first_failure_at = None
                now = datetime.datetime.now()
                if stats.first_alive is None:
                    stats.first_alive = now
                stats.last_alive = now
                rtt_txt = f"{result.rtt_ms:.1f} ms" if result.rtt_ms is not None else "<1 ms"
                ttl_txt = f" ttl={result.ttl}" if result.ttl else ""
                print(
                    f"{stamp} {host_col}●{RESET} {host:15s} {host_col}alive{RESET}  "
                    f"{rtt_txt:>7s}{DIM}{ttl_txt}{RESET}   {DIM}[{stats.total_pings}]{RESET}"
                )
            else:
                consecutive_failures += 1
                if first_failure_at is None:
                    first_failure_at = datetime.datetime.now()
                flap_txt = f"  ({consecutive_failures}/5 dead)"
                print(
                    f"{stamp} {RED}✗{RESET} {host:15s} {RED}down{RESET}   "
                    f"{DIM}[{stats.total_pings}]{flap_txt}{RESET}"
                )
                if consecutive_failures == 1:
                    alert_on_down()
                if consecutive_failures >= 5:
                    stats.went_down_at = first_failure_at
                    break

            avg = stats.avg_rtt
            set_console_title(
                f"IP PINGER │ {host} │ {'UP' if result.success else 'DOWN'}"
                + (f" {result.rtt_ms:.1f} ms" if result.rtt_ms is not None else "")
                + (f" │ avg {avg:.1f} ms" if avg is not None else "")
                + f" │ loss {stats.loss:.1f}% │ {stats.received}/{stats.total_pings}"
            )
            time.sleep(delay)
    except KeyboardInterrupt:
        print()
        print(f"{DIM}Stopped by user — building report...{RESET}")
        stats.stopped_by_user = True

    set_console_title("IP PINGER │ report")
    return stats


# ---------------------------------------------------------------------------
# Detailed report
# ---------------------------------------------------------------------------

BOX_W = 62


def _section(title: str) -> str:
    return f"\n{BOLD}{gradient(title, start=90, step=4)}{RESET}"


def _row(label: str, value: str) -> str:
    return f"  {DIM}{label:<16s}{RESET}: {value}"


def _divider() -> str:
    return DIM + "-" * BOX_W + RESET


def print_report(stats: MonitorStats, ports: Optional[List[int]] = None) -> None:
    ip = stats.ip or resolve_ip(stats.host)
    all_addrs = resolve_all(stats.host)
    rdns = reverse_dns(ip) if ip else None
    rdns_ok = forward_confirms(ip, rdns) if (ip and rdns) else False
    geo = geo_lookup(ip) if ip else None
    open_ports = scan_common_ports(ip, ports)

    stamp = f"{datetime.datetime.now():%Y-%m-%d  %H:%M:%S}"

    print()
    print(BOLD + "=" * BOX_W + RESET)
    title = f"SCAN COMPLETE — {stats.host}"
    print(f"{BOLD}{gradient(title, start=0, step=3)}{RESET}")
    print(f"{DIM}{stamp}{RESET}")
    print(BOLD + "=" * BOX_W + RESET)

    # ---- TARGET ----
    print(_section("▸ TARGET"))
    print(_row("Host", stats.host))
    if ip:
        print(_row("IP address", f"{ip}  {DIM}({ip_type(ip)}){RESET}"))
    else:
        print(_row("IP address", f"{RED}unresolvable{RESET}"))
    if all_addrs:
        shown = ", ".join(all_addrs[:5]) + (" …" if len(all_addrs) > 5 else "")
        print(_row("Resolves to", shown))
    if ip and rdns:
        confirm = f"{GREEN}confirmed{RESET}" if rdns_ok else f"{YELLOW}unconfirmed{RESET}"
        print(_row("Hostname", f"{rdns}  {DIM}({confirm}{DIM}){RESET}"))
    elif ip:
        print(_row("Hostname", f"{DIM}no reverse DNS{RESET}"))

    # ---- LOCATION (only for public IPs with net access) ----
    if ip:
        if geo:
            print(_section("▸ LOCATION"))
            cc = geo.get("countryCode", "")
            print(_row("Country", f"{geo.get('country', 'unknown')} {DIM}({cc}){RESET}"))
            print(_row("Region", geo.get("regionName", "unknown")))
            city = geo.get("city", "unknown")
            zipc = geo.get("zip")
            print(_row("City", f"{city}" + (f"  {DIM}{zipc}{RESET}" if zipc else "")))
            if geo.get("lat") is not None and geo.get("lon") is not None:
                print(_row("Coordinates", f"{geo['lat']:.4f}, {geo['lon']:.4f}"))
            if geo.get("timezone"):
                print(_row("Timezone", geo["timezone"]))
            print(_row("ISP", geo.get("isp", "unknown")))
            if geo.get("org") and geo["org"] != geo.get("isp"):
                print(_row("Org", geo["org"]))
            if geo.get("as"):
                print(_row("AS", geo["as"]))
        elif ip_type(ip) == "private":
            print(_section("▸ LOCATION"))
            print(_row("Network", f"private / LAN ({ip_type(ip)})"))
        else:
            print(_section("▸ LOCATION"))
            print(_row("Geo / ISP", f"{DIM}lookup unavailable (offline?){RESET}"))

    # ---- PERFORMANCE ----
    print(_section("▸ PERFORMANCE"))
    print(_row("Pings sent", str(stats.total_pings)))
    print(_row("Replies", f"{stats.received}  ({stats.success_pct:.1f}%)"))
    loss_col = RED if stats.loss > 50 else (YELLOW if stats.loss > 0 else GREEN)
    print(_row("Packet loss", f"{loss_col}{stats.loss:.1f}%{RESET}"))
    print(_row("Success bar", loss_bar(stats.success_pct)))
    if stats.rtts:
        print(_row("Min / Avg / Max",
                   f"{stats.min_rtt:.1f} / {stats.avg_rtt:.1f} / {stats.max_rtt:.1f} ms"))
        if stats.jitter is not None:
            print(_row("Jitter", f"{stats.jitter:.1f} ms"))
        if stats.last_ttl is not None:
            print(_row("TTL (last)", str(stats.last_ttl)))
        print(_row("RTT graph", sparkline(stats.rtts)))

    # ---- UPTIME ----
    print(_section("▸ UPTIME"))
    if stats.first_alive and stats.last_alive:
        alive_dur = (stats.last_alive - stats.first_alive).total_seconds()
        print(_row("Alive for",
                   f"{format_duration(alive_dur)}  "
                   f"({stats.first_alive:%H:%M:%S} → {stats.last_alive:%H:%M:%S})"))
        print(_row("First reply", f"{stats.first_alive:%H:%M:%S}"))
        print(_row("Last reply", f"{stats.last_alive:%H:%M:%S}"))
    elif stats.total_pings:
        print(_row("Alive for", f"{RED}never came online{RESET}"))
    print(_row("Flaps", f"{stats.flaps} {DIM}(up→down transitions){RESET}"))
    print(_row("Longest dead", f"{stats.longest_dead_streak} consecutive ping(s)"))
    if stats.started_at:
        print(_row("Session", format_duration(
            (datetime.datetime.now() - stats.started_at).total_seconds())))

    # ---- STATUS ----
    print(_section("▸ STATUS"))
    if stats.went_down_at is not None:
        print(_row("Result", f"{RED}{BOLD}WENT DOWN at {stats.went_down_at:%H:%M:%S}{RESET}"))
    elif stats.stopped_by_user:
        print(_row("Result", f"{GREEN}STILL ALIVE{RESET} {DIM}(stopped by you){RESET}"))
    else:
        print(_row("Result", f"{GREEN}STILL ALIVE{RESET}"))

    # ---- PORTS ----
    if ip:
        print(_section("▸ PORTS"))
        if open_ports:
            print(_row("Open ports",
                       f"{GREEN}{', '.join(str(p) for p in open_ports)}{RESET}"))
        else:
            print(_row("Open ports", "none responded"))
        checked = len(ports) if ports else len(COMMON_PORTS)
        print(_row("Port check", f"{checked} common TCP ports"))
        if stats.went_down_at is not None:
            print(_row("Note", f"{DIM}host is down — ports refused/filtered{RESET}"))

    print(BOLD + "=" * BOX_W + RESET)
    print()


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------

def parse_hosts(raw: str) -> List[str]:
    parts = re.split(r"[\s,]+", raw.strip())
    return [p for p in parts if p]


def dedupe(hosts: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for h in hosts:
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fast continuous RGB IP pinger with a cool banner."
    )
    parser.add_argument(
        "hosts",
        nargs="*",
        help="IP addresses or hostnames to monitor (space or comma separated).",
    )
    parser.add_argument(
        "-f", "--file",
        help="Path to a file containing hosts (one per line).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.05,
        help="Seconds between pings (default: 0.05, ~20 pings/sec).",
    )
    parser.add_argument(
        "-t", "--timeout",
        type=int,
        default=1000,
        help="Ping timeout in milliseconds (default: 1000).",
    )
    parser.add_argument(
        "--ports",
        help="Comma separated TCP ports to check in the report (default: 20 common ports).",
    )
    parser.add_argument(
        "--no-banner",
        action="store_true",
        help="Skip the banner.",
    )
    return parser


def parse_ports(raw: Optional[str]) -> Optional[List[int]]:
    if not raw:
        return None
    ports: List[int] = []
    for part in re.split(r"[\s,]+", raw.strip()):
        if not part:
            continue
        try:
            p = int(part)
            if 1 <= p <= 65535:
                ports.append(p)
        except ValueError:
            pass
    return ports or None


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if not args.no_banner:
        print_banner(phase=0)

    ports = parse_ports(args.ports)

    hosts: List[str] = list(args.hosts)

    if args.file:
        try:
            with open(args.file, "r", encoding="utf-8") as fh:
                hosts.extend(line.strip() for line in fh if line.strip())
        except OSError as exc:
            print(f"{RED}Error reading file:{RESET} {exc}")
            return 1

    hosts = dedupe(hosts)

    # Interactive mode: just double-clicked the file.
    if not hosts:
        print(f"{DIM}Enter an IP / hostname (space or comma separated for several).{RESET}")
        print(f"{DIM}Press Enter on a blank line, or type 'quit' to exit.{RESET}\n")
        while True:
            try:
                user_input = input(f"{BOLD}IP here >{RESET} ")
            except (EOFError, KeyboardInterrupt):
                print()
                set_console_title("IP PINGER")
                return 0
            trimmed = user_input.strip()
            if trimmed.lower() in ("quit", "exit", "q", ""):
                set_console_title("IP PINGER")
                return 0
            interactive_hosts = dedupe(parse_hosts(trimmed))
            if not interactive_hosts:
                print(f"{RED}No hosts entered. Try again.{RESET}")
                continue

            for h in interactive_hosts:
                stats = monitor_host(h, delay=max(0.01, args.delay), timeout_ms=max(100, args.timeout))
                print_report(stats, ports)
            print()
        return 0

    # CLI mode: monitor each host in order.
    for h in hosts:
        stats = monitor_host(h, delay=max(0.01, args.delay), timeout_ms=max(100, args.timeout))
        print_report(stats, ports)

    set_console_title("IP PINGER")
    return 0


if __name__ == "__main__":
    sys.exit(main())
