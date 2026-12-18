#!/usr/bin/env python3
import fcntl
import os
import re
import time
import shutil
import stat
import threading
from pathlib import Path
from openpilot.common.hardware import HARDWARE
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.system.loggerd.config import get_available_bytes, get_available_percent
from openpilot.system.loggerd.uploader import listdir_by_creation
from openpilot.system.loggerd.xattr_cache import getxattr

MIN_BYTES = 5 * 1024 * 1024 * 1024
MIN_PERCENT = 10

DELETE_LAST = ['boot', 'crash']

PRESERVE_ATTR_NAME = 'user.preserve'
PRESERVE_ATTR_VALUE = b'1'
PRESERVE_COUNT = 5


def clear_stale_segment_locks() -> None:
  # Called before starting any writers. A surviving TICI loggerd holds a shared
  # lock on this directory, even when paused or the system clock changes.
  known = {"rlog.lock", "fcamera.hevc.lock", "ecamera.hevc.lock", "dcamera.hevc.lock", "qcamera.ts.lock"}
  flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
  try:
    root = os.open(os.path.normpath(Paths.log_root()), flags)
  except FileNotFoundError:
    return
  except OSError:
    cloudlog.exception("cannot open log root")
    return
  try:
    fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
    for name in os.listdir(root):
      if not re.fullmatch(r"[0-9a-f]{8}--[0-9a-f]{10}--[0-9]+", name):
        continue
      try:
        segment = os.open(name, flags, dir_fd=root)
        try:
          for lock in known.intersection(os.listdir(segment)):
            info = os.stat(lock, dir_fd=segment, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_size == 0:
              os.unlink(lock, dir_fd=segment)
        finally:
          os.close(segment)
      except OSError:
        cloudlog.exception("skipping unreadable log segment")
  except BlockingIOError:
    cloudlog.warning("logger still running, keeping segment locks")
  except OSError:
    cloudlog.exception("skipping stale lock cleanup")
  finally:
    os.close(root)


def low_internal_space() -> bool:
  # Keep upstream thresholds for removable storage and other devices.
  min_bytes, min_percent = (8 * 1024**3, 20) if HARDWARE.get_device_type() == "tici" else (MIN_BYTES, MIN_PERCENT)
  return (get_available_bytes(default=min_bytes + 1) < min_bytes or
          get_available_percent(default=min_percent + 1) < min_percent)


# One TICI segment normally covers one minute. Preserve log pairs in place:
# copying an rlog just to delete its videos adds unnecessary flash writes.
VIDEO_FILES = {"fcamera.hevc", "ecamera.hevc", "dcamera.hevc", "qcamera.ts"}
LOG_FILES = {"rlog.zst", "qlog.zst"}
VIDEO_COUNT = 60
LOW_VIDEO_COUNT = 45
ARCHIVE_BYTES = 5 * 1024**3
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def segment_files(fd: int) -> dict | None:
  names = set(os.listdir(fd))
  if not names or not names <= VIDEO_FILES | LOG_FILES:
    return None  # includes every .lock and any unknown file
  files = {}
  for name in names:
    s = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
      return None
    files[name] = (s.st_ino, s.st_size, s.st_mtime_ns, s.st_blocks * 512)
  return files


def tici_candidates(root: int, low: bool) -> list:
  # Order by route counter and numeric segment, never by the device wall clock.
  names = [n for n in os.listdir(root) if re.fullmatch(r"[0-9a-f]{8}--[0-9a-f]{10}--(?:0|[1-9][0-9]*)", n)]
  names.sort(key=lambda n: (n.rpartition("--")[0], int(n.rpartition("--")[2])))
  newest = set(names[-3:])
  protected = set()
  videos, logs = [], []
  log_bytes = 0
  for name in reversed(names):
    route, _, part = name.rpartition("--")
    try:
      fd = os.open(name, DIR_FLAGS, dir_fd=root)
      try:
        # The uploader caches missing attributes. Read bookmarks fresh, even
        # on locked segments, before considering their two predecessors.
        marked = PRESERVE_ATTR_NAME in os.listxattr(fd)
        files = None if marked or name in protected else segment_files(fd)
      finally:
        os.close(fd)
    except OSError:
      marked = True  # Cannot safely rule out a bookmark.
    if marked:
      protected.update(f"{route}--{i}" for i in range(max(0, int(part) - 2), int(part) + 1))
      continue
    if files is None:
      continue
    if files.keys() & VIDEO_FILES:
      videos.append((name, files, True))
    else:
      logs.append((name, files, False))
      log_bytes += sum(info[3] for info in files.values())

  # Prefer video thinning, then expire the oldest log-only segments. Under
  # pressure allow a shorter video window before sacrificing archived logs.
  keep = LOW_VIDEO_COUNT if low else VIDEO_COUNT
  choices = list(reversed(videos[keep:]))
  if low or log_bytes > ARCHIVE_BYTES:
    choices.extend(reversed(logs))
  if low:
    choices.extend(reversed(videos[:keep]))
  return [c for c in choices if c[0] not in newest]


def tici_retention_step() -> tuple[bool, str | None]:
  low = low_internal_space()
  path = os.path.normpath(Paths.log_root())
  try:
    root = os.open(path, DIR_FLAGS)
  except FileNotFoundError:
    return low, None
  except OSError:
    cloudlog.exception("cannot open log root")
    return low, None
  try:
    for name, files, video_only in tici_candidates(root, low):
      try:
        fd = os.open(name, DIR_FLAGS, dir_fd=root)
        try:
          if PRESERVE_ATTR_NAME in os.listxattr(fd) or segment_files(fd) != files:
            continue
          targets = VIDEO_FILES if video_only else LOG_FILES
          for f in sorted(files.keys() & targets):
            os.unlink(f, dir_fd=fd)
          if not files.keys() - targets:
            os.rmdir(name, dir_fd=root)  # never recurse into a segment
        finally:
          os.close(fd)
        cloudlog.info(f"pruned {'video' if video_only else 'archived logs'} from {name}")
        return True, os.path.join(path, name)
      except OSError:
        cloudlog.exception("skipping changed or inaccessible segment")
    return low, None
  except OSError:
    cloudlog.exception("cannot list log root")
    return low, None
  finally:
    os.close(root)


def use_tici_retention() -> bool:
  return HARDWARE.get_device_type() == "tici" and not Path(Paths.log_root_external()).is_mount()


def locked(path: str) -> bool:
  try:
    names = os.listdir(path)
    return os.path.islink(path) or not names or any(name.endswith(".lock") for name in names)
  except OSError:
    return True


def has_preserve_xattr(d: str) -> bool:
  try:
    return getxattr(os.path.join(Paths.log_root(), d), PRESERVE_ATTR_NAME) == PRESERVE_ATTR_VALUE
  except OSError:
    return False


def get_preserved_segments(dirs_by_creation: list[str]) -> set[str]:
  # skip deleting most recent N preserved segments (and their prior segment)
  preserved = set()
  for n, d in enumerate(filter(has_preserve_xattr, reversed(dirs_by_creation))):
    if n == PRESERVE_COUNT:
      break
    date_str, _, seg_str = d.rpartition("--")

    # ignore non-segment directories
    if not date_str:
      continue
    try:
      seg_num = int(seg_str)
    except ValueError:
      continue

    # preserve segment and two prior
    for _seg_num in range(max(0, seg_num - 2), seg_num + 1):
      preserved.add(f"{date_str}--{_seg_num}")

  return preserved


def deleter_step() -> tuple[bool, str | None]:
  if use_tici_retention():
    return tici_retention_step()
  if not low_internal_space():
    return False, None

  dirs = listdir_by_creation(Paths.log_root())
  preserved_dirs = get_preserved_segments(dirs)

  # remove the earliest directory we can
  for delete_dir in sorted(dirs, key=lambda d: (d in DELETE_LAST, d in preserved_dirs)):
    delete_path = os.path.join(Paths.log_root(), delete_dir)

    if locked(delete_path):
      continue

    try:
      cloudlog.info(f"deleting {delete_path}")
      shutil.rmtree(delete_path)
      return True, delete_path
    except OSError:
      cloudlog.exception(f"issue deleting {delete_path}")
  return True, None


def deleter_thread(exit_event: threading.Event):
  while not exit_event.is_set():
    if use_tici_retention():
      _, changed = tici_retention_step()
      exit_event.wait(1 if changed else 30)
      continue
    if low_internal_space():
      dirs = listdir_by_creation(Paths.log_root())
      preserved_dirs = get_preserved_segments(dirs)

      # remove the earliest directory we can
      for delete_dir in sorted(dirs, key=lambda d: (d in DELETE_LAST, d in preserved_dirs)):
        delete_path = os.path.join(Paths.log_root(), delete_dir)

        if locked(delete_path):
          continue

        if Path(Paths.log_root_external()).is_mount():
          out_of_bytes_external = get_available_bytes(default=MIN_BYTES + 1, path_type="external") < MIN_BYTES
          out_of_percent_external = get_available_percent(default=MIN_PERCENT + 1, path_type="external") < MIN_PERCENT

          if out_of_percent_external or out_of_bytes_external:
            dirs_external = listdir_by_creation(Paths.log_root_external())

            # remove the earliest external directory we can
            for delete_dir_external in sorted(dirs_external):
              delete_path_external = os.path.join(Paths.log_root_external(), delete_dir_external)
              if locked(delete_path_external):
                continue
              try:
                cloudlog.warning(f"deleting {delete_path_external}")
                shutil.rmtree(delete_path_external)
                break
              except OSError:
                cloudlog.exception(f"issue deleting {delete_path_external}")

          # move directory from internal to external
          path_external = os.path.join(Paths.log_root_external(), delete_dir)
          try:
            cloudlog.warning(f"moving {delete_path} to {path_external}")
            start = time.monotonic()
            shutil.move(delete_path, path_external)
            cloudlog.warning(f"moved {delete_path} to {path_external} in {time.monotonic() - start:.2f}s")
            break
          except Exception:
            cloudlog.error(f"issue moving {delete_path} to {path_external}")
            try:
              cloudlog.warning(f"deleting {delete_path}")
              shutil.rmtree(delete_path)
              break
            except OSError:
              cloudlog.exception(f"issue deleting {delete_path}")
          continue

        try:
          cloudlog.info(f"deleting {delete_path}")
          shutil.rmtree(delete_path)
          break
        except OSError:
          cloudlog.exception(f"issue deleting {delete_path}")
      exit_event.wait(.1)
    else:
      exit_event.wait(30)


def main():
  deleter_thread(threading.Event())


if __name__ == "__main__":
  main()
