#!/usr/bin/env python3
# simple pandad wrapper that updates the panda first
import os
import usb1
import time
import signal
import subprocess

from panda import Panda, PandaDFU, PandaProtocolMismatch, McuType, FW_PATH
from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.common.hardware import HARDWARE
from openpilot.common.swaglog import cloudlog

from openpilot.sunnypilot.selfdrive.pandad.rivian_long_flasher import flash_rivian_long


def get_expected_signature() -> bytes:
  fn = os.path.join(FW_PATH, McuType.H7.config.app_fn)
  return Panda.get_signature_from_firmware(fn)

def flash_panda(panda_serial: str):
  panda = Panda(panda_serial)

  # skip flashing if the detected panda is not supported
  if panda.get_type() not in Panda.SUPPORTED_DEVICES:
    cloudlog.warning(f"Panda {panda_serial} is not supported (hw_type: {panda.get_type()}), skipping flash...")
    panda.close()
    return

  fw_signature = get_expected_signature()
  internal_panda = panda.is_internal()

  panda_version = "bootstub" if panda.bootstub else panda.get_version()
  panda_signature = b"" if panda.bootstub else panda.get_signature()
  cloudlog.warning(f"Panda {panda_serial} connected, version: {panda_version}, signature {panda_signature.hex()[:16]}, expected {fw_signature.hex()[:16]}")

  if panda.bootstub or panda_signature != fw_signature:
    cloudlog.info("Panda firmware out of date, update required")
    panda.flash()
    cloudlog.info("Done flashing")

  if panda.bootstub:
    bootstub_version = panda.get_version()
    cloudlog.info(f"Flashed firmware not booting, flashing development bootloader. {bootstub_version=}, {internal_panda=}")
    if internal_panda:
      HARDWARE.recover_internal_panda()
    panda.recover(reset=(not internal_panda))
    cloudlog.info("Done flashing bootstub")

  if panda.bootstub:
    cloudlog.info("Panda still not booting, exiting")
    raise AssertionError

  panda_signature = panda.get_signature()
  if panda_signature != fw_signature:
    cloudlog.info("Version mismatch after flashing, exiting")
    raise AssertionError

  panda.close()


def check_panda_support(panda_serials: list[str]) -> list[str]:
  spi_serials = set(Panda.spi_list())
  for serial in panda_serials:
    if serial in spi_serials:
      return [serial]

  for serial in panda_serials:
    panda = Panda(serial)
    is_internal = panda.is_internal()
    panda.close()
    if is_internal:
      return [serial]

  return []


def check_tici_panda() -> str:
  # Panda() writes session settings. Use only SPI queries before passing the UID to native pandad.
  class Reader(Panda):
    def __init__(self, handle):
      self._handle = handle
      self.health_version, self.can_version = self.get_packets_versions()

  if Panda.usb_list() or "BOARDD_SKIP_FW_CHECK" in os.environ:
    raise RuntimeError("Expected only internal SPI with firmware checks enabled")
  _, handle, serial, bootstub = Panda.spi_connect(None)
  if handle is None:
    raise RuntimeError("Missing TICI SPI Panda")
  try:
    if bootstub or not serial or len(serial) != 24:
      raise RuntimeError("Expected Panda application")
    p = Reader(handle)
    if p.get_uid() != serial or p.get_type() != Panda.HW_TYPE_TRES or not p.is_internal():
      raise RuntimeError("Unexpected TICI Panda")
    if (p.health_version, p.can_version) != (Panda.HEALTH_PACKET_VERSION, Panda.CAN_PACKET_VERSION):
      raise RuntimeError("Panda packet version mismatch")
    signature = get_expected_signature()
    if len(signature) != 128 or p.get_signature() != signature:
      raise RuntimeError("Panda firmware mismatch, migrate separately")
    health = p.health()
    if health["heartbeat_lost"]:
      params = Params()
      if not params.get_bool("PandaHeartbeatLost"):
        params.put_bool("PandaHeartbeatLost", True, block=True)
      cloudlog.event("heartbeat lost", deviceState=health)
    if any(health[k] for k in ("faults", "fault_status", "heartbeat_lost", "heartbeat_disabled", "controls_allowed",
                               "controls_allowed_lateral", "controls_allowed_longitudinal")):
      raise RuntimeError("Panda is not ready")
    return serial
  finally:
    handle.close()


def main() -> None:
  # signal pandad to close the relay and exit
  def signal_handler(signum, frame):
    cloudlog.info(f"Caught signal {signum}, exiting")
    nonlocal do_exit
    do_exit = True
    if process is not None:
      process.send_signal(signal.SIGINT)

  process = None
  do_exit = False
  signal.signal(signal.SIGINT, signal_handler)

  tici = HARDWARE.get_device_type() == "tici"
  # TICI checks heartbeat via SPI below.
  try:
    for s in ([] if tici else Panda.list()):
      with Panda(s) as p:
        health = p.health()
        if p.is_internal() and health["heartbeat_lost"]:
          Params().put_bool("PandaHeartbeatLost", True, block=True)
          cloudlog.event("heartbeat lost", deviceState=health)
  except Exception:
    cloudlog.exception("pandad.uncaught_exception")

  count = 0
  while not do_exit:
    if tici:
      # The shared MCU must never be automatically reset, flashed or recovered here.
      try:
        serial = check_tici_panda()
        if do_exit:
          break
        os.environ["MANAGER_DAEMON"] = "pandad"
        process = subprocess.Popen(["./pandad", serial], cwd=os.path.join(BASEDIR, "openpilot/selfdrive/pandad"))
        process.wait()
      except Exception:
        cloudlog.exception("pandad.tici")
      time.sleep(1)
      continue

    try:
      cloudlog.event("pandad.flash_and_connect", count=count)
      if (count % 2) == 0:
        HARDWARE.reset_internal_panda()
      else:
        HARDWARE.recover_internal_panda()
      count += 1

      # Flash all Pandas in DFU mode
      for serial in PandaDFU.list():
        cloudlog.info(f"Panda in DFU mode found, flashing recovery {serial}")
        PandaDFU(serial).recover()
        time.sleep(1)

      panda_serials = Panda.list()
      if len(panda_serials):
        # custom flasher for xnor's Rivian Longitudinal Upgrade Kit
        flash_rivian_long(panda_serials)
        # find the internal supported panda (e.g. skip external Black Panda)
        panda_serials = check_panda_support(panda_serials)

        assert len(panda_serials) == 1
        cloudlog.info(f"{len(panda_serials)} panda found, connecting - {panda_serials}")
        flash_panda(panda_serials[0])

        # run real pandad
        os.environ['MANAGER_DAEMON'] = 'pandad'
        process = subprocess.Popen(["./pandad"], cwd=os.path.join(BASEDIR, "openpilot/selfdrive/pandad"))
        process.wait()
    # TODO: wrap all panda exceptions in a base panda exception
    except usb1.USBError:
      # a panda was disconnected while setting everything up. let's try again
      cloudlog.exception("Panda USB exception while setting up")
    except PandaProtocolMismatch:
      cloudlog.exception("pandad.protocol_mismatch")
    except Exception:
      cloudlog.exception("pandad.uncaught_exception")


if __name__ == "__main__":
  main()
