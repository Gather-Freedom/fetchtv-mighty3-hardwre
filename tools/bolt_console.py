#!/usr/bin/env python3
"""
bolt_console.py -- reach the BOLT bootloader prompt on a Hybroad M616T over UART.

Why this exists
---------------
BOLT cancels its autoboot on Ctrl-C. The loader keeps printing
(RTS0 / BOX MODE / Starting HYBROAD EARLY / Starting HYBROAD M616T) *after* it
has already announced that the startup was cancelled.  A script that 
stops spamming at the "canceled" banner leaves a box that ignores every
keystroke -- which looks exactly like a hung target and is usually diagnosed as
one.

So the rules this script follows:

  1. Wait for the first byte of real boot output; 
  2. Spam Ctrl-C from that byte and keep spamming through the cancel banner,
     until the final model line ("Starting HYBROAD M616T") has been seen.
  3. Wait for the line to go quiet (~1.5 s) before typing
  4. Send the unlock code and wait for "BOLT> ".  The prompt does not echo
     until you type, so silence there is not a failure.
  5. Hand over an interactive console.

Wiring
------
P11 is silkscreened "RS232" but is 3.3 V TTL, 115200 8-N-1, no flow control.
Connect GND, and TX/RX. 

Some FTDI adapters are powered from the target's own rail, so they disappear
from the host when the box is switched off.  This script reopens the port when
that happens instead of dying. Ideally, power the adapter externally.

Usage
-----
    pip install pyserial
    ./bolt_console.py --port /dev/ttyUSB0

    # unattended: power the box from a switch, start this, then power on
    ./bolt_console.py --port /dev/ttyUSB0 --wait 120 --log boot.log

    # single command, no interactive console
    ./bolt_console.py --port /dev/ttyUSB0 --command printenv

Interactive keys are forwarded raw; quit with Ctrl-] (0x1d).
(End is Ctrl-\ on some devices)

This program only *types* at the loader.  It never writes to flash.
"""

import argparse
import os
import select
import sys
import time

try:
    import serial
except ImportError:                                    # pragma: no cover
    sys.exit("pyserial is required: pip install pyserial")


# --- markers ---------------------------------------------------------------
# Taken from a captured boot log.  ASCII only, so a truncated or re-encoded
# capture still matches after the fact.
MARK_CANCEL = b"Automatic startup canceled"
MARK_MODEL = b"Starting HYBROAD M616T"     # last line before the loader halts
MARK_PROMPT = b"BOLT> "
CTRL_C = b"\x03"
QUIT_KEY = b"\x1d"                          # Ctrl-] leaves the console


class BoltConsole:
    def __init__(self, port, baud=115200, unlock="28392221221",
                 verbose=True, log_path=None,
                 first_byte_timeout=120.0, quiet=1.5):
        self.port = port
        self.baud = baud
        self.unlock = unlock
        self.verbose = verbose
        self.log_path = log_path
        self.first_byte_timeout = first_byte_timeout
        self.quiet = quiet
        self.ser = None
        self._log = None
        self._buf = b""                     # everything seen so far

    # --- plumbing ---------------------------------------------------------

    def _open(self, retries=60, delay=0.5):
        """Open the port, retrying: the adapter can re-enumerate mid-session."""
        last = None
        for _ in range(retries):
            try:
                self.ser = serial.Serial(self.port, self.baud, timeout=0.05)
                if self.verbose:
                    print(f"[bolt] port {self.port} open at {self.baud} 8N1",
                          flush=True)
                return
            except (serial.SerialException, OSError) as exc:
                last = exc
                time.sleep(delay)
        raise SystemExit(f"[bolt] cannot open {self.port}: {last}")

    def _reopen(self):
        """Called when a read fails because the device node vanished."""
        self.ser = None
        if self.verbose:
            print("[bolt] port lost, reopening...", flush=True)
        self._open()

    def _read(self, timeout=0.05):
        try:
            self.ser.timeout = timeout
            return self.ser.read(self.ser.in_waiting or 1)
        except (serial.SerialException, OSError):
            self._reopen()
            return b""

    def _write(self, data):
        try:
            self.ser.write(data)
            self.ser.flush()
        except (serial.SerialException, OSError):
            self._reopen()
            self.ser.write(data)

    def _record(self, chunk):
        """Keep the raw capture on disk as well as on screen."""
        if not chunk:
            return
        self._buf += chunk
        if self._log:
            self._log.write(chunk)
            self._log.flush()
        if self.verbose:
            sys.stdout.write(chunk.decode("ascii", "replace"))
            sys.stdout.flush()

    def _ring(self, seconds):
        """Read for `seconds`, returning whatever arrived."""
        got = b""
        end = time.time() + seconds
        while time.time() < end:
            chunk = self._read(0.05)
            if chunk:
                got += chunk
                self._record(chunk)
        return got

    # --- stage 1: wait for the target to talk -----------------------------

    def wait_for_boot(self):
        """Block until the first byte of boot output arrives.
        """
        if self.verbose:
            print(f"[bolt] waiting up to {self.first_byte_timeout:.0f}s for "
                  f"boot output -- power the box on now", flush=True)
        end = time.time() + self.first_byte_timeout
        while time.time() < end:
            chunk = self._read(0.2)
            if chunk:
                self._record(chunk)
                if self.verbose:
                    print("\n[bolt] boot output started", flush=True)
                return True
        return False

    # --- stage 2: interrupt the autoboot ----------------------------------

    def interrupt_autoboot(self, max_wait=150.0):
        """Spam Ctrl-C until the loader has printed its final model line.

        Stopping at the "canceled" banner is the classic mistake: the loader
        prints more after it, and keys sent during that output are what put the
        prompt up.
        """
        if self.verbose:
            print("[bolt] spamming Ctrl-C", flush=True)
        seen_cancel = False
        last_byte = time.time()
        end = last_byte + max_wait
        # The marker may already be in the buffer from a previous read.
        while time.time() < end:
            self._write(CTRL_C)
            chunk = self._read(0.05)
            if chunk:
                last_byte = time.time()
                self._record(chunk)
                if not seen_cancel and MARK_CANCEL in self._buf:
                    seen_cancel = True
                    if self.verbose:
                        print("\n[bolt] cancel banner seen -- still "
                              "interrupting", flush=True)
                if MARK_MODEL in self._buf:
                    if self.verbose:
                        print("\n[bolt] model line seen -- stop interrupting",
                              flush=True)
                    return seen_cancel
            elif time.time() - last_byte > 20.0:
                # Nothing at all for 20 s: either the box is not booting or the
                # autoboot already completed.  Stop rather than guess.
                break
        return seen_cancel

    def wait_quiet(self):
        """Wait until the line has been silent for `quiet` seconds.
        """
        last = time.time()
        while time.time() - last < self.quiet:
            chunk = self._read(0.1)
            if chunk:
                last = time.time()
                self._record(chunk)

    # --- stage 3: unlock --------------------------------------------------

    def unlock_prompt(self, attempts=6, wait=2.0):
        """Send the unlock code until the prompt answers.

        Some builds accept commands without the code, and an echo can be lost,
        so retry a few times before giving up.
        """
        if self.verbose:
            print("[bolt] sending unlock code", flush=True)
        for i in range(attempts):
            self._write(self.unlock.encode() + b"\r")
            deadline = time.time() + wait
            while time.time() < deadline:
                chunk = self._read(0.1)
                if chunk:
                    self._record(chunk)
                    if MARK_PROMPT in self._buf:
                        if self.verbose:
                            print("[bolt] prompt is live", flush=True)
                        return True
        return False

    # --- stage 4: use it --------------------------------------------------

    def run_command(self, command, timeout=5.0):
        """Send one command and return everything printed until it goes quiet."""
        self._buf = b""
        self._write(command.encode() + b"\r")
        out = b""
        last = time.time()
        end = time.time() + timeout
        while time.time() < end:
            chunk = self._read(0.1)
            if chunk:
                out += chunk
                last = time.time()
                self._record(chunk)
            elif time.time() - last > 1.0:
                break
        return out.decode("ascii", "replace")

    def interact(self):
        """Raw bidirectional console, as if the port were your terminal."""
        if self.verbose:
            print("\n[bolt] interactive console -- Ctrl-] or Ctrl-\ to quit\n", flush=True)
        while True:
            try:
                readers = [self.ser, sys.stdin]
                ready, _, _ = select.select(readers, [], [], 0.2)
                if self.ser in ready:
                    chunk = self._read(0.05)
                    if chunk:
                        self._record(chunk)
                if sys.stdin in ready:
                    data = os.read(sys.stdin.fileno(), 1024)
                    if data == QUIT_KEY:
                        break
                    if not data:
                        return
                    self._write(data)
            except KeyboardInterrupt:
                # Ctrl-C belongs to the target once the prompt is up, not to us.
                self._write(CTRL_C)

    # --- lifecycle --------------------------------------------------------

    def __enter__(self):
        if self.log_path:
            self._log = open(self.log_path, "ab", buffering=0)
        self._open()
        return self

    def __exit__(self, *exc):
        if self._log:
            self._log.close()
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Interrupt a Hybroad M616T autoboot and unlock BOLT.")
    ap.add_argument("--port", required=True,
                    help="serial device, e.g. /dev/ttyUSB0 or /dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--unlock", default="28392221221",
                    help="loader unlock code (default: the M616T code)")
    ap.add_argument("--no-unlock", action="store_true",
                    help="some builds accept commands without the code")
    ap.add_argument("--wait", type=float, default=120.0,
                    help="seconds to wait for the first boot byte")
    ap.add_argument("--quiet", type=float, default=1.5,
                    help="line-quiet period before typing (s)")
    ap.add_argument("--command", help="run one BOLT command, print, and exit")
    ap.add_argument("--log", help="append the raw session to this file")
    ap.add_argument("-q", "--quiet-output", action="store_true",
                    help="do not echo the console to stdout")
    args = ap.parse_args(argv)

    with BoltConsole(args.port, args.baud, args.unlock,
                     verbose=not args.quiet_output, log_path=args.log,
                     first_byte_timeout=args.wait, quiet=args.quiet) as con:

        if not con.wait_for_boot():
            print("\n[bolt] no boot output -- check power, ground, and that "
                  "TX/RX are crossed", file=sys.stderr)
            return 3

        con.interrupt_autoboot()
        con.wait_quiet()

        if args.no_unlock:
            con._write(b"\r")
            con._ring(1.0)
        elif not con.unlock_prompt():
            print("\n[bolt] prompt did not answer.  The prompt is "
                  "time-limited: power-cycle and try again.", file=sys.stderr)
            return 4

        if args.command:
            print(con.run_command(args.command))
            return 0

        con.interact()
    return 0


if __name__ == "__main__":
    sys.exit(main())
