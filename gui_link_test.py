"""
gui_link_test.py - Oystare GUI-side control link test (IF-02)

Runs on the GUI teammate's laptop. Proves that commands sent from his laptop
reach the Pixhawk through the networking gateway (Mission Planner MAVLink
mirror or MAVProxy on the networking laptop) and the SiK radio, and logs
timing for each step to a CSV.

Sequence: wait for heartbeat -> HOLD -> arm -> MANUAL -> throttle pulse
          -> release -> HOLD -> disarm

Install:  pip install pymavlink
Run:      python gui_link_test.py --no-pulse                (arm/mode only, nothing spins)
          python gui_link_test.py --throttle 20 --secs 2    (20% throttle for 2 s)
          python gui_link_test.py --pwm 1800 --secs 2       (raw channel-3 input, advanced)

--throttle is a percentage of forward throttle. The script reads RC3_TRIM
(zero throttle) and RC3_MAX (full throttle) from the Pixhawk and converts it,
so it works whatever those are set to. SERVO3_TRIM (the ESC's stop value) is
a separate output setting and is not used here.

SAFETY: thruster in water or boat secured, propulsion teammate on the kill
switch, networking owner holding the ground SiK USB cable. The script always
tries to release throttle, set HOLD and disarm on exit, even after an error
or Ctrl+C.
"""
import argparse
import csv
import threading
import time
from datetime import datetime

from pymavlink import mavutil

# ArduRover custom mode numbers
MODE_MANUAL = 0
MODE_HOLD = 4
MODE_NAMES = {0: "MANUAL", 4: "HOLD", 10: "AUTO", 11: "RTL", 15: "GUIDED"}

IGNORE = 65535  # RC override: leave this channel alone
RELEASE = 0     # RC override: hand this channel back to the autopilot

ACK_RESULTS = {0: "ACCEPTED", 1: "TEMP_REJECTED", 2: "DENIED", 3: "UNSUPPORTED",
               4: "FAILED", 5: "IN_PROGRESS", 6: "CANCELLED"}


class Link:
    def __init__(self, conn, log_path):
        self.m = mavutil.mavlink_connection(conn, source_system=255, source_component=190)
        self.running = True
        self.log_f = open(log_path, "w", newline="")
        self.log = csv.writer(self.log_f)
        self.log.writerow(["step", "t_send", "t_reply", "reply_ms", "result"])

    def start_heartbeat(self):
        # A ground station must send a heartbeat about once a second.
        # The Pixhawk's GCS failsafe also listens for these.
        def beat():
            while self.running:
                self.m.mav.heartbeat_send(mavutil.mavlink.MAV_TYPE_GCS,
                                          mavutil.mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
                time.sleep(1)
        threading.Thread(target=beat, daemon=True).start()

    def record(self, step, t_send, t_reply, result):
        ms = "" if t_reply is None else round((t_reply - t_send) * 1000, 1)
        self.log.writerow([step, f"{t_send:.3f}",
                           "" if t_reply is None else f"{t_reply:.3f}", ms, result])
        self.log_f.flush()
        print(f"  {step:<22} {result:<14} {'' if ms == '' else str(ms) + ' ms'}")

    def command(self, step, cmd, p1=0, p2=0, timeout=3):
        """Send COMMAND_LONG and time the COMMAND_ACK (round trip over the link)."""
        t_send = time.time()
        self.m.mav.command_long_send(self.m.target_system, self.m.target_component,
                                     cmd, 0, p1, p2, 0, 0, 0, 0, 0)
        while time.time() - t_send < timeout:
            msg = self.m.recv_match(type="COMMAND_ACK", blocking=True, timeout=0.2)
            if msg and msg.command == cmd:
                t = time.time()
                result = ACK_RESULTS.get(msg.result, str(msg.result))
                self.record(step, t_send, t, result)
                return msg.result == 0
        self.record(step, t_send, None, "NO_ACK")
        return False

    def get_param(self, name, timeout=3):
        """Read one parameter from the Pixhawk; None if it doesn't answer."""
        self.m.mav.param_request_read_send(self.m.target_system, self.m.target_component,
                                           name.encode(), -1)
        end = time.time() + timeout
        while time.time() < end:
            msg = self.m.recv_match(type="PARAM_VALUE", blocking=True, timeout=0.2)
            if msg and msg.param_id.strip("\x00") == name:
                return msg.param_value
        return None

    def set_mode(self, mode):
        return self.command(f"mode {MODE_NAMES.get(mode, mode)}",
                            mavutil.mavlink.MAV_CMD_DO_SET_MODE,
                            mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, mode)

    def arm(self, on):
        return self.command("arm" if on else "disarm",
                            mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1 if on else 0)

    def throttle(self, ch3):
        # Channels 1-8. Only channel 3 (throttle) is overridden; steering is left alone.
        self.m.mav.rc_channels_override_send(self.m.target_system, self.m.target_component,
                                             IGNORE, IGNORE, ch3, IGNORE,
                                             IGNORE, IGNORE, IGNORE, IGNORE)

    def pulse(self, pwm, secs):
        """Hold a throttle override for `secs` (sent at 10 Hz), and time how long until
        the Pixhawk reports output 3 moving off its trim (SERVO_OUTPUT_RAW).
        That echo includes the downlink and the stream rate, so it is an upper bound
        on command-to-output time; video of the thruster gives the true start time."""
        self.m.mav.request_data_stream_send(self.m.target_system, self.m.target_component,
                                            mavutil.mavlink.MAV_DATA_STREAM_RC_CHANNELS, 10, 1)
        base = None
        msg = self.m.recv_match(type="SERVO_OUTPUT_RAW", blocking=True, timeout=2)
        if msg:
            base = msg.servo3_raw
        t_send = time.time()
        t_seen = None
        while time.time() - t_send < secs:
            self.throttle(pwm)
            end = time.time() + 0.1
            while time.time() < end:
                msg = self.m.recv_match(type="SERVO_OUTPUT_RAW", blocking=True, timeout=0.05)
                if msg and t_seen is None and base is not None and msg.servo3_raw > base + 20:
                    t_seen = time.time()
        self.throttle(RELEASE)
        result = f"out3 {base}->moved" if t_seen else f"out3 {base}, no change seen"
        self.record(f"throttle {pwm} for {secs}s", t_send, t_seen, result)

    def close(self):
        self.running = False
        self.log_f.close()


def main():
    ap = argparse.ArgumentParser(description="Oystare GUI-side control link test")
    ap.add_argument("--port", type=int, default=14550, help="UDP port the gateway sends to")
    ap.add_argument("--conn", default=None,
                    help="full pymavlink connection string, e.g. tcp:127.0.0.1:5762 "
                         "(overrides --port)")
    ap.add_argument("--throttle", type=float, default=20,
                    help="forward throttle for the pulse, in percent (default 20)")
    ap.add_argument("--pwm", type=int, default=None,
                    help="advanced: raw channel-3 input instead of --throttle")
    ap.add_argument("--secs", type=float, default=2.0, help="pulse length in seconds")
    ap.add_argument("--no-pulse", action="store_true", help="arm and change modes only")
    args = ap.parse_args()
    if not 0 < args.throttle <= 100:
        ap.error("--throttle must be between 1 and 100")

    log_path = f"gui_link_test_{datetime.now():%Y%m%d_%H%M%S}.csv"
    conn = args.conn or f"udpin:0.0.0.0:{args.port}"
    link = Link(conn, log_path)
    print(f"Connecting with {conn} to the Pixhawk via the gateway...")
    hb = link.m.wait_heartbeat(timeout=15)
    if hb is None:
        print("No heartbeat in 15 s. Check: same Wi-Fi, gateway pointed at this laptop's IP "
              f"and port {args.port}, Windows Firewall allows inbound UDP {args.port}.")
        link.close()
        return
    link.start_heartbeat()
    armed = bool(hb.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
    print(f"Heartbeat from system {link.m.target_system}: mode "
          f"{MODE_NAMES.get(hb.custom_mode, hb.custom_mode)}, {'ARMED' if armed else 'disarmed'}")

    pwm = None
    if not args.no_pulse:
        trim = link.get_param("RC3_TRIM")
        rmin = link.get_param("RC3_MIN")
        rmax = link.get_param("RC3_MAX")
        if None in (trim, rmin, rmax):
            print("Could not read RC3_TRIM/RC3_MIN/RC3_MAX from the Pixhawk. Stopping.")
            link.close()
            return
        trim, rmin, rmax = int(trim), int(rmin), int(rmax)
        print(f"Throttle input range: RC3_MIN {rmin}, RC3_TRIM {trim} (zero), RC3_MAX {rmax} (full)")
        if args.pwm is not None:
            if not rmin <= args.pwm <= rmax:
                print(f"--pwm {args.pwm} is outside {rmin}-{rmax}. Stopping.")
                link.close()
                return
            pwm = args.pwm
            if pwm <= trim:
                print(f"Note: {pwm} is at or below RC3_TRIM {trim}, so the thruster will not spin.")
        else:
            pwm = round(trim + args.throttle / 100 * (rmax - trim))
        print(f"Pulse: channel-3 input {pwm} "
              f"(~{max(0, (pwm - trim) / (rmax - trim) * 100):.0f}% forward) for {args.secs:g} s")

    plan = "arm, set modes, then disarm (no throttle)" if args.no_pulse else \
        f"arm and send a {args.secs:g} s throttle pulse"
    if input(f"This will {plan}. Kill switch ready? Type yes: ").strip() != "yes":
        link.close()
        return

    try:
        if not link.set_mode(MODE_HOLD):
            return
        if not link.arm(True):
            print("  Arming refused: check Mission Planner's Messages tab for the reason.")
            return
        if not args.no_pulse:
            if link.set_mode(MODE_MANUAL):
                link.pulse(pwm, args.secs)
    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        link.throttle(RELEASE)
        link.set_mode(MODE_HOLD)
        link.arm(False)
        link.close()
        print(f"Log saved to {log_path}")


if __name__ == "__main__":
    main()