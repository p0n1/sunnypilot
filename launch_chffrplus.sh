#!/usr/bin/env bash

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null && pwd )"

source "$DIR/launch_env.sh"

# TICI uses a separately provisioned C3 OS. Never install a pending overlay on it.
tici=0
if [ -f /AGNOS ]; then
  model="$(tr -d '\0' </sys/firmware/devicetree/base/model)" || exit 1
  case "$model" in
    "comma tici")
      tici=1
      export AGNOS_VERSION="20.8.3"
      cd "$DIR" || exit 1
      [[ -f SConstruct && "$(< /VERSION)" == "$AGNOS_VERSION" &&
         "$(< /sys/devices/platform/vendor/vendor:gpio-som-id/som_id)" == 8 ]] ||
        { echo "TICI requires C3 AGNOS $AGNOS_VERSION, SOM 8 and a source build" >&2; exit 1; }

      # GPIO setup can finish before the service has programmed the sensor.
      function monitor_ready {
        local pin=/sys/class/gpio/gpio1264
        [[ -r "$pin/edge" && "$(< "$pin/edge")" == falling && "$(< "$pin/direction")" == in &&
           "$(< "$pin/active_low")" == 0 && "$(< "$pin/value")" == 1 ]] &&
          systemctl is-active --quiet power_drop_monitor.service
      }
      function monitor_pid {
        systemctl show --property=MainPID --value power_drop_monitor.service
      }
      for _ in {1..50}; do
        monitor_ready && break
        sleep 0.2
      done
      power_pid=$(monitor_pid) || exit 1
      sleep 0.5
      if ! monitor_ready || [[ ! "$power_pid" =~ ^[1-9][0-9]*$ || "$(monitor_pid)" != "$power_pid" ]]; then
        echo "TICI power monitor unavailable or restarting" >&2
        exit 1
      fi
      ;;
    "comma tizi"|"comma mici") ;;
    *) echo "Unknown AGNOS board" >&2; exit 1 ;;
  esac
fi

function agnos_init {
  # TODO: move this to agnos
  sudo rm -f /data/etc/NetworkManager/system-connections/*.nmmeta
  rm -f /data/scons_cache/config.lock

  # set success flag for current boot slot
  sudo abctl --set_success

  # Check if AGNOS update is required
  if [ "$(< /VERSION)" != "$AGNOS_VERSION" ]; then
    AGNOS_PY="$DIR/openpilot/common/hardware/comma/agnos.py"
    MANIFEST="$DIR/openpilot/system/hardware/comma/agnos.json"
    if "$AGNOS_PY" --verify "$MANIFEST"; then
      sudo reboot
    fi
    while true; do
      "$DIR/openpilot/common/hardware/comma/updater" "$AGNOS_PY" "$MANIFEST"
    done
  fi
}

function launch {
  # Remove orphaned git lock if it exists on boot
  [ -f "$DIR/.git/index.lock" ] && rm -f "$DIR/.git/index.lock"

  # Check to see if there's a valid overlay-based update available. Conditions
  # are as follows:
  #
  # 1. The DIR init file has to exist, with a newer modtime than anything in
  #    the DIR Git repo. This checks for local development work or the user
  #    switching branches/forks, which should not be overwritten.
  # 2. The FINALIZED consistent file has to exist, indicating there's an update
  #    that completed successfully and synced to disk.

  if [ "$tici" = 0 ] && [ -f "${DIR}/.overlay_init" ]; then
    find "${DIR}/.git" -newer "${DIR}/.overlay_init" | grep -q '.' 2> /dev/null
    if [ $? -eq 0 ]; then
      echo "${DIR} has been modified, skipping overlay update installation"
    else
      if [ -f "${STAGING_ROOT}/finalized/.overlay_consistent" ]; then
        if [ ! -d /data/safe_staging/old_openpilot ]; then
          echo "Valid overlay update found, installing"
          LAUNCHER_LOCATION="${BASH_SOURCE[0]}"

          mv "$DIR" /data/safe_staging/old_openpilot
          mv "${STAGING_ROOT}/finalized" "$DIR"
          cd "$DIR"
          # releases before the openpilot/ move can't swap AGNOS on newer AGNOS, use ours
          [ ! -L system/hardware/tici/agnos.json ] && /data/safe_staging/old_openpilot/openpilot/common/hardware/comma/agnos.py --verify system/hardware/tici/agnos.json && sudo reboot

          echo "Restarting launch script ${LAUNCHER_LOCATION}"
          unset AGNOS_VERSION
          exec "${LAUNCHER_LOCATION}"
        else
          echo "openpilot backup found, not updating"
          # TODO: restore backup? This means the updater didn't start after swapping
        fi
      fi
    fi
  fi

  # handle pythonpath
  ln -sfn "$(pwd)" /data/pythonpath
  export PYTHONPATH="$PWD"

  # submodule package symlinks for PYTHONPATH imports on device.
  # on PC these come from editable installs via pyproject.toml / uv.
  ln -sfn msgq_repo/msgq msgq
  ln -sfn opendbc_repo/opendbc opendbc
  ln -sfn rednose_repo/rednose rednose
  ln -sfn teleoprtc_repo/teleoprtc teleoprtc
  ln -sfn tinygrad_repo/tinygrad tinygrad

  # hardware specific init
  if [ "$tici" = 0 ] && [ -f /AGNOS ]; then
    agnos_init
  fi

  # write tmux scrollback to a file
  tmux capture-pane -pq -S-1000 > /tmp/launch_log

  # start manager
  cd openpilot/system/manager || exit 1
  # Quickboot creates the marker even for local builds. Always check sources on TICI.
  if [ "$tici" = 1 ] || [ ! -f "$DIR/prebuilt" ]; then
    ./build.py || { [ "$tici" = 0 ] || exit 1; }
  fi
  # Building can take minutes. Check again just before starting the manager.
  if [ "$tici" = 1 ] && { ! monitor_ready || [[ "$(monitor_pid)" != "$power_pid" ]]; }; then
    echo "TICI power monitor unavailable after build" >&2
    exit 1
  fi
  ./manager.py

  # if broken, keep on screen error
  while true; do sleep 1; done
}

launch
