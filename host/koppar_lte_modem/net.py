"""OS network interface discovery and LTE internet helpers (macOS and Linux).

Stdlib only. Discovers the Quectel EC25 USB CDC-ECM network interface
(VID 0x2C7C, PID 0x0125), inspects its OS link/IP/routing state, tests
connectivity strictly over that interface, and manages Linux udev rules.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

EC25_VID = 0x2C7C
EC25_PID = 0x0125
UDEV_DEST = Path("/etc/udev/rules.d/99-koppar-lte-modem.rules")

_IP_BOUND_IF = 25       # macOS IP_BOUND_IF
_IPV6_BOUND_IF = 125    # macOS IPV6_BOUND_IF


def _run(cmd: list[str], timeout: float = 2.5) -> tuple[int, str, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return -1, "", str(e)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    val = _read_text(path)
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


# ---- macOS pure parsers --------------------------------------------------


def _parse_macos_ioreg(text: str) -> tuple[str | None, str | None]:
    """Extract (bsd_name, driver) for the EC25 USB device from `ioreg -r -c IOUSBHostDevice -l`."""
    lines = text.splitlines()
    vid_re = re.compile(rf'"idVendor"\s*=\s*{EC25_VID}\b')
    pid_re = re.compile(rf'"idProduct"\s*=\s*{EC25_PID}\b')
    bsd_re = re.compile(r'"BSD Name"\s*=\s*"(en\d+)"')

    for i, line in enumerate(lines):
        if "<class IOUSBHostDevice," not in line:
            continue
        depth = line.find("+-o")
        if depth < 0:
            continue

        # Find end of this IOUSBHostDevice subtree.
        end = len(lines)
        for j in range(i + 1, len(lines)):
            pos = lines[j].find("+-o")
            if pos >= 0 and pos <= depth:
                end = j
                break

        # Match VID/PID against this device's own properties (before any child node)
        # so a parent USB hub does not falsely match an attached EC25.
        own_end = end
        for k in range(i + 1, end):
            if "+-o" in lines[k]:
                own_end = k
                break
        own_text = "\n".join(lines[i:own_end])
        if not (vid_re.search(own_text) and pid_re.search(own_text)):
            continue

        # Collect lines belonging to this EC25 device, excluding any nested USB devices.
        sub_lines: list[str] = []
        for k in range(i, end):
            if k > i and "<class IOUSBHostDevice," in lines[k]:
                break
            sub_lines.append(lines[k])

        bsd_name: str | None = None
        bsd_idx = -1
        for idx, sub_line in enumerate(sub_lines):
            m = bsd_re.search(sub_line)
            if m:
                bsd_name = m.group(1)
                bsd_idx = idx
                break
        if not bsd_name:
            continue

        driver = _extract_macos_driver("\n".join(sub_lines[:bsd_idx + 1]))
        if not driver:
            driver = _extract_macos_driver("\n".join(sub_lines))
        return bsd_name, driver

    return None, None


def _extract_macos_driver(text: str) -> str | None:
    for pat in (
        r'"IOUserClass"\s*=\s*"([^"]+)"',
        r'\+-o\s+(Apple(?:User|USB)(?:CDC)?(?:ECM|NCM)\w*)\b',
        r'"IOClass"\s*=\s*"(Apple(?:User|USB)(?:CDC)?(?:ECM|NCM)\w*)"',
        r'"UsbExclusiveOwner"\s*=\s*"(Apple[^"]+)"',
    ):
        matches = re.findall(pat, text)
        if matches:
            return matches[-1]
    return None


def _parse_macos_ifconfig(text: str) -> dict:
    """Parse `ifconfig <iface>` into link, mac, mtu, ipv4, ipv6."""
    link: str | None = None
    mac: str | None = None
    mtu: int | None = None
    ipv4: str | None = None
    ipv6: str | None = None

    m = re.search(r"\bmtu\s+(\d+)", text)
    if m:
        mtu = int(m.group(1))

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("status:"):
            link = line.split(":", 1)[1].strip() or None
        elif line.startswith("ether "):
            parts = line.split()
            if len(parts) >= 2:
                mac = parts[1]
        elif line.startswith("inet ") and ipv4 is None:
            parts = line.split()
            if len(parts) >= 2:
                try:
                    addr = ipaddress.IPv4Address(parts[1])
                    if not addr.is_unspecified and not addr.is_loopback:
                        ipv4 = str(addr)
                except ValueError:
                    pass
        elif line.startswith("inet6 ") and ipv6 is None:
            parts = line.split()
            if len(parts) >= 2:
                raw_addr = parts[1].split("%", 1)[0]
                try:
                    addr = ipaddress.IPv6Address(raw_addr)
                    if not addr.is_unspecified and not addr.is_link_local and not addr.is_loopback:
                        ipv6 = str(addr)
                except ValueError:
                    pass

    return {"link": link, "mac": mac, "mtu": mtu, "ipv4": ipv4, "ipv6": ipv6}


def _parse_macos_ipconfig_packet(text: str) -> dict:
    """Parse `ipconfig getpacket <iface>` for DHCP gateway and DNS servers."""
    gateway: str | None = None
    dns: list[str] = []

    m = re.search(r"^\s*router\s*\([^)]*\):\s*\{?([^}\n]+)\}?", text, re.M)
    if m:
        addrs = [a.strip() for a in re.split(r"[,\s]+", m.group(1).strip()) if a.strip()]
        if addrs:
            gateway = addrs[0]

    m = re.search(r"^\s*domain_name_server\s*\([^)]*\):\s*\{?([^}\n]+)\}?", text, re.M)
    if m:
        dns = [a.strip() for a in re.split(r"[,\s]+", m.group(1).strip()) if a.strip()]

    return {"gateway": gateway, "dns": dns}


def _parse_macos_service_order(text: str, iface: str) -> dict:
    """Parse `networksetup -listnetworkserviceorder` for a given BSD device."""
    header_re = re.compile(r"^\((\d+|\*)\)\s+(.+)$")
    dev_re = re.compile(r"^\(Hardware Port:.*?,\s*Device:\s*([^)]*)\)\s*$")

    cur_name: str | None = None
    cur_enabled: bool | None = None
    cur_order: int | None = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            cur_name = cur_enabled = cur_order = None
            continue
        hm = header_re.match(line)
        if hm:
            tag, name = hm.group(1), hm.group(2).strip()
            cur_name = name
            cur_enabled = tag != "*"
            cur_order = int(tag) if tag.isdigit() else None
            continue
        dm = dev_re.match(line)
        if dm and dm.group(1).strip() == iface:
            return {
                "service_name": cur_name,
                "service_enabled": cur_enabled,
                "service_order": cur_order,
            }

    return {"service_name": None, "service_enabled": None, "service_order": None}


def _parse_macos_netstat_bytes(text: str, iface: str) -> tuple[int | None, int | None]:
    """Parse `netstat -I <iface> -b` `<Link#...>` row into (rx_bytes, tx_bytes)."""
    for raw in text.splitlines():
        parts = raw.split()
        if len(parts) >= 10 and parts[0] == iface and parts[2].startswith("<Link#"):
            try:
                return int(parts[-5]), int(parts[-2])
            except ValueError:
                return None, None
    return None, None


# ---- OS discovery --------------------------------------------------------


def _find_macos_interface() -> dict | None:
    rc, ioreg_out, _ = _run(["ioreg", "-r", "-c", "IOUSBHostDevice", "-l"], timeout=3.0)
    if rc != 0:
        return None
    name, driver = _parse_macos_ioreg(ioreg_out)
    if not name:
        return None

    rc_ifc, ifc_out, _ = _run(["ifconfig", name], timeout=2.0)
    ifc = (
        _parse_macos_ifconfig(ifc_out)
        if rc_ifc == 0
        else {"link": None, "mac": None, "mtu": None, "ipv4": None, "ipv6": None}
    )

    _, pkt_out, _ = _run(["ipconfig", "getpacket", name], timeout=2.0)
    pkt = _parse_macos_ipconfig_packet(pkt_out)

    _, svc_out, _ = _run(["networksetup", "-listnetworkserviceorder"], timeout=2.5)
    svc = _parse_macos_service_order(svc_out, name)

    default_iface: str | None = None
    default_gw: str | None = None
    rc_rt, rt_out, _ = _run(["route", "-n", "get", "default"], timeout=2.0)
    if rc_rt == 0:
        m_if = re.search(r"^\s*interface:\s*(\S+)", rt_out, re.M)
        if m_if:
            default_iface = m_if.group(1)
        m_gw = re.search(r"^\s*gateway:\s*(\S+)", rt_out, re.M)
        if m_gw:
            default_gw = m_gw.group(1)

    _, ns_out, _ = _run(["netstat", "-I", name, "-b"], timeout=2.0)
    rx_bytes, tx_bytes = _parse_macos_netstat_bytes(ns_out, name)

    gateway = pkt["gateway"] or (default_gw if default_iface == name else None)

    return {
        "name": name,
        "driver": driver,
        "link": ifc["link"],
        "mac": ifc["mac"],
        "mtu": ifc["mtu"],
        "ipv4": ifc["ipv4"],
        "ipv6": ifc["ipv6"],
        "gateway": gateway,
        "dns": pkt["dns"],
        "is_default_route": default_iface == name,
        "default_interface": default_iface,
        "service_name": svc["service_name"],
        "service_enabled": svc["service_enabled"],
        "service_order": svc["service_order"],
        "rx_bytes": rx_bytes,
        "tx_bytes": tx_bytes,
    }


def _is_ec25_sysfs_device(dev_path: Path) -> bool:
    try:
        cur = dev_path.resolve()
    except OSError:
        return False
    target_vid = f"{EC25_VID:04x}"
    target_pid = f"{EC25_PID:04x}"
    for candidate in (cur, *cur.parents):
        vid = _read_text(candidate / "idVendor")
        pid = _read_text(candidate / "idProduct")
        if vid is not None and pid is not None:
            if vid.lower() == target_vid and pid.lower() == target_pid:
                return True
    return False


def _find_linux_interface(sys_net: Path = Path("/sys/class/net")) -> dict | None:
    """Discover the EC25 network interface from sysfs and enrich with `ip -j`."""
    if not sys_net.is_dir():
        return None
    try:
        entries = sorted(sys_net.iterdir(), key=lambda p: p.name)
    except OSError:
        return None

    match: Path | None = None
    for entry in entries:
        dev = entry / "device"
        if dev.exists() and _is_ec25_sysfs_device(dev):
            match = entry
            break
    if match is None:
        return None

    name = match.name
    driver: str | None = None
    drv_link = match / "device" / "driver"
    if drv_link.exists():
        try:
            driver = drv_link.resolve().name
        except OSError:
            pass

    link = _read_text(match / "operstate")
    mac = _read_text(match / "address")
    mtu = _read_int(match / "mtu")
    rx_bytes = _read_int(match / "statistics" / "rx_bytes")
    tx_bytes = _read_int(match / "statistics" / "tx_bytes")

    ipv4: str | None = None
    ipv6: str | None = None
    gateway: str | None = None
    default_iface: str | None = None

    rc_addr, addr_out, _ = _run(["ip", "-j", "addr", "show", "dev", name], timeout=2.0)
    if rc_addr == 0 and addr_out.strip():
        try:
            data = json.loads(addr_out)
            for item in data:
                for info in item.get("addr_info", []):
                    fam = info.get("family")
                    local = info.get("local")
                    if not local:
                        continue
                    if fam == "inet" and ipv4 is None:
                        try:
                            addr = ipaddress.IPv4Address(local)
                            if not addr.is_unspecified and not addr.is_loopback:
                                ipv4 = str(addr)
                        except ValueError:
                            pass
                    elif fam == "inet6" and ipv6 is None:
                        scope = info.get("scope")
                        if scope == "global" or scope is None:
                            try:
                                addr = ipaddress.IPv6Address(local)
                                if not addr.is_unspecified and not addr.is_link_local and not addr.is_loopback:
                                    ipv6 = str(addr)
                            except ValueError:
                                pass
        except (ValueError, TypeError):
            pass

    rc_rt, rt_out, _ = _run(["ip", "-j", "route", "show", "default"], timeout=2.0)
    if rc_rt == 0 and rt_out.strip():
        try:
            routes = json.loads(rt_out)
            if routes:
                default_iface = routes[0].get("dev")
            for rt in routes:
                if rt.get("dev") == name and rt.get("gateway"):
                    gateway = rt["gateway"]
                    break
        except (ValueError, TypeError):
            pass

    return {
        "name": name,
        "driver": driver,
        "link": link,
        "mac": mac,
        "mtu": mtu,
        "ipv4": ipv4,
        "ipv6": ipv6,
        "gateway": gateway,
        "dns": [],
        "is_default_route": default_iface == name,
        "default_interface": default_iface,
        "service_name": None,
        "service_enabled": None,
        "service_order": None,
        "rx_bytes": rx_bytes,
        "tx_bytes": tx_bytes,
    }


def find_interface() -> dict | None:
    """Return OS network interface details for the attached EC25, or None."""
    if sys.platform == "darwin":
        return _find_macos_interface()
    if sys.platform.startswith("linux"):
        return _find_linux_interface()
    return None


def linux_diagnostics() -> dict | None:
    """Return Linux udev / ModemManager status, or None on non-Linux hosts."""
    if not sys.platform.startswith("linux"):
        return None
    rc, out, _ = _run(["systemctl", "is-active", "ModemManager"], timeout=2.0)
    return {
        "udev_installed": UDEV_DEST.is_file(),
        "modem_manager_active": rc == 0 and out.strip() == "active",
    }


# ---- connectivity test ---------------------------------------------------


def _validate_bind_ip(source_ip: str) -> tuple[int, str] | None:
    """Parse a specific (non-unspecified) IP into (address_family, canonical_str), or None."""
    try:
        ip = ipaddress.ip_address(source_ip.split("%", 1)[0])
    except ValueError:
        return None
    if ip.is_unspecified:
        return None
    af = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    return af, socket.inet_ntop(af, ip.packed)


def check_connectivity(
    iface: str | None = None,
    source_ip: str | None = None,
    target: str | None = None,
    timeout: float = 4.0,
) -> dict:
    """Verify internet reachability strictly over the modem interface."""
    if iface is None or source_ip is None:
        info = find_interface()
        if info:
            iface = iface or info.get("name")
            source_ip = source_ip or info.get("ipv4") or info.get("ipv6")

    validated = _validate_bind_ip(source_ip) if source_ip else None
    is_v6 = validated is not None and validated[0] == socket.AF_INET6
    if target is None:
        target = "2606:4700:4700::1111" if is_v6 else "1.1.1.1"

    if not iface or validated is None:
        return {
            "reachable": False,
            "latency_ms": None,
            "interface": iface,
            "source_ip": source_ip,
            "target": target,
            "error": "no active modem network interface or IP address",
        }

    af, bind_ip = validated
    tcp_err: str | None = None

    try:
        with socket.socket(af, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            if sys.platform == "darwin":
                idx = socket.if_nametoindex(iface)
                if is_v6:
                    sock.setsockopt(socket.IPPROTO_IPV6, _IPV6_BOUND_IF, struct.pack("I", idx))
                else:
                    sock.setsockopt(socket.IPPROTO_IP, _IP_BOUND_IF, struct.pack("I", idx))
            elif sys.platform.startswith("linux"):
                so_bindtodevice = getattr(socket, "SO_BINDTODEVICE", 25)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, so_bindtodevice, iface.encode("ascii") + b"\x00")
                except OSError:
                    pass
            sock.bind((bind_ip, 0))
            t0 = time.monotonic()
            sock.connect((target, 443))
            rtt = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "reachable": True,
                "latency_ms": rtt,
                "interface": iface,
                "source_ip": bind_ip,
                "target": target,
                "error": None,
            }
    except OSError as e:
        tcp_err = str(e)

    wait_s = str(max(1, int(round(timeout))))
    if sys.platform == "darwin":
        if is_v6:
            cmd = ["ping6", "-c", "1", "-S", bind_ip, target]
        else:
            cmd = ["ping", "-c", "1", "-t", wait_s, "-S", bind_ip, target]
    elif sys.platform.startswith("linux"):
        cmd = ["ping", "-c", "1", "-W", wait_s, "-I", iface, target]
    else:
        return {
            "reachable": False,
            "latency_ms": None,
            "interface": iface,
            "source_ip": bind_ip,
            "target": target,
            "error": tcp_err or "connectivity check unsupported on this platform",
        }

    rc, out, err = _run(cmd, timeout=timeout + 2.0)
    if rc == 0:
        m = re.search(r"time=([\d.]+)\s*ms", out)
        latency = round(float(m.group(1)), 1) if m else None
        return {
            "reachable": True,
            "latency_ms": latency,
            "interface": iface,
            "source_ip": bind_ip,
            "target": target,
            "error": None,
        }

    return {
        "reachable": False,
        "latency_ms": None,
        "interface": iface,
        "source_ip": bind_ip,
        "target": target,
        "error": tcp_err or err.strip() or "unreachable",
    }


# ---- Linux udev & interface helpers --------------------------------------


def udev_rules_text() -> str:
    """Return the bundled 99-koppar-lte-modem.rules file text."""
    return (Path(__file__).parent / "data" / "99-koppar-lte-modem.rules").read_text(encoding="utf-8")


def install_udev_rules(dry_run: bool = False) -> dict:
    """Install Linux udev rules to /etc/udev/rules.d/ and reload udev."""
    rules = udev_rules_text()
    if not sys.platform.startswith("linux"):
        return {
            "installed": False,
            "path": str(UDEV_DEST),
            "reloaded": False,
            "needs_root": False,
            "hint": "udev rules are only used on Linux; macOS uses built-in AppleUserECM automatically.",
            "rules": rules,
        }

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if dry_run:
        return {
            "installed": UDEV_DEST.is_file(),
            "path": str(UDEV_DEST),
            "reloaded": False,
            "needs_root": not is_root,
            "hint": "sudo koppar-lte-modem data install-linux",
            "rules": rules,
        }

    if not is_root:
        return {
            "installed": False,
            "path": str(UDEV_DEST),
            "reloaded": False,
            "needs_root": True,
            "hint": "Run with root privileges: sudo koppar-lte-modem data install-linux",
            "rules": rules,
        }

    UDEV_DEST.parent.mkdir(parents=True, exist_ok=True)
    UDEV_DEST.write_text(rules, encoding="utf-8")
    os.chmod(UDEV_DEST, 0o644)

    rc1, _, _ = _run(["udevadm", "control", "--reload-rules"], timeout=5.0)
    rc2, _, _ = _run(
        ["udevadm", "trigger", "--subsystem-match=tty", "--subsystem-match=usb", "--subsystem-match=net"],
        timeout=5.0,
    )
    reloaded = rc1 == 0 and rc2 == 0
    hint = (
        "udev rules installed and reloaded."
        if reloaded
        else "udev rules installed; run 'sudo udevadm control --reload-rules && sudo udevadm trigger' or replug the modem."
    )
    return {
        "installed": True,
        "path": str(UDEV_DEST),
        "reloaded": reloaded,
        "needs_root": False,
        "hint": hint,
        "rules": rules,
    }


def bring_up_linux(iface_name: str) -> dict:
    """Ask NetworkManager to connect the modem ECM interface on Linux."""
    if not sys.platform.startswith("linux"):
        return {"ok": False, "method": None, "message": "not Linux"}

    if shutil.which("nmcli"):
        rc, out, err = _run(["nmcli", "device", "connect", iface_name], timeout=10.0)
        msg = (out or err or ("connected" if rc == 0 else "nmcli failed")).strip()
        return {"ok": rc == 0, "method": "nmcli", "message": msg}

    return {
        "ok": False,
        "method": None,
        "message": f"nmcli not found; run 'sudo dhclient {iface_name}' or 'sudo networkctl reconfigure {iface_name}'",
    }


# ---- canonical status summary --------------------------------------------


def summarize_data(
    modem_data: dict | None,
    iface: dict | None,
    *,
    modem_connected: bool = True,
    registered: bool = True,
) -> dict:
    """Build the canonical `/api/data` response combining modem and OS state."""
    md = modem_data or {}
    usbnet = md.get("usbnet")

    if not modem_connected:
        state = "offline"
    elif usbnet is not None and usbnet != "ecm":
        state = "disabled"
    elif (
        usbnet == "ecm"
        and iface
        and (iface.get("ipv4") or iface.get("ipv6"))
        and iface.get("link") in ("active", "up", "unknown", None)
    ):
        state = "connected"
    elif usbnet == "ecm" and registered:
        state = "no_ip"
    else:
        state = "offline"

    return {
        "state": state,
        "platform": sys.platform,
        "usbnet": usbnet,
        "ecm_ipv4": md.get("ecm_ipv4"),
        "ecm_ipv6": md.get("ecm_ipv6"),
        "apn": md.get("apn"),
        "configured_apn": md.get("configured_apn"),
        "pdp": md.get("pdp"),
        "carrier_ipv4": md.get("carrier_ipv4"),
        "carrier_ipv6": md.get("carrier_ipv6"),
        "carrier_dns": list(md.get("carrier_dns") or []),
        "usage": md.get("usage"),
        "interface": iface,
        "linux": linux_diagnostics(),
    }
