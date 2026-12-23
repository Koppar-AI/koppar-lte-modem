import queue
import threading
import time

import pytest

from fake_ec25 import FakeEC25, deliver_pdu
from koppar_lte_modem.at import ATChannel, ATError
from koppar_lte_modem.modem import Modem, ucs2_decode
from koppar_lte_modem.transport import SerialTransport


@pytest.fixture
def rig():
    fake = FakeEC25().start()
    urcs = queue.Queue()
    chan = ATChannel(SerialTransport(fake.port), on_urc=urcs.put)
    yield fake, chan, urcs
    chan.close()
    fake.stop()


def test_command_and_error(rig):
    fake, chan, _ = rig
    assert chan.command("ATI")[-1] == "Revision: EC25EUXGAR08A03M1G"
    with pytest.raises(ATError) as e:
        chan.command("AT+NOPE")
    assert e.value.result == "ERROR"


def test_urc_inside_a_response(rig):
    fake, chan, urcs = rig
    assert chan.command("AT+SLOW") == ["+SLOW: 1", "+SLOW: 2"]
    assert urcs.get(timeout=1) == "RING"


def test_info_signal_registration(rig):
    fake, chan, _ = rig
    m = Modem(chan.command)
    info = m.info()
    assert info["imei"] == "861234567890123" and info["iccid"] == "89460123456789012345"
    assert m.sim() == "READY"
    sig = m.signal()
    assert sig["rssi_dbm"] == -73 and sig["rsrp"] == -89 and sig["rat"] == "LTE"
    assert sig["sinr"] == 14.0                  # QCSQ 170 = 170/5 - 20 dB
    reg = m.registration()
    assert reg["registered"] and reg["operator"] == "Telia" and reg["tech"] == "LTE" and reg["band"] == "LTE BAND 3"


def test_send_sms_ascii(rig):
    fake, chan, _ = rig
    assert fake.cmgf == 0                          # as after a module restart: sending used to fail (CMS 304)
    refs = Modem(chan.command).send_sms("+447700900123", "hello from the board")
    assert refs == [1]
    assert fake.sms_sent == [("+447700900123", "hello from the board", "IRA", "17,167,0,0")]
    assert fake.cscs == "IRA"


def test_send_sms_unicode(rig):
    fake, chan, _ = rig
    Modem(chan.command).send_sms("+447700900123", "Hallå 👋")
    da, body, cscs, csmp = fake.sms_sent[0]
    assert cscs == "UCS2" and csmp == "17,167,0,8"
    assert ucs2_decode(da) == "+447700900123" and ucs2_decode(body) == "Hallå 👋"
    assert fake.cscs == "IRA"                      # restored


def test_list_and_read_sms(rig):
    fake, chan, _ = rig
    m = Modem(chan.command)
    msgs = m.list_sms()
    assert len(msgs) == 1
    assert (msgs[0].index, msgs[0].number, msgs[0].text) == (3, "+447700900123", "Hej! Ring mig 👋")
    assert msgs[0].status == "REC UNREAD"
    assert m.read_sms(3).text == "Hej! Ring mig 👋"
    m.delete_sms(3)
    assert m.list_sms() == []


def test_calls(rig):
    fake, chan, _ = rig
    m = Modem(chan.command)
    m.dial("+447700900123")
    calls = m.calls()
    assert calls[0].state == "dialing" and calls[0].direction == "out"
    m.hangup()
    assert m.calls() == []
    with pytest.raises(ValueError):
        m.dial("123; AT+CFUN=0")


def _long_text_inbox(fake, total=2, skip=()):
    body = ["Välkommen! Ditt abonnemang är aktivt, grüße och smørrebrød. " * 2, "Ha det bra.", " Slut."]
    fake.inbox = {i + 5: [0, deliver_pdu("MyShop", body[i], when=f"26112219444{i}", concat=(54, total, i + 1))]
                  for i in range(total) if i + 1 not in skip}
    fake.inbox[9] = [0, deliver_pdu("+447700900123", "short one")]
    return "".join(body[:total])


def test_long_text_is_merged(rig):
    fake, chan, _ = rig
    whole = _long_text_inbox(fake)
    m = Modem(chan.command)
    msgs = m.list_sms()
    assert [(s.number, s.parts) for s in msgs] == [("MyShop", [5, 6]), ("+447700900123", [9])]
    assert msgs[0].text == whole and msgs[0].time == "2026-11-22T19:44:40+01:00"
    assert msgs[0].status == "REC UNREAD"
    assert m.read_sms(6).text == whole             # either part reads the whole text
    assert m.delete_message(6) == [5, 6]
    assert sorted(fake.inbox) == [9]


def test_data_bearer_is_not_a_call(rig):
    fake, chan, _ = rig
    fake.clcc_extra = ['+CLCC: 1,1,0,1,0,"",128']  # what the EC25 lists on LTE: the data connection
    m = Modem(chan.command)
    assert m.calls() == []
    assert [c.voice for c in m.calls(voice_only=False)] == [False]


def test_setup_waits_for_the_module(rig):
    fake, chan, _ = rig
    fake.busy = 2                                  # just started: audio commands answer ERROR
    m = Modem(chan.command)
    m.ready_poll = 0.01
    assert m.setup(rate=8000)["reboot_needed"] and fake.qdai == "1,0,0,4,0,0,1,1"


def test_setup_sets_pcm(rig):
    fake, chan, _ = rig
    changed = Modem(chan.command).setup(rate=8000)
    assert fake.qdai == "1,0,0,4,0,0,1,1" and changed["reboot_needed"]
    assert Modem(chan.command).setup(rate=8000)["reboot_needed"] is False


def test_daemon_events_and_socket(rig, tmp_path, monkeypatch):
    fake, chan, _ = rig
    monkeypatch.chdir(tmp_path)                      # AF_UNIX paths are short: use a relative one
    monkeypatch.setenv("KOPPAR_SOCKET", "d.sock")
    from koppar_lte_modem.daemon import Daemon
    from koppar_lte_modem.link import DaemonLink

    d = Daemon(json_out=True)
    events = []
    d.emit = lambda ev, **f: events.append((ev, f))
    d.at, d.modem = chan, Modem(chan.command)
    chan.on_urc = d.urcs.put

    fake.calls = [(1, 1, 4, "+447700900123")]
    fake.urc("RING")
    fake.urc('+CLIP: "+447700900123",145,,,,0')
    fake.urc('+CMTI: "SM",3')
    for _ in range(3):
        d._handle_urc(d.urcs.get(timeout=1))
    names = [e[0] for e in events]
    assert names[:3] == ["ring", "call_state", "incoming_call"]
    assert events[2][1]["number"] == "+447700900123"
    sms = [e for e in events if e[0] == "sms"][0][1]
    assert sms["text"] == "Hej! Ring mig 👋" and sms["number"] == "+447700900123"

    # A command from another process goes through the socket.
    threading.Thread(target=d._serve, daemon=True).start()
    for _ in range(50):
        link = DaemonLink.connect()
        if link:
            break
        time.sleep(0.05)
    assert link.at("AT+CSQ") == ["+CSQ: 20,99"]
    link.modem().answer()
    assert fake.calls[0][2] == 0
    d._poll_calls()
    assert ("call_state", {"index": 1, "direction": "in", "state": "active", "number": "+447700900123", "voice": True}) in events
    fake.calls = []
    d._poll_calls()
    assert events[-1][0] == "call_ended"
    link.close()
    d.server.shutdown()


def test_daemon_reports_a_long_text_once(rig):
    fake, chan, _ = rig
    from koppar_lte_modem.daemon import Daemon

    whole = _long_text_inbox(fake)
    d = Daemon(json_out=True)
    events = []
    d.emit = lambda ev, **f: events.append((ev, f))
    d.at, d.modem = chan, Modem(chan.command)
    d._handle_urc('+CMTI: "ME",5')
    assert [e for e in events if e[0] == "sms"] == []          # part 1 of 2: wait
    d._handle_urc('+CMTI: "ME",6')
    sms = [f for e, f in events if e == "sms"]
    assert len(sms) == 1
    assert (sms[0]["number"], sms[0]["text"], sms[0]["parts"]) == ("MyShop", whole, [5, 6])


def test_daemon_survives_the_board_being_unplugged(monkeypatch, tmp_path):
    # Unplugging made the board's serial calls raise, and the daemon died with them.
    import koppar_lte_modem.daemon as dm
    from koppar_lte_modem.board import BoardGone

    monkeypatch.setenv("KOPPAR_SOCKET", str(tmp_path / "d.sock"))   # never the real daemon's socket
    made, events = [], []

    class UnpluggedBoard:
        def __init__(self, on_event=None):
            made.append(self)
            self.port = "test"
            if len(made) == 2:
                d.stop.set()                        # plugged back in: that's the whole test

        def status(self):
            raise BoardGone("the board left USB (test)")

        def command(self, cmd, timeout=3.0):
            raise BoardGone("the board left USB (test)")

        def poll_events(self, timeout=0.0):
            pass

        def close(self):
            pass

    monkeypatch.setattr(dm, "Board", UnpluggedBoard)
    d = dm.Daemon(json_out=True, popup=False, ui_port=None)
    d.emit = lambda ev, **f: events.append(ev)
    monkeypatch.setattr(d, "_serve", lambda: None)
    d.run()                                         # returns instead of raising
    assert events == ["board_disconnected"] and len(made) == 2


def test_sim_mailbox_record_decoding():
    # The voicemail number on a SIM (EF_MBDN): a wrong decode dials a wrong number.
    from koppar_lte_modem.modem import _fcp_record_length, adn_number

    name = "564D"                                                      # "VM"
    assert adn_number(name + "04" + "91" + "9421F3" + "FF" * 7 + "FFFF") == "+49123"   # international
    assert adn_number("0381" + "21F3" + "FF" * 8 + "FFFF") == "123"                    # national, no name
    assert adn_number("FF" * 16) is None                                              # empty record
    assert _fcp_record_length("621E820542210020018302 6FC7".replace(" ", "")) == 32


def test_data_ecm_and_interface_discovery(rig, tmp_path):
    from koppar_lte_modem import net

    fake, chan, _ = rig
    m = Modem(chan.command)
    # AT command injection via APN/credentials must be rejected before touching the modem.
    with pytest.raises(ValueError):
        m.data_setup(apn='bad";AT+CFUN=0;"')
    with pytest.raises(ValueError):
        m.data_setup(apn="internet", pdp="BOGUS")

    # Switching from RMNET/QMI -> ECM requires reboot; changing APN while in ECM requires reattach.
    c = m.data_setup(apn="internet", pdp="IPV4V6")
    assert c["reboot_needed"] is True and c["reattach_needed"] is False and fake.usbnet == 1
    c2 = m.data_setup(apn="iot.example", pdp="IPV4V6")
    assert c2["reboot_needed"] is False and c2["reattach_needed"] is True

    # +CGCONTRDP decodes EC25 16-octet dotted-decimal IPv6 + mixed DNS; usage resets cleanly.
    st = m.data_status()
    assert st["usbnet"] == "ecm" and st["ecm_ipv4"] is True and st["ecm_ipv6"] is True
    assert st["apn"] == "iot.example" and st["carrier_ipv4"] == "10.0.0.1"
    assert st["carrier_ipv6"] == "2001:db8::1" and "2001:db8::53" in st["carrier_dns"]
    assert st["usage"] == {"tx_bytes": 12345, "rx_bytes": 67890}
    m.data_reset_usage()
    assert m.data_status()["usage"] == {"tx_bytes": 0, "rx_bytes": 0}
    assert m.data_disable()["reboot_needed"] is True and fake.usbnet == 0

    # macOS ioreg parser ignores unrelated hubs and extracts EC25 BSD interface + driver.
    ioreg_sample = (
        '  +-o USB2.0 Hub@14000000  <class IOUSBHostDevice, id 0x1>\n'
        '    |   "idVendor" = 6720\n'
        '    |   "idProduct" = 257\n'
        '    +-o EC25-EUX@14100000  <class IOUSBHostDevice, id 0x2>\n'
        '      |   "idVendor" = 11388\n'
        '      |   "idProduct" = 293\n'
        '      +-o AppleUserECM  <class IOUserNetworkEthernet, id 0x3>\n'
        '        |   "IOUserClass" = "AppleUserECM"\n'
        '        |   "BSD Name" = "en11"\n'
    )
    assert net._parse_macos_ioreg(ioreg_sample) == ("en11", "AppleUserECM")

    # Linux sysfs discovery matches 2c7c:0125 by walking up the USB parent chain.
    usb_dev = tmp_path / "devices" / "1-1"
    usb_if = usb_dev / "1-1:1.4"
    (usb_if / "driver").mkdir(parents=True)
    (usb_dev / "idVendor").write_text("2c7c\n")
    (usb_dev / "idProduct").write_text("0125\n")
    drv = tmp_path / "drivers" / "cdc_ether"
    drv.mkdir(parents=True)
    (usb_if / "driver").rmdir()
    (usb_if / "driver").symlink_to(drv)
    sys_net = tmp_path / "sys_net"
    iface_dir = sys_net / "usb0"
    iface_dir.mkdir(parents=True)
    (iface_dir / "device").symlink_to(usb_if)
    (iface_dir / "operstate").write_text("up\n")
    (iface_dir / "address").write_text("02:00:00:11:22:33\n")
    (iface_dir / "mtu").write_text("1500\n")
    found = net._find_linux_interface(sys_net=sys_net)
    assert found and found["name"] == "usb0" and found["driver"] == "cdc_ether" and found["link"] == "up"


def test_sensitive_at_commands_not_logged_or_leaked(rig, caplog):
    import logging

    fake, chan, _ = rig
    m = Modem(chan.command)
    with caplog.at_level(logging.DEBUG, logger="koppar_lte_modem.at"):
        m.data_setup(apn="internet", pdp="IPV4V6", user="alice", password="top-secret-apn-pw", auth="pap")
        with pytest.raises(ATError) as exc_info:
            m.enter_pin("9876")

    assert any('AT+QICSGP=1,3,"internet","alice","top-secret-apn-pw",1' == c for c in fake.received)
    assert any('AT+CPIN="9876"' == c for c in fake.received)
    assert "top-secret-apn-pw" not in caplog.text
    assert "9876" not in caplog.text
    assert "9876" not in str(exc_info.value)
    assert 'AT+QICSGP=1,3,"internet","alice","***",1' in caplog.text


def test_connectivity_rejects_unspecified_bind_ip(monkeypatch):
    import socket
    from koppar_lte_modem import net

    def fail_socket(*args, **kwargs):
        raise AssertionError("socket should not be opened for invalid/unspecified source IP")

    monkeypatch.setattr(socket, "socket", fail_socket)
    for bad in ("", "0.0.0.0", "::", "not-an-ip"):
        res = net.check_connectivity(iface="en9", source_ip=bad)
        assert res["reachable"] is False
        assert res["error"]


