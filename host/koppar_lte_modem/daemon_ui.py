"""What the daemon does for its UI: history, the call pop-up, automations,
and the actions behind the UI's buttons. Mixed into Daemon.

Everything the daemon emits is stored and pushed to open UI windows; AT
traffic is logged with where it came from (poll, daemon, cli, ui); texts
are archived on the computer; calls are logged.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from .at import ATError, RedactedCommand, redact_at
from .audio import Recorder as _Recorder
from .modem import split_fields, ucs2_decode
from .store import Store, data_dir, private_dir
from . import net, web

log = logging.getLogger("koppar_lte_modem.daemon")

PHONE = re.compile(r"^\+?[0-9]{6,15}$")

# AT+QENG="servingcell" fields after the state, by radio.
SERVING_FIELDS = {
    "LTE": ["state", "rat", "duplex", "mcc", "mnc", "cell_id", "pci", "earfcn", "band", "ul_bw", "dl_bw", "tac",
            "rsrp", "rsrq", "rssi", "sinr", "srxlev"],
    "WCDMA": ["state", "rat", "mcc", "mnc", "lac", "cell_id", "uarfcn", "psc", "rac", "rscp", "ecio", "phych",
              "sf", "slot", "speech_code", "com_mod"],
    "GSM": ["state", "rat", "mcc", "mnc", "lac", "cell_id", "bsic", "arfcn", "band", "rxlev", "txp", "rla",
            "drx", "c1", "c2", "gprs", "tch", "ts", "ta", "maio", "hsn", "rxlevsub", "rxlevfull", "rxqualsub",
            "rxqualfull", "voicecodec"],
}
NEIGHBOUR_FIELDS = {"LTE": ["kind", "rat", "earfcn", "pci", "rsrq", "rsrp", "rssi", "sinr", "srxlev"],
                    "WCDMA": ["kind", "rat", "uarfcn", "cell_resel_priority", "thresh_high", "thresh_low", "psc",
                              "rscp", "ecno", "srxlev"]}
COPS_STAT = {"0": "unknown", "1": "available", "2": "current", "3": "forbidden"}
COPS_ACT = {"0": "GSM", "2": "UTRAN", "3": "GSM/EGPRS", "4": "HSDPA", "5": "HSUPA", "6": "HSPA", "7": "LTE"}

# Numbers to call to listen to your voicemail, by home network (MCC+MNC, from
# the IMSI), for SIMs that don't carry one. France from the operators' own help
# pages; the rest from Android's per-operator defaults (config_default_vm_number
# in CyanogenMod/LineageOS overlays, Apache-2.0).
VOICEMAIL_LISTEN = {
    "20801": "888",             # Orange (France)
    "20810": "123",             # SFR
    "20815": "666",             # Free
    "20820": "660",             # Bouygues Telecom
    "23402": "901",             # O2 (UK)
    "23410": "901",             # O2 (UK)
    "23411": "901",             # O2 (UK)
    "23415": "121",             # Vodafone (UK)
    "26202": "5500",            # Vodafone (Germany)
    "22210": "42020",           # Vodafone (Italy)
    "20404": "+31654501233",    # Vodafone (Netherlands)
    "26801": "123",             # Vodafone (Portugal)
    "26806": "200",             # MEO (Portugal)
    "23201": "66477",           # A1 (Austria)
    "27602": "135",             # Vodafone (Albania)
}


def _default_bridge_cmd(record_path: Path | None = None) -> list[str]:
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "audio", "bridge", "--worker"]
    else:
        cmd = [sys.executable, "-c", "from koppar_lte_modem.cli import main; main()",
               "audio", "bridge", "--worker"]
    if record_path is not None:
        cmd += ["--record", str(record_path)]
    return cmd


class UIMixin:
    # ---- set-up ------------------------------------------------------------

    def _ui_init(self, ui_port: int | None, popup: bool, store: Store | None) -> None:
        self.store = store or Store()
        self.ui_port = ui_port
        self.popup = popup
        self.ui_subscribers: list = []
        self.ui_server = None
        self.ui_token = self.store.ui_token()
        self._tl = threading.local()
        self.sim_state: str | None = None
        self.module_info: dict = {}
        self.sim_mailbox: str | None = None    # the voicemail number on the SIM, if any
        self.last_signal: dict | None = None
        self.last_data: dict | None = None
        self.call_id: int | None = None
        self.call_answered = False
        self._no_mac_audio = False           # "answer without the Mac's audio" for this call
        self._bridge_lock = threading.Lock()
        self._bridge_proc: subprocess.Popen | None = None
        self._bridge_reader: threading.Thread | None = None
        self._bridge_recording: str | None = None
        self._bridge_result: dict = {}
        self._bridge_stopping = False
        self._bridge_stop_timeout = 2.0
        self._bridge_cmd_fn = None           # tests can swap in a fake worker
        self._bridge_stop: threading.Event | None = None
        self._bridge_thread: threading.Thread | None = None
        self._recorder: _Recorder | None = None
        self._replied: dict[str, float] = {}
        self._auto_sent: list[float] = []    # times of texts sent by automations (rate limit)
        self._next_scheduled = 0.0
        self.scan_state: dict = {"state": "idle"}
        self._vm_timer: threading.Timer | None = None
        self._vm_end = threading.Event()
        self.voicemail_busy = False          # Koppar Phone's voicemail has the call
        self.call_audio_factory = None       # tests swap in a fake CallAudio

    def _start_ui(self) -> None:
        if not self.ui_port:
            return
        try:
            self.ui_server = web.serve(self, self.ui_port, self.ui_token)
            log.info("UI on %s", web.ui_url(self.ui_port, "<token>"))
            print(f"UI on http://127.0.0.1:{self.ui_port}/  (open it with: koppar-lte-modem ui)", flush=True)
        except OSError as e:
            log.error("UI not started (port %s): %s", self.ui_port, e)

    # ---- AT with a log -----------------------------------------------------

    def at_logged(self, cmd: str | RedactedCommand, timeout: float = 5.0, data: str | None = None, source: str | None = None):
        display = cmd.display if isinstance(cmd, RedactedCommand) else redact_at(cmd)
        if not (self.at and self.at.alive):
            raise ATError(display, "modem not connected (yet)")
        source = source or getattr(self._tl, "source", None) or "daemon"
        t0 = time.monotonic()
        try:
            lines = self.at.command(cmd, timeout=timeout, data=data)
            self._log_at(source, display, lines, True, None, t0)
            return lines
        except ATError as e:
            self._log_at(source, display, e.lines, False, e.result, t0)
            raise

    def _log_at(self, source, cmd, lines, ok, error, t0) -> None:
        ms = int((time.monotonic() - t0) * 1000)
        safe_lines = [redact_at(l) for l in lines]
        try:
            rid = self.store.add_at(source, cmd, safe_lines, ok, error, ms)
        except Exception as e:                       # never let logging break a command
            log.warning("AT log: %s", e)
            return
        if source != "poll":
            self.push("at", id=rid, source=source, cmd=cmd, lines=safe_lines, ok=ok, error=error, ms=ms)

    def _modem_at(self, cmd, timeout=5.0, data=None):
        return self.at_logged(cmd, timeout, data)

    def _as(self, source: str, fn, *args):
        prev = getattr(self._tl, "source", None)
        self._tl.source = source
        try:
            return fn(*args)
        finally:
            self._tl.source = prev

    def modem_call(self, fn):
        if not (self.at and self.at.alive and self.modem):
            raise ATError("", "modem not connected (yet)")
        return self._as("ui", fn, self.modem)

    # ---- events to the UI, the archive and the automations -------------------

    def push(self, kind: str, **data) -> None:
        msg = {"event": kind, "ui": True, **data}
        with self.sub_lock:
            for q in list(self.ui_subscribers):
                q.put(msg)

    def _on_event(self, ev: dict) -> None:
        try:
            ev["id"] = self.store.add_event(ev)
        except Exception as e:
            log.warning("event store: %s", e)
        with self.sub_lock:
            for q in list(self.ui_subscribers):
                q.put(ev)
        settings = self.store.settings()
        if settings.get("webhook_url"):
            threading.Thread(target=self._webhook, args=(settings["webhook_url"], ev), daemon=True).start()
        kind = ev["event"]
        try:
            if kind == "sms" and ev.get("text") is not None:
                self._on_sms(ev, settings)
            elif kind == "incoming_call":
                self._call_begin("in", ev.get("number"))
                self._voicemail_arm(ev.get("number"), settings)
                if self.popup and settings.get("popup_on_call"):
                    self._popup(ev.get("number"))
            elif kind == "call_state":
                if self.call_id is None:
                    self._call_begin(ev.get("direction", "out"), ev.get("number"))
                if ev.get("state") == "active" and not self.call_answered:
                    self.call_answered = True
                    self.store.call_update(self.call_id, answered=ev["time"])
            elif kind == "call_audio":
                # The module's call audio is flowing (from the first ringback tone on):
                # put it on the Mac's microphone and speakers, like a phone would.
                if ev.get("active") and settings.get("mac_audio") and not self._no_mac_audio:
                    self.ui_bridge(True)
            elif kind == "call_ended":
                self._call_end(ev["time"])
            elif kind in ("modem_disconnected", "module_off", "board_disconnected"):
                self._call_end(ev["time"])
        except Exception as e:
            log.exception("UI handling of %s: %s", kind, e)

    def _webhook(self, url: str, ev: dict) -> None:
        try:
            req = urllib.request.Request(url, data=json.dumps(ev, default=str).encode(),
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": "koppar-lte-modem"})
            urllib.request.urlopen(req, timeout=5).close()
        except Exception as e:
            log.warning("webhook %s: %s", url, e)

    # ---- texts -----------------------------------------------------------------

    def _on_sms(self, ev: dict, settings: dict) -> None:
        number, text = ev.get("number") or "", ev["text"]
        mid = self.store.add_message("in", number, text, ev.get("sent"), ev.get("parts"), "REC UNREAD")
        if mid is None:                              # reported before: already archived and handled
            return
        self.push("message", id=mid, number=number, name=self.store.contact_name(number), text=text)
        if not self.delete_sms and (settings.get("archive_delete_from_module") or self._storage_nearly_full()):
            # Archived here: free its slot (always, once the SIM is nearly full, so new
            # texts still have somewhere to land).
            for i in ev.get("parts") or []:
                try:
                    self.modem.delete_sms(i)
                except ATError:
                    pass
        fwd = (settings.get("forward_sms_to") or "").strip()
        if fwd and number != fwd:
            who = self.store.contact_name(number) or number
            self._send_auto(fwd, f"From {who}: {text}", "forward")
        ar = settings.get("auto_reply") or {}
        if ar.get("enabled") and ar.get("text") and PHONE.match(number) and number != fwd:
            last = self._replied.get(number, 0)
            if time.time() - last >= float(ar.get("hours", 6)) * 3600:
                self._replied[number] = time.time()
                self._send_auto(number, ar["text"], "auto-reply")

    AUTO_TEXTS_PER_HOUR = 30     # forwards + auto-replies: a flood of (spoofed) texts can't
                                 # turn the line into a sender of hundreds of messages

    def _storage_nearly_full(self) -> bool:
        try:
            st = self._as("daemon", self.modem.sms_storage)
        except ATError:
            return False
        return bool(st) and st[2] > 0 and st[1] >= st[2] - 3

    def _send_auto(self, number: str, text: str, why: str) -> None:
        now = time.time()
        self._auto_sent = [t for t in self._auto_sent if t > now - 3600]
        if len(self._auto_sent) >= self.AUTO_TEXTS_PER_HOUR:
            self.emit("sms_failed", number=number, error="automatic texts paused: 30 in the last hour", by=why)
            return
        self._auto_sent.append(now)
        try:
            refs = self._as("daemon", self.modem.send_sms, number, text)
            self.store.add_message("out", number, text, status=why)
            self.emit("sms_sent", number=number, text=text, parts=len(refs), by=why)
        except (ATError, ValueError) as e:
            self.emit("sms_failed", number=number, error=getattr(e, "result", str(e)), by=why)

    def ui_send_sms(self, number: str, text: str) -> dict:
        if not PHONE.match(number):
            raise web.ApiError(400, f"not a phone number: {number}")
        refs = self.modem_call(lambda m: m.send_sms(number, text))
        mid = self.store.add_message("out", number, text, status="sent")
        self.emit("sms_sent", number=number, text=text, parts=len(refs), by="ui")
        return {"id": mid, "references": refs}

    def ui_sync_messages(self, delete: bool = False) -> dict:
        msgs = self.modem_call(lambda m: m.list_sms())
        imported = deleted = 0
        for s in msgs:
            direction = "in" if s.status.startswith("REC") else "out"
            if self.store.add_message(direction, s.number, s.text, s.time or None, s.parts, s.status):
                imported += 1
            if delete:
                for i in s.parts:
                    self.modem_call(lambda m, i=i: m.delete_sms(i))
                    deleted += 1
        return {"on_module": len(msgs), "imported": imported, "deleted": deleted}

    def _run_scheduled(self) -> None:
        if time.monotonic() < self._next_scheduled or not (self.at and self.at.alive):
            return
        self._next_scheduled = time.monotonic() + 5
        for s in self.store.due():
            try:
                refs = self._as("daemon", self.modem.send_sms, s["number"], s["text"])
                self.store.scheduled_done(s["id"], "sent", f"{len(refs)} part(s)")
                self.store.add_message("out", s["number"], s["text"], status="scheduled")
                self.emit("sms_sent", number=s["number"], text=s["text"], parts=len(refs), by="schedule")
            except ATError as e:
                self.store.scheduled_done(s["id"], "failed", e.result)
                self.emit("sms_failed", number=s["number"], error=e.result, by="schedule")

    # ---- calls -----------------------------------------------------------------

    def _call_begin(self, direction: str, number: str | None) -> None:
        if self.call_id is None:
            self.call_id = self.store.call_started(direction, number)
            self.call_answered = False
        elif number:
            self.store.call_update(self.call_id, number=number)

    def _call_end(self, when: str) -> None:
        self._vm_end.set()
        if self._vm_timer:
            self._vm_timer.cancel()
            self._vm_timer = None
        self._stop_bridge()                          # saves and links any recording
        if self.call_id is not None:
            self.store.call_update(self.call_id, ended=when)
            self.call_id = None
            self.call_answered = False
        self._no_mac_audio = False

    def ui_dial(self, number: str) -> None:
        if not re.fullmatch(r"\+?[0-9*#]{2,20}", number):
            raise web.ApiError(400, f"not a number to dial: {number}")
        self.modem_call(lambda m: m.dial(number))
        self._call_begin("out", number)

    def ui_answer(self, audio: bool = True) -> None:
        self._no_mac_audio = not audio
        self.modem_call(lambda m: m.answer())
        if audio:
            self.ui_bridge(True)

    def ui_hangup(self) -> None:
        try:
            self.modem_call(lambda m: m.hangup())
        finally:
            self._stop_bridge()

    def _recording_path(self) -> Path:
        name = time.strftime("%Y%m%d-%H%M%S") + (f"-call{self.call_id}" if self.call_id else "") + ".wav"
        return data_dir() / "recordings" / name

    @staticmethod
    def _close_bridge_pipes(proc: subprocess.Popen) -> None:
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def ui_bridge(self, on: bool, record: bool = False) -> dict:
        if not on:
            return {"bridge": False, "recording": self._stop_bridge()}
        failed_err: str | None = None
        proc: subprocess.Popen | None = None
        reader: threading.Thread | None = None
        with self._bridge_lock:
            if self._bridge_proc is not None and self._bridge_proc.poll() is None:
                if record and self._bridge_recording is None:
                    path = self._recording_path()
                    try:
                        assert self._bridge_proc.stdin is not None
                        self._bridge_proc.stdin.write(json.dumps({"cmd": "record", "path": str(path)}) + "\n")
                        self._bridge_proc.stdin.flush()
                        self._bridge_recording = str(path)
                    except OSError as e:
                        log.error("audio bridge record: %s", e)
                return {"bridge": True, "recording": self._bridge_recording is not None}

            rec_path = self._recording_path() if record else None
            cmd = (self._bridge_cmd_fn or _default_bridge_cmd)(rec_path)
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, bufsize=1)
            ready: queue.Queue = queue.Queue()
            result: dict = {}

            def read_stdout():
                signaled = False
                assert proc.stdout is not None
                try:
                    for line in proc.stdout:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        ev = msg.get("event")
                        if ev in ("started", "error") and not signaled:
                            signaled = True
                            ready.put(msg)
                        elif ev == "stopping":
                            result["stats"] = msg.get("stats")
                            result["recording"] = msg.get("recording")
                        elif ev == "record_error":
                            log.error("saving recording: %s", msg.get("error"))
                        elif ev == "error":
                            result["error"] = msg.get("error")
                finally:
                    if not signaled:
                        ready.put({"event": "error", "error": "audio worker exited before starting"})
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                    with self._bridge_lock:
                        unexpected = self._bridge_proc is proc and not self._bridge_stopping
                        if unexpected:
                            self._bridge_proc = None
                            self._bridge_reader = None
                            self._bridge_recording = None
                            self._bridge_result = {}
                    if unexpected:
                        if proc.stdin is not None:
                            try:
                                proc.stdin.close()
                            except OSError:
                                pass
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            try:
                                proc.kill()
                            except OSError:
                                pass
                            try:
                                proc.wait(timeout=1.0)
                            except Exception:
                                proc.poll()
                        except Exception:
                            proc.poll()
                        err = result.get("error")
                        if err:
                            log.error("audio bridge: %s", err)
                        self.push("bridge", on=False, **({"error": err} if err else {}))

            reader = threading.Thread(target=read_stdout, name="koppar-bridge-io", daemon=True)
            reader.start()
            try:
                first = ready.get(timeout=5.0)
            except queue.Empty:
                first = {"event": "error", "error": "audio worker timed out starting"}
            if first.get("event") == "started":
                self._bridge_proc = proc
                self._bridge_reader = reader
                self._bridge_recording = str(rec_path) if record else None
                self._bridge_result = result
                self._bridge_stopping = False
            else:
                failed_err = first.get("error", "unknown error")
        if failed_err is not None:
            assert proc is not None and reader is not None
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
            reader.join(timeout=1.0)
            self._close_bridge_pipes(proc)
            raise web.ApiError(503, f"call audio device not found: {failed_err}")
        self.push("bridge", on=True, recording=record)
        return {"bridge": True, "recording": record}

    def _stop_bridge(self) -> str | None:
        """Stop the Mac audio and save the recording, if any, linking it to the call.
        Hanging up from the app stops the bridge before "call ended" arrives: the
        recording was saved then and never linked."""
        rec = None
        stats = None
        push_off = False
        with self._bridge_lock:
            call_id = self.call_id
            proc = self._bridge_proc
            reader = self._bridge_reader
            result = self._bridge_result
            self._bridge_stopping = True
            self._bridge_proc = None
            self._bridge_reader = None
            self._bridge_recording = None
            self._bridge_result = {}
        if proc is not None:
            push_off = True
            if proc.stdin is not None:
                try:
                    proc.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=self._bridge_stop_timeout)
            except subprocess.TimeoutExpired:
                log.warning("audio bridge pid %d did not stop cleanly; killing", proc.pid)
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            if reader is not None:
                reader.join(timeout=1.0)
            self._close_bridge_pipes(proc)
            rec = result.get("recording")
            stats = result.get("stats")
        if self._bridge_stop:
            push_off = True
            self._bridge_stop.set()
            if self._bridge_thread:
                self._bridge_thread.join(timeout=3)
            self._bridge_stop = self._bridge_thread = None
        if self._recorder:
            try:
                rec = self._recorder.save()
            except Exception as e:
                log.error("saving recording: %s", e)
            self._recorder = None
        if stats:
            # How the jitter buffers coped: non-zero underruns mean the caller (down)
            # or you (up) heard gaps. Shown on the Events page.
            self.emit("mac_audio_stats", up_underruns=stats["up"]["underruns"], up_drops=stats["up"]["drops"],
                      down_underruns=stats["down"]["underruns"], down_drops=stats["down"]["drops"])
        if push_off:
            self.push("bridge", on=False)
        if rec and call_id is not None:
            self.store.call_update(call_id, recording=rec)
        return rec

    # ---- the pop-up --------------------------------------------------------------

    def _popup(self, number: str | None) -> None:
        who = self.store.contact_name(number) or number or "unknown number"
        notify(f"Incoming call", who)
        with self.sub_lock:
            open_windows = len(self.ui_subscribers)
        if not open_windows and self.ui_server:
            open_ui(web.ui_url(self.ui_port, web.new_launch_code(), "call"), small=True)

    # ---- network ----------------------------------------------------------------

    def _record_signal(self, reg: dict, sig: dict) -> None:
        s = {"tech": reg.get("tech"), "operator": reg.get("operator"), "band": reg.get("band"),
             "state": reg.get("state"), "rssi": sig.get("rssi_dbm"), "rsrp": sig.get("rsrp"),
             "rsrq": sig.get("rsrq"), "sinr": sig.get("sinr"), "bars": sig.get("bars", 0)}
        self.last_signal = s
        try:
            self.store.add_signal(s)
        except Exception as e:
            log.warning("signal store: %s", e)
        self.push("signal", **s)

    # ---- data (LTE internet / CDC-ECM) ------------------------------------------

    @staticmethod
    def _data_key(d: dict | None) -> tuple | None:
        if d is None:
            return None
        iface = d.get("interface") or {}
        return (d.get("state"), d.get("usbnet"), d.get("apn"),
                iface.get("name"), iface.get("ipv4"), iface.get("is_default_route"))

    def _poll_data(self) -> dict:
        modem_data = None
        connected = bool(self.at and self.at.alive and self.modem)
        if connected:
            try:
                modem_data = self._as("poll", self.modem.data_status)
            except ATError:
                pass
        iface = net.find_interface()
        d = net.summarize_data(
            modem_data,
            iface,
            modem_connected=bool(self.at and self.at.alive),
            registered=bool((self.network or {}).get("registered")),
        )
        if self._data_key(d) != self._data_key(self.last_data):
            self.push("data", **d)
        self.last_data = d
        return d

    def ui_data(self) -> dict:
        modem_data = None
        if self.at and self.at.alive and self.modem:
            try:
                modem_data = self.modem_call(lambda m: m.data_status())
            except ATError:
                pass
        d = net.summarize_data(
            modem_data,
            net.find_interface(),
            modem_connected=bool(self.at and self.at.alive),
            registered=bool((self.network or {}).get("registered")),
        )
        self.last_data = d
        return d

    def ui_data_enable(self, apn: str = "", pdp: str = "IPV4V6", user: str = "", password: str = "",
                       auth: str = "none", restart: bool = True) -> dict:
        try:
            changed = self.modem_call(
                lambda m: m.data_setup(apn=apn, pdp=pdp, user=user, password=password, auth=auth, enable=True)
            )
        except ValueError as e:
            raise web.ApiError(400, str(e))
        restarted = False
        reattached = False
        if changed.get("reboot_needed") and restart:
            self.modem_call(lambda m: m.restart())
            restarted = True
        elif changed.get("reattach_needed") and restart:
            self.modem_call(lambda m: m.data_reattach())
            reattached = True
        self.emit("data_configured", enabled=True, apn=apn, pdp=pdp, restarted=restarted)
        if not restarted:
            d = self.ui_data()
            self.push("data", **d)
        elif self.last_data:
            self.push("data", **self.last_data)
        return {"ok": True, "changed": changed, "restarted": restarted, "reattached": reattached}

    def ui_data_disable(self, restart: bool = True) -> dict:
        changed = self.modem_call(lambda m: m.data_disable())
        restarted = False
        if changed.get("reboot_needed") and restart:
            self.modem_call(lambda m: m.restart())
            restarted = True
        self.emit("data_configured", enabled=False, restarted=restarted)
        if not restarted:
            d = self.ui_data()
            self.push("data", **d)
        elif self.last_data:
            self.push("data", **self.last_data)
        return {"ok": True, "changed": changed, "restarted": restarted}

    def ui_data_test(self) -> dict:
        return net.check_connectivity()

    def ui_data_reset_usage(self) -> dict:
        self.modem_call(lambda m: m.data_reset_usage())
        d = self.ui_data()
        self.push("data", **d)
        return {"ok": True}

    def ui_cell(self) -> dict:
        lines = self.modem_call(lambda m: m.at('AT+QENG="servingcell"', timeout=5))
        try:
            lines += self.modem_call(lambda m: m.at('AT+QENG="neighbourcell"', timeout=5))
        except ATError:
            pass
        serving, neighbours = None, []
        for l in lines:
            if not l.startswith("+QENG:"):
                continue
            f = split_fields(l[6:])
            if f[0] == "servingcell":
                rat = f[2] if len(f) > 2 else ""
                serving = dict(zip(SERVING_FIELDS.get(rat, []), f[1:])) or {"raw": f[1:]}
            elif f[0].startswith("neighbourcell"):
                rat = f[1] if len(f) > 1 else ""
                names = NEIGHBOUR_FIELDS.get(rat)
                neighbours.append(dict(zip(names, f)) if names else {"kind": f[0], "raw": f[1:]})
        return {"serving": serving, "neighbours": neighbours, "raw": lines}

    def ui_scan_start(self) -> dict:
        """Start an operator scan in the background; its progress and result are pushed
        as "scan" events (the module only reports when the scan is complete)."""
        if self.scan_state.get("state") == "running":
            return self.scan_state
        # The modem does one thing at a time: read the cells it hears now, before the
        # scan holds it for minutes, so there's something to show meanwhile.
        try:
            cells = self.ui_cell()
        except ATError:
            cells = {}
        self.scan_state = {"state": "running", "started": time.time(), "serving": cells.get("serving"),
                           "cells": cells.get("neighbours") or []}
        self.push("scan", **self.scan_state)

        def run():
            started, cells = self.scan_state["started"], self.scan_state["cells"]
            try:
                ops = self.ui_scan()
                self.scan_state = {"state": "done", "started": started, "finished": time.time(), "operators": ops,
                                   "cells": cells}
            except Exception as e:
                self.scan_state = {"state": "failed", "started": started, "finished": time.time(),
                                   "error": getattr(e, "result", None) or str(e)}
            self.push("scan", **self.scan_state)
        threading.Thread(target=run, name="koppar-scan", daemon=True).start()
        return self.scan_state

    def ui_scan(self) -> list[dict]:
        lines = self.modem_call(lambda m: m.at("AT+COPS=?", timeout=200))
        out = []
        for l in lines:
            if l.startswith("+COPS:"):
                for t in re.findall(r"\(([^()]*)\)", l):
                    f = split_fields(t)
                    if len(f) >= 5 and f[0] in COPS_STAT:
                        out.append({"status": COPS_STAT[f[0]], "name": f[1], "short": f[2], "plmn": f[3],
                                    "tech": COPS_ACT.get(f[4], f[4])})
        return out

    def ui_ussd(self, code: str) -> None:
        if not re.fullmatch(r"[0-9*#]{2,30}", code):
            raise web.ApiError(400, "a USSD code is digits, * and #, like *#100#")
        self.modem_call(lambda m: m.at(f'AT+CUSD=1,"{code}",15', timeout=15))
        self.emit("ussd_sent", code=code)

    def _on_cusd(self, line: str) -> None:
        f = split_fields(line[6:])
        text = f[1] if len(f) > 1 else ""
        dcs = int(f[2]) if len(f) > 2 and f[2].isdigit() else 15
        if dcs in (72, 0x48) or (dcs & 0x0C) == 0x08:
            text = ucs2_decode(text)
        self.emit("ussd", status={"0": "done", "1": "reply needed", "2": "ended by network"}.get(f[0], f[0]),
                  text=text, dcs=dcs)

    # ---- device and state -------------------------------------------------------

    def ui_module_off(self) -> dict:
        """Shut the module down cleanly, and keep it off until ui_module_on: then the
        board can be unplugged without cutting power to a running module."""
        if not self.board:
            raise web.ApiError(503, "board not connected")
        self.held_off = True
        t0 = time.monotonic()
        try:
            if self.at and self.at.alive:
                self._as("daemon", self.modem.power_down)       # AT+QPOWD: logs off, saves, stops
            else:
                self.board.command("power off")                 # PWRKEY: the module's own shutdown
        except ATError:
            self.board.command("power off")
        while time.monotonic() - t0 < 40:                       # the EC25 allows up to 35 s
            if self.board.status().get("module") == "off":
                self.emit("module_switched_off", seconds=round(time.monotonic() - t0, 1))
                return {"off": True, "safe_to_unplug": True, "seconds": round(time.monotonic() - t0, 1)}
            time.sleep(0.5)
        return {"off": False, "safe_to_unplug": False}

    def ui_module_on(self) -> dict:
        if not self.board:
            raise web.ApiError(503, "board not connected")
        self.held_off = False
        self.board.command("power on")
        return {"on": True}

    def ui_board(self, cmd: str) -> list[str]:
        if not self.board:
            raise web.ApiError(503, "board not connected")
        return self.board.command(cmd)

    def ui_device(self) -> dict:
        out: dict = {"info": self.module_info, "sim": self.sim_state}
        if self.board:
            try:
                out["board"] = self.board.status()
            except Exception as e:
                out["board_error"] = str(e)
        if self.at and self.at.alive:
            for key, cmd, prefix in (("temperature", "AT+QTEMP", "+QTEMP"), ("supply", "AT+CBC", "+CBC"),
                                     ("network_info", "AT+QNWINFO", "+QNWINFO")):
                try:
                    v = self.modem_call(lambda m, c=cmd, p=prefix: m._value(c, p))
                    out[key] = v
                except ATError:
                    pass
            if out.get("supply"):
                try:
                    out["supply_v"] = int(split_fields(out["supply"])[2]) / 1000
                except (IndexError, ValueError):
                    pass
        return out

    def ui_state(self) -> dict:
        with self.sub_lock:
            windows = len(self.ui_subscribers)
        proc = self._bridge_proc
        thread = self._bridge_thread
        bridged = bool((proc is not None and proc.poll() is None)
                       or (thread is not None and thread.is_alive()))
        return {
            "modem": bool(self.at and self.at.alive),
            "board": self.board is not None,
            "sim": self.sim_state,
            "info": self.module_info,
            "network": self.network,
            "signal": self.last_signal,
            "data": self.last_data,
            "calls": [dict(c, name=self.store.contact_name(c.get("number"))) for c in self.calls.values()],
            "unread": sum(t["unread"] for t in self.store.threads()),
            "ringing": self.announced_incoming,
            "ringing_number": self.ringing_number,
            "ringing_name": self.store.contact_name(self.ringing_number),
            "call_id": self.call_id,
            "bridge": bridged,
            "recording": self._bridge_recording is not None or self._recorder is not None,
            "windows": windows,
            "module_off": self.held_off,
            "module_power": self.module_power,
            "voicemail_new": self.store.new_voicemails(),
            "voicemail_busy": self.voicemail_busy,
            "voicemail_waiting": self.operator_voicemail(),
            "voicemail_number": self.voicemail_number(),
            "voicemail_number_from": self.voicemail_number_and_source()[1],
            "settings": self.store.settings(),
        }


# ---- voicemail ---------------------------------------------------------------------

class VoicemailMixin:
    """Koppar Phone's own voicemail, and the operator's."""

    def voicemail_dir(self) -> Path:
        return private_dir(data_dir() / "voicemail")

    # -- the operator's voicemail: its number and its "message waiting" signal --

    def voicemail_number(self) -> str | None:
        return self.voicemail_number_and_source()[0]

    def voicemail_number_and_source(self) -> tuple[str | None, str | None]:
        """The number to call to listen to the operator's voicemail, and where it came
        from: "setting", "sim" (the operator put it on the SIM) or "operator" (the
        home operator's usual number, by the SIM's IMSI). Not the call-forwarding
        number: that's where unanswered calls go to leave a message, and calling it
        directly is refused (SFR: "user busy")."""
        mine = (self.store.settings().get("voicemail_number") or "").strip()
        if mine:
            return mine, "setting"
        if self.sim_mailbox:
            return self.sim_mailbox, "sim"
        imsi = str((self.module_info or {}).get("imsi") or "")
        known = VOICEMAIL_LISTEN.get(imsi[:5]) or VOICEMAIL_LISTEN.get(imsi[:6])
        return (known, "operator") if known else (None, None)

    def operator_voicemail(self) -> dict | None:
        ev = self.store.events(kind="voicemail_waiting", limit=1)
        return {"time": ev[0]["time"], **ev[0]["data"]} if ev else None

    def on_message_waiting(self, part) -> None:
        m = part.mwi or {}
        self.emit("voicemail_waiting", active=m.get("active", True), count=m.get("count"), sender=part.number)

    # -- Koppar Phone's voicemail --------------------------------------------------

    def _voicemail_arm(self, number: str | None, settings: dict) -> None:
        vm = settings.get("voicemail") or {}
        if not vm.get("enabled") or self._vm_timer or self.voicemail_busy:
            return
        self._vm_end = threading.Event()
        self._vm_timer = threading.Timer(float(vm.get("answer_after", 15)), self._voicemail_take, (number,))
        self._vm_timer.daemon = True
        self._vm_timer.start()

    def _still_ringing(self) -> bool:
        calls = list(self.calls.values())
        if calls:
            return any(c.get("direction") == "in" and c.get("state") in ("incoming", "waiting") for c in calls)
        return bool(self.announced_incoming)

    def _voicemail_take(self, number: str | None) -> None:
        self._vm_timer = None
        if not self._still_ringing() or self._vm_end.is_set():
            return                                   # answered, declined, or the caller gave up
        self.voicemail_busy = True
        self._no_mac_audio = True                    # the Mac's audio stays out of it
        try:
            self._as("daemon", self.modem.answer)
        except ATError as e:
            self.voicemail_busy = False
            log.warning("voicemail: answering failed: %s", e)
            return
        self.emit("voicemail_answered", number=number)
        threading.Thread(target=self._voicemail_session, args=(number,), name="koppar-voicemail",
                         daemon=True).start()

    def _voicemail_session(self, number: str | None) -> None:
        from . import audio
        vm = self.store.settings().get("voicemail") or {}
        path = None
        try:
            factory = self.call_audio_factory or audio.CallAudio
            with factory() as ca:
                time.sleep(0.6)                      # let the call audio settle
                greeting = self.greeting_samples(ca.rate)
                if greeting is not None and not self._vm_end.is_set():
                    ca.play(greeting)
                if not self._vm_end.is_set():
                    ca.play(audio.tone(1000, 0.45, ca.rate, level_db=-14))
                    msg = ca.record_until(self._vm_end, float(vm.get("max_seconds", 120)))
                    if len(msg) >= ca.rate // 2:     # at least half a second: someone spoke
                        name = time.strftime("%Y%m%d-%H%M%S") + ".wav"
                        path = str(self.voicemail_dir() / name)
                        audio.write_wav(path, msg, ca.rate)
                        vid = self.store.add_voicemail(number, round(len(msg) / ca.rate, 1), path)
                        self.emit("voicemail", id=vid, number=number, seconds=round(len(msg) / ca.rate, 1))
        except Exception as e:
            log.error("voicemail: %s", e)
            self.emit("voicemail_failed", number=number, error=str(e))
        finally:
            if not self._vm_end.is_set():            # max length reached: end the call
                try:
                    self._as("daemon", self.modem.hangup)
                except ATError:
                    pass
            self.voicemail_busy = False

    # -- greetings --------------------------------------------------------------------

    def greeting_path(self) -> Path:
        return self.voicemail_dir() / "greeting.wav"

    def greeting_samples(self, rate: int):
        from . import audio
        p = self.greeting_path()
        if not p.exists():
            self.make_greeting()
        return audio.read_wav(str(p), rate) if p.exists() else None

    def make_greeting(self, text: str | None = None) -> bool:
        """Speak the greeting text into greeting.wav (macOS `say`, or espeak on Linux)."""
        vm = self.store.settings().get("voicemail") or {}
        text = text or vm.get("greeting_text") or ""
        out = self.greeting_path()
        try:
            # The text goes in on stdin, never as an argument: text starting with "-"
            # would otherwise be read as an option.
            if sys.platform == "darwin" and shutil.which("say"):
                subprocess.run(["say", "-o", str(out), "--file-format=WAVE", "--data-format=LEI16@16000", "-f", "-"],
                               input=text.encode(), check=True, timeout=60)
            elif shutil.which("espeak"):
                subprocess.run(["espeak", "-w", str(out), "--stdin"], input=text.encode(), check=True, timeout=60)
            else:
                return False
            return True
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("greeting: %s", e)
            return False

    def record_greeting(self, seconds: float) -> None:
        """Your own greeting, from the Mac's microphone."""
        from . import audio
        sd = audio._sd()
        rate = 16000
        x = sd.rec(int(seconds * rate), samplerate=rate, channels=1, dtype="float32", blocking=True)
        audio.write_wav(str(self.greeting_path()), x[:, 0], rate)

    def safe_media(self, path: str | None, folder: str) -> Path | None:
        """A recording or voicemail file, only from our own data folder."""
        if not path:
            return None
        p = Path(path).resolve()
        base = (data_dir() / folder).resolve()
        return p if p.is_relative_to(base) and p.is_file() else None


# ---- desktop helpers ---------------------------------------------------------------

def notify(title: str, body: str) -> None:
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["osascript", "-e", "on run argv", "-e",
                              "display notification (item 2 of argv) with title (item 1 of argv) sound name \"Glass\"",
                              "-e", "end run", title, body])
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", title, body])
    except OSError as e:
        log.warning("notification: %s", e)


def open_ui(url: str, small: bool = False) -> None:
    """Open the UI; as a small app window when Chrome is there (the call pop-up)."""
    try:
        chrome = Path("/Applications/Google Chrome.app")
        if sys.platform == "darwin" and chrome.exists():
            args = ["open", "-na", str(chrome), "--args", f"--app={url}"]
            if small:
                args.append("--window-size=440,720")
            subprocess.Popen(args)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url])
        elif shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", url])
    except OSError as e:
        log.warning("opening the UI: %s", e)
