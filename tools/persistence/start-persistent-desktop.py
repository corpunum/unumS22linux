#!/usr/bin/env python3
"""Start the persistent Arch desktop and resident model from userdata.

This is deliberately a foreground supervisor, not an init replacement.  The
Alpine/native guardian remains the rescue layer.  It never formats, repairs,
or guesses a partition: userdata must already be ext4 with the identity below.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import grp
import hashlib
import json
import os
import re
import signal
import socket
import stat
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

UUID = "1dd55c26-bd57-489a-9d9b-4c60e6f430eb"
EXPECTED_MAJOR, EXPECTED_MINOR = 259, 20
EXPECTED_SECTORS = 221257728
DEVICE = "/dev/block/by-name/userdata"
MOUNT = Path("/srv/s22")
ARCH = MOUNT / "arch"
MODEL = MOUNT / "model-bench"
DEPLOYMENT = MOUNT / ".persistent-ready.json"
RUNTIME_READY = Path("/run/s22-persistent-ready.json")
CHROOT = Path("/mnt/omarchy-trial")
LOCK = Path("/run/s22-persistent-desktop.lock")
SOUND_CARD_SYSFS = Path("/sys/class/sound/card0")
SOUND_CONTROL_SYSFS = Path("/sys/class/sound/controlC0")
SOUND_SYSFS_DEVICES = Path("/sys/devices")
SOUND_DIR = Path("/dev/snd")
SOUND_CONTROL = SOUND_DIR / "controlC0"
STRIDE_ENABLED = Path("/etc/s22-linear-stride-enabled")
WIFI_ENABLED = Path('/etc/s22-wifi-enabled')
WIFI_DISABLED = Path('/etc/s22-wifi-disabled')
TAILSCALE_ENABLED = Path('/etc/s22-tailscale-enabled')
MODEL_PROFILE_SELECTOR = Path('/etc/s22-model-profile')
QWEN2B_PROFILE = 'qwen2b'
QWEN4B_PROFILE = 'qwen4b'
QWEN4B_ALIAS = 's22-qwen4b'
# 'none': no CPU model server on :8089 at all (the resident model is the :8090 GPU server
# that s22-keepalive supervises). Selected with /etc/s22-model-profile = none.
NONE_PROFILE = 'none'
QWEN2B_MODEL_ID = '/mnt/model-bench/models/Qwen3.5-2B-Q4_0.gguf'
QWEN4B_MODEL_ID = '/mnt/model-bench/models/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive-Q4_K_M.gguf'
QWEN4B_SHA256 = '79e28ecacf84e75b6056cf4059636d435aa9eb67795780f7b7dbc7d32a962741'


class Failure(RuntimeError):
    pass


class AlreadyRunning(Failure):
    """Do not start a competing rescue compositor."""


def say(msg: str) -> None:
    print(f"start-persistent-desktop: {msg}", flush=True)


def command(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    p = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, check=False, timeout=30)
    if check and p.returncode:
        raise Failure(f"{' '.join(args)} failed ({p.returncode}): {p.stderr.strip()}")
    return p


def mount_lines() -> list[str]:
    try:
        return Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return []


def is_mounted(path: Path) -> bool:
    target = os.path.realpath(path)
    for line in mount_lines():
        fields = line.split(" - ", 1)[0].split()
        if len(fields) > 4 and os.path.realpath(fields[4]) == target:
            return True
    return False


def mount_details(path: Path) -> tuple[str, str, str] | None:
    target = os.path.realpath(path)
    for line in mount_lines():
        left, sep, right = line.partition(" - ")
        fields = left.split()
        if len(fields) > 5 and os.path.realpath(fields[4]) == target and sep:
            post = right.split()
            if len(post) >= 2:
                return fields[2], post[0], fields[5]
    return None


def stat_device(path: str) -> tuple[int, int]:
    st = os.stat(path)
    if not stat.S_ISBLK(st.st_mode):
        raise Failure(f"{path} is not a block device")
    return os.major(st.st_rdev), os.minor(st.st_rdev)


def partition_size_sectors(path: str) -> int | None:
    real = os.path.realpath(path)
    name = Path(real).name
    try:
        return int(Path(f"/sys/class/block/{name}/size").read_text().strip())
    except (OSError, ValueError):
        return None


def filesystem_uuid(path: str) -> str | None:
    # BusyBox blkid does not implement util-linux's -s/-o options.  Parse its
    # stable key/value output instead, while accepting util-linux output too.
    p = command("blkid", path, check=False)
    text = p.stdout + p.stderr
    m = re.search(r'\bUUID="?([0-9A-Fa-f-]{36})"?', text)
    return m.group(1).lower() if m else None


def selected_model_profile(selector: Path = MODEL_PROFILE_SELECTOR) -> str:
    """Read the explicit model selector, defaulting only when absent."""
    try:
        value = selector.read_text().strip()
    except FileNotFoundError:
        return QWEN2B_PROFILE
    if value == QWEN2B_PROFILE:
        return QWEN2B_PROFILE
    if value in (QWEN4B_PROFILE, QWEN4B_ALIAS):
        return QWEN4B_PROFILE
    if value == NONE_PROFILE:
        return NONE_PROFILE
    raise Failure(f"unsupported model profile {value!r}; expected qwen2b, qwen4b or none")


def model_id(profile: str) -> str | None:
    if profile == NONE_PROFILE:
        return None
    if profile == QWEN2B_PROFILE:
        return QWEN2B_MODEL_ID
    if profile == QWEN4B_PROFILE:
        return QWEN4B_MODEL_ID
    raise Failure(f"unsupported model profile {profile!r}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def preflight(*, mounted_ok: bool = False) -> dict[str, object]:
    profile = selected_model_profile()
    selected_model_id = model_id(profile)
    if Path('/proc/1/comm').read_text().strip() != 'native-guardian':
        raise Failure('PID 1 is not native-guardian')
    props = dict(line.split('=', 1) for line in
                 Path('/sys/class/block/sda36/uevent').read_text().splitlines() if '=' in line)
    if props.get('PARTNAME') != 'userdata':
        raise Failure('sysfs PARTNAME is not userdata')
    if Path('/sys/class/block/sda36/start').read_text().strip() != '28594176':
        raise Failure('userdata start sector mismatch')
    if MOUNT.is_symlink():
        raise Failure('refusing symlink userdata mountpoint')
    if not os.path.exists(DEVICE):
        raise Failure(f"missing userdata PARTNAME device: {DEVICE}")
    major, minor = stat_device(DEVICE)
    if (major, minor) != (EXPECTED_MAJOR, EXPECTED_MINOR):
        raise Failure(f"userdata device identity {(major, minor)} != {(EXPECTED_MAJOR, EXPECTED_MINOR)}")
    sectors = partition_size_sectors(DEVICE)
    if sectors != EXPECTED_SECTORS:
        raise Failure(f"userdata size {sectors} sectors != {EXPECTED_SECTORS}")
    if not os.path.islink(DEVICE) or os.path.realpath(DEVICE) != "/dev/sda36":
        raise Failure(f"userdata PARTNAME link does not resolve to /dev/sda36: {os.path.realpath(DEVICE)}")
    fs_uuid = filesystem_uuid(DEVICE)
    if fs_uuid != UUID:
        raise Failure(f"userdata UUID {fs_uuid!r} != {UUID}")
    if is_mounted(MOUNT):
        if not mounted_ok:
            raise Failure(f"{MOUNT} is already mounted; refusing to assume ownership")
        details = mount_details(MOUNT)
        if not details or details[0] != "259:20" or details[1] != "ext4" or "rw" not in details[2].split(","):
            raise Failure(f"unexpected existing mount at {MOUNT}: {details}")
    elif not mounted_ok:
        if MOUNT.exists() and any(MOUNT.iterdir()):
            raise Failure(f"nonempty unmounted mountpoint: {MOUNT}")
    if mounted_ok:
        if not ARCH.is_dir() or not MODEL.is_dir():
            raise Failure("mounted userdata lacks arch/ or model-bench/")
        if not DEPLOYMENT.is_file():
            raise Failure(f"missing deployment marker: {DEPLOYMENT}")
        try:
            marker = json.loads(DEPLOYMENT.read_text())
        except (OSError, ValueError) as e:
            raise Failure(f"invalid deployment marker: {e}")
        required = ("schema", "uuid", "arch_archive_sha256", "model_sha256",
                    "server_sha256", "chat_sha256")
        if marker.get("schema") != "s22-persistent-v1" or marker.get("uuid") != UUID:
            raise Failure("deployment marker schema or UUID mismatch")
        if any(not isinstance(marker.get(k), str) or
               not re.fullmatch(r"[0-9a-f]{64}", marker[k]) for k in required[2:]):
            raise Failure("deployment marker lacks complete SHA-256 fields")
        checks = [(MODEL / "server/bin/llama-server", "server_sha256"),
                  (ARCH / "usr/local/bin/s22-chat", "chat_sha256")]
        checks.insert(0, (MODEL / "models/Qwen3.5-2B-Q4_0.gguf", "model_sha256"))
        if profile == QWEN4B_PROFILE:
            four_b = MODEL / Path(QWEN4B_MODEL_ID).relative_to('/mnt/model-bench')
            if not four_b.is_file():
                raise Failure(f"deployment artifact missing: {four_b}")
            actual = sha256_file(four_b)
            if actual != QWEN4B_SHA256:
                raise Failure(f"SHA-256 mismatch for {four_b}: {actual} != {QWEN4B_SHA256}")
        for path, key in checks:
            if not path.is_file():
                raise Failure(f"deployment artifact missing: {path}")
            actual = sha256_file(path)
            if actual != marker[key]:
                raise Failure(f"SHA-256 mismatch for {path}: {actual} != marker")
    return {"device": DEVICE, "major": major, "minor": minor,
            "sectors": sectors, "uuid": fs_uuid, "mounted": is_mounted(MOUNT),
            "model_profile": profile, "model_id": selected_model_id}


def mount_fs(path: Path, source: str, *, fstype: str | None = None,
             options: str | None = None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    args = ["mount"]
    if fstype:
        args += ["-t", fstype]
    if options:
        args += ["-o", options]
    args += [source, str(path)]
    command(*args)


def bind(src: Path, dst: Path, *, readonly: bool = False) -> None:
    if not src.exists():
        raise Failure(f"missing bind source {src}")
    dst.mkdir(parents=True, exist_ok=True)
    if is_mounted(dst):
        raise Failure(f"refusing pre-existing mount at {dst}")
    mount_fs(dst, str(src), options="bind")
    if readonly:
        try:
            command("mount", "-o", "remount,bind,ro", str(dst))
        except BaseException:
            command('umount', str(dst), check=False)
            raise


def tmpfs(path: Path, mode: str, size: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if is_mounted(path):
        raise Failure(f'refusing pre-existing tmpfs at {path}')
    mount_fs(path, "tmpfs", fstype="tmpfs", options=f"mode={mode},size={size},nosuid")


def bind_file(src: Path, dst: Path, *, readonly: bool = False) -> None:
    if not src.exists() or dst.is_symlink():
        raise Failure(f"missing source or symlink bind destination {src} -> {dst}")
    if is_mounted(dst):
        raise Failure(f"refusing pre-existing mount at {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        dst.touch(mode=0o600)
    command('mount', '-o', 'bind', str(src), str(dst))
    if readonly:
        try:
            command('mount', '-o', 'remount,bind,ro', str(dst))
        except BaseException:
            command('umount', str(dst), check=False)
            raise


def validate_optional_audio_control(*, card_sysfs: Path = SOUND_CARD_SYSFS,
                                    control_sysfs: Path = SOUND_CONTROL_SYSFS,
                                    sysfs_devices: Path = SOUND_SYSFS_DEVICES,
                                    sound_dir: Path = SOUND_DIR,
                                    control_node: Path = SOUND_CONTROL,
                                    require_node: bool = True) -> Path | None:
    """Return the one verified ALSA control node, or raise ``Failure``.

    The class entries are expected to be symlinks, so they are resolved and
    then constrained beneath /sys/devices.  This is deliberately narrower
    than exposing /dev/snd: no PCM or mixer-state node is created or bound.
    """
    devices = sysfs_devices.resolve(strict=True)
    card = card_sysfs.resolve(strict=True)
    expected_card = devices / "platform/sound/sound/card0"
    if card != expected_card:
        raise Failure(f"unexpected sound card ancestry: {card}")
    try:
        card_id = (card_sysfs / "id").read_text().strip()
    except OSError as exc:
        raise Failure(f"cannot read sound card identity: {exc}") from exc
    if card_id != "RainbowPrince":
        raise Failure(f"unexpected sound card identity: {card_id!r}")
    control = control_sysfs.resolve(strict=True)
    if control != card / "controlC0":
        raise Failure(f"unexpected sound control ancestry: {control}")
    try:
        dev = (control_sysfs / "dev").read_text().strip()
        event = dict(line.split("=", 1) for line in
                     (control_sysfs / "uevent").read_text().splitlines() if "=" in line)
    except OSError as exc:
        raise Failure(f"cannot read sound control identity: {exc}") from exc
    if dev != "116:114" or event.get("MAJOR") != "116" or event.get("MINOR") != "114":
        raise Failure(f"unexpected controlC0 sysfs identity: dev={dev!r}")
    if event.get("DEVNAME") != "snd/controlC0":
        raise Failure(f"unexpected controlC0 DEVNAME: {event.get('DEVNAME')!r}")
    if not require_node:
        return None

    try:
        directory = sound_dir.lstat()
    except OSError as exc:
        raise Failure(f"missing ALSA directory {sound_dir}: {exc}") from exc
    mode = stat.S_IMODE(directory.st_mode)
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or mode not in (0o755, 0o777):
        raise Failure(f"unsafe ALSA directory {sound_dir} (uid={directory.st_uid}, mode={mode:o})")
    if mode == 0o777:
        os.chmod(sound_dir, 0o755)

    try:
        node = control_node.lstat()
    except OSError as exc:
        raise Failure(f"missing ALSA control node {control_node}: {exc}") from exc
    if (not stat.S_ISCHR(node.st_mode) or node.st_uid != 0 or
            stat.S_IMODE(node.st_mode) not in (0o600, 0o640, 0o660) or
            os.major(node.st_rdev) != 116 or os.minor(node.st_rdev) != 114):
        raise Failure(f"unsafe ALSA control node {control_node}")
    return control_node


def prepare_optional_audio_control() -> Path | None:
    """Trigger and validate controlC0 without making audio required startup."""
    try:
        # Validate the card's immutable platform identity before asking udev to
        # materialize the control node.  The post-trigger check repeats the
        # card check and then verifies controlC0's device identity.
        validate_optional_audio_control(require_node=False)
        command('udevadm', 'trigger', '--action=add', '--subsystem-match=sound',
                '--sysname-match=controlC0')
        command('udevadm', 'settle', '--timeout=10')
        return validate_optional_audio_control()
    except (Failure, OSError, ValueError, subprocess.SubprocessError) as exc:
        say(f"optional ALSA control unavailable; continuing without it: {exc}")
        return None


def materialize_optional_audio_control(*, card_sysfs: Path = SOUND_CARD_SYSFS,
                                       control_sysfs: Path = SOUND_CONTROL_SYSFS,
                                       sysfs_devices: Path = SOUND_SYSFS_DEVICES,
                                       sound_dir: Path = SOUND_DIR,
                                       control_node: Path = SOUND_CONTROL) -> Path:
    """Create only a missing, validated controlC0 node below a safe directory."""
    validate_optional_audio_control(card_sysfs=card_sysfs, control_sysfs=control_sysfs,
                                    sysfs_devices=sysfs_devices, sound_dir=sound_dir,
                                    control_node=control_node, require_node=False)
    directory = sound_dir.lstat()
    if directory.st_uid != 0 or not stat.S_ISDIR(directory.st_mode) or \
            stat.S_IMODE(directory.st_mode) not in (0o755, 0o777):
        raise Failure(f"unsafe ALSA directory {sound_dir}")
    try:
        audio_gid = grp.getgrnam("audio").gr_gid
    except KeyError:
        audio_gid = 0
    dirfd = os.open(sound_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        current = os.fstat(dirfd)
        if ((current.st_dev, current.st_ino) != (directory.st_dev, directory.st_ino) or
                current.st_uid != 0 or stat.S_IMODE(current.st_mode) not in (0o755, 0o777)):
            raise Failure("sound directory changed")
        if stat.S_IMODE(current.st_mode) == 0o777:
            os.fchmod(dirfd, 0o755)
        try:
            existing = os.stat(control_node.name, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            os.mknod(control_node.name, stat.S_IFCHR | 0o600,
                     os.makedev(116, 114), dir_fd=dirfd)
            os.chown(control_node.name, 0, audio_gid, dir_fd=dirfd, follow_symlinks=False)
            os.chmod(control_node.name, 0o660 if audio_gid else 0o600, dir_fd=dirfd)
            existing = os.stat(control_node.name, dir_fd=dirfd, follow_symlinks=False)
        if (not stat.S_ISCHR(existing.st_mode) or existing.st_rdev != os.makedev(116, 114) or
                existing.st_uid != 0 or stat.S_IMODE(existing.st_mode) not in (0o600, 0o640, 0o660)):
            raise Failure(f"unsafe ALSA control node {control_node}")
    finally:
        os.close(dirfd)
    return validate_optional_audio_control(card_sysfs=card_sysfs, control_sysfs=control_sysfs,
                                           sysfs_devices=sysfs_devices, sound_dir=sound_dir,
                                           control_node=control_node)


def late_prepare_optional_audio_control(*, deadline: float,
                                        card_sysfs: Path = SOUND_CARD_SYSFS,
                                        control_sysfs: Path = SOUND_CONTROL_SYSFS,
                                        sysfs_devices: Path = SOUND_SYSFS_DEVICES,
                                        sound_dir: Path = SOUND_DIR,
                                        control_node: Path = SOUND_CONTROL) -> Path | None:
    """Make one narrow attempt when both class entries are present."""
    if time.monotonic() >= deadline or not (card_sysfs.exists() and control_sysfs.exists()):
        return None
    try:
        validate_optional_audio_control(card_sysfs=card_sysfs, control_sysfs=control_sysfs,
                                        sysfs_devices=sysfs_devices, sound_dir=sound_dir,
                                        control_node=control_node, require_node=False)
        command('udevadm', 'trigger', '--action=add', '--subsystem-match=sound',
                '--sysname-match=controlC0')
        command('udevadm', 'settle', '--timeout=10')
        return materialize_optional_audio_control(
            card_sysfs=card_sysfs, control_sysfs=control_sysfs,
            sysfs_devices=sysfs_devices, sound_dir=sound_dir,
            control_node=control_node)
    except (Failure, OSError, ValueError, subprocess.SubprocessError) as exc:
        say(f"late optional ALSA control unavailable; no retry: {exc}")
        return None


def terminate(proc: subprocess.Popen[str] | None, timeout: float = 3.0) -> None:
    if not proc:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    # A session leader may exit before its children. Kill the remaining owned
    # group too; never use a process-name-wide kill.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def chroot_cmd(env: dict[str, str], *args: str) -> list[str]:
    return ["chroot", str(CHROOT), "/usr/bin/env", "-i", *
            [f"{k}={v}" for k, v in env.items()], *args]


def healthy(url: str) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=1.0) as r:
            return r.status == 200 and json.loads(r.read()).get("status") == "ok"
    except Exception:
        return False


def model_command(profile: str) -> list[str]:
    command = [
        "/usr/bin/nice", "-n", "20", "/mnt/model-bench/server/libc/ld-linux-aarch64.so.1",
        "--library-path", "/mnt/model-bench/server/libc:/mnt/model-bench/server/lib",
        "/mnt/model-bench/server/bin/llama-server", "-m", model_id(profile),
        "-t", "4", "-C", "f0", "--cpu-strict", "1", "-c", "4096", "-np", "1",
        "-ngl", "0", "--host", "127.0.0.1", "--port", "8089", "--no-webui",
    ]
    if profile == QWEN4B_PROFILE:
        command += ["-b", "64", "-ub", "32", "--cache-ram", "0"]
    return command


def start_model(log: Path, retries: int = 3, profile: str | None = None) -> subprocess.Popen[str] | None:
    profile = selected_model_profile() if profile is None else profile
    if profile == NONE_PROFILE:
        say("model profile 'none': no CPU model server on :8089")
        return None
    cmd = chroot_cmd(
        {"HOME": "/root", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        *model_command(profile))
    for attempt in range(1, retries + 1):
        try:
            with socket.create_connection(("127.0.0.1", 8089), timeout=.2):
                raise Failure("loopback port 8089 is already occupied")
        except OSError:
            pass
        say(f"starting model (attempt {attempt}/{retries})")
        with log.open("ab", buffering=0) as out:
            proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        try:
            for _ in range(120):
                if proc.poll() is not None:
                    break
                if healthy("http://127.0.0.1:8089/health"):
                    return proc
                time.sleep(0.25)
        except BaseException:
            terminate(proc)
            raise
        terminate(proc)
        time.sleep(1)
    raise Failure("model server did not become healthy after bounded retries")


LLVMPIPE_THREADS = Path('/etc/s22-llvmpipe-threads')


def llvmpipe_threads(path: Path = LLVMPIPE_THREADS) -> str:
    """llvmpipe rasterizer threads for Hyprland (default 0 = synchronous).

    With worker threads, glFlush returns before rasterization finishes and the
    software-rendered buffer reaches the command-mode panel half drawn (owner
    photo 2026-10-06: stale bottom with an llvmpipe-tile stair edge).  Zero
    threads rasterize inside the flush, so the committed frame is complete.
    """
    try:
        value = path.read_text().strip()
    except OSError:
        return '0'
    return value if value.isdigit() and int(value) <= 8 else '0'


DESKTOP_SELECTOR = Path('/etc/s22-desktop')
HYPRLAND_DESKTOP = 'hyprland'
# sway on the wlroots pixman (CPU) renderer. Phase 2 trial 2026-10-10: 62 panel
# fps at ~10% CPU on the touch-shell animation vs 1.4 fps at ~98% for
# Hyprland on llvmpipe. Opt-in only; Hyprland stays the default and fallback.
SWAY_PIXMAN_DESKTOP = 'sway-pixman'
DESKTOPS = (HYPRLAND_DESKTOP, SWAY_PIXMAN_DESKTOP)
SWAY_CONFIG = '/root/s22-sway-pixman.conf'
SWAY_WLROOTS_FIX = '/opt/s22-wlroots/libwlroots-0.20.so'
# The touch shell (quickshell) is started by s22-touchd under sway, so sway's
# readiness waits only for the clients its own config starts.
# 2026-10-10: the Omarchy layer and the Pi terminal are gone; both desktops
# start only squeekboard themselves (s22-touchd starts the touch shell).
READY_CLIENTS = {HYPRLAND_DESKTOP: ('squeekboard',),
                 SWAY_PIXMAN_DESKTOP: ('squeekboard',)}
# Hyprland fallback: plain config without Omarchy (tools/touchui/sway/
# hyprland-s22.lua); the old Omarchy one is used only if it is missing.
HYPRLAND_CONFIG = '/root/hyprland-s22.lua'
HYPRLAND_OMARCHY_CONFIG = '/root/hyprland-omarchy-ui.lua'


def selected_desktop(selector: Path = DESKTOP_SELECTOR) -> str:
    """Compositor profile from /etc/s22-desktop; missing or unknown = Hyprland."""
    try:
        value = selector.read_text().strip()
    except OSError:
        return HYPRLAND_DESKTOP
    if value in DESKTOPS:
        return value
    say(f'unknown desktop profile {value!r} in {selector}; using {HYPRLAND_DESKTOP}')
    return HYPRLAND_DESKTOP


def start_desktop(log: Path, desktop: str = HYPRLAND_DESKTOP
                  ) -> tuple[subprocess.Popen[str], subprocess.Popen[str]]:
    if desktop not in DESKTOPS:
        raise Failure(f'unsupported desktop profile {desktop!r}')
    if desktop == SWAY_PIXMAN_DESKTOP and not (CHROOT / 'usr/bin/sway').is_file():
        raise Failure('sway-pixman desktop selected but /usr/bin/sway is not installed')
    # Marker is installed only after physical-panel confirmation. An explicit
    # environment value overrides it, so '=0' retains a no-preload rescue path.
    stride_setting = os.environ.get('S22_LINEAR_STRIDE_TRIAL')
    stride_trial = stride_setting == '1' or (stride_setting is None and STRIDE_ENABLED.is_file())
    stride_library = '/opt/s22-aquamarine/libs22-linear-stride.so'
    if stride_trial and not (CHROOT / stride_library.lstrip('/')).is_file():
        raise Failure('requested display stride trial library is missing')
    seat_env = {"HOME": "/root", "PATH": "/usr/local/bin:/usr/bin:/bin",
                "SEATD_VTBOUND": "0"}
    with log.open("ab", buffering=0) as out:
        seat = subprocess.Popen(chroot_cmd(seat_env, "/usr/bin/seatd", "-u", "root", "-g", "root"),
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    sock = CHROOT / "run/seatd.sock"
    try:
        for _ in range(40):
            if sock.exists():
                break
            if seat.poll() is not None:
                raise Failure("seatd exited before creating socket")
            time.sleep(.1)
        else:
            raise Failure("seatd socket timeout")
    except BaseException:
        terminate(seat)
        raise
    env = {"HOME": "/root", "PATH": "/usr/local/bin:/opt/omarchy-source/bin:/usr/bin:/bin",
           "OMARCHY_PATH": "/opt/omarchy-source", "XDG_RUNTIME_DIR": "/run/user/0",
           "LANG": "C.UTF-8", "TZ": "Europe/Athens", "XDG_SESSION_TYPE": "wayland",
           "LIBSEAT_BACKEND": "seatd", "SEATD_VTBOUND": "0",
           "LD_LIBRARY_PATH": "/opt/s22-aquamarine:/usr/lib", "AQ_S22_DISPLAY_ONLY": "1",
           "AQ_DRM_DEVICES": "/dev/dri/card1", "LIBGL_ALWAYS_SOFTWARE": "1",
           "GALLIUM_DRIVER": "llvmpipe", "HYPRLAND_NO_CRASHREPORTER": "1"}
    if desktop == SWAY_PIXMAN_DESKTOP:
        # wlroots: pixman renderer, dumb (linear) buffers on the display-only
        # card; no GL, so neither llvmpipe nor the aquamarine stride preload.
        for key in ('AQ_S22_DISPLAY_ONLY', 'AQ_DRM_DEVICES', 'LIBGL_ALWAYS_SOFTWARE',
                    'GALLIUM_DRIVER', 'HYPRLAND_NO_CRASHREPORTER'):
            env.pop(key)
        # /opt/s22-wlroots holds the gamma-reset fix (tools/touchui/sway/
        # patch-wlroots-gamma.py) that lets the panel come back after an
        # output power-off; without it sway still runs, the Power key then
        # falls back to backlight-only in s22-display.
        libpath = ('/opt/s22-wlroots:/usr/lib' if (CHROOT / SWAY_WLROOTS_FIX.lstrip('/')).is_file()
                   else '/usr/lib')
        env.update({'WLR_RENDERER': 'pixman', 'WLR_DRM_DEVICES': '/dev/dri/card1',
                    'WLR_BACKENDS': 'drm,libinput', 'LD_LIBRARY_PATH': libpath})
        argv = ["/usr/bin/dbus-run-session", "--", "/usr/bin/sway", "-c", SWAY_CONFIG]
    else:
        if stride_trial:
            env.update({'LD_PRELOAD': stride_library, 'S22_LINEAR_STRIDE': '1'})
        env['LP_NUM_THREADS'] = llvmpipe_threads()
        hypr_conf = (HYPRLAND_CONFIG if (CHROOT / HYPRLAND_CONFIG.lstrip('/')).is_file()
                     else HYPRLAND_OMARCHY_CONFIG)
        argv = ["/usr/bin/dbus-run-session", "--", "/usr/bin/Hyprland", "--i-am-really-stupid",
                "--config", hypr_conf]
    try:
        with log.open("ab", buffering=0) as out:
            proc = subprocess.Popen(chroot_cmd(env, *argv),
                                    stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
    except BaseException:
        terminate(seat)
        raise
    return seat, proc


def wait_desktop_ready(desktop_proc: subprocess.Popen[str], desktop: str) -> None:
    """Wayland socket, then the profile's UI clients; Failure otherwise."""
    for _ in range(150):
        if desktop_proc.poll() is not None:
            raise Failure(f"{desktop} exited before readiness")
        if list((CHROOT / 'run/user/0').glob('wayland-[0-9]')):
            break
        time.sleep(.1)
    else:
        raise Failure("Wayland socket did not appear before readiness")
    for _ in range(100):
        if all(command('pidof', name, check=False).returncode == 0
               for name in READY_CLIENTS[desktop]):
            return
        if desktop_proc.poll() is not None:
            raise Failure('desktop exited while waiting for UI clients')
        time.sleep(.1)
    raise Failure('terminal, keyboard or shell did not start')


def start_desktop_with_fallback(log: Path, desktop: str
                                ) -> tuple[subprocess.Popen[str], subprocess.Popen[str], str]:
    """Start the selected desktop; a non-default profile that fails before
    readiness falls back to Hyprland in the same run (not to rescue Weston)."""
    seat = proc = None
    try:
        seat, proc = start_desktop(log, desktop)
        wait_desktop_ready(proc, desktop)
        return seat, proc, desktop
    except Failure as error:
        terminate(proc); terminate(seat)
        if desktop == HYPRLAND_DESKTOP:
            raise
        say(f'{desktop} desktop failed ({error}); falling back to {HYPRLAND_DESKTOP}')
        (CHROOT / 'run/seatd.sock').unlink(missing_ok=True)
        for sock in (CHROOT / 'run/user/0').glob('wayland-[0-9]*'):
            sock.unlink(missing_ok=True)
    seat, proc = start_desktop(log, HYPRLAND_DESKTOP)
    try:
        wait_desktop_ready(proc, HYPRLAND_DESKTOP)
    except Failure:
        terminate(proc); terminate(seat)
        raise
    return seat, proc, HYPRLAND_DESKTOP


def rescue_if_requested() -> None:
    say("execing configured Alpine rescue Weston")
    env = os.environ.copy()
    env["S22_RESCUE"] = "1"
    os.execve("/usr/local/bin/start-weston-native",
              ["/usr/local/bin/start-weston-native"], env)


def start_optional_wifi() -> subprocess.Popen | None:
    """Spawn once after desktop readiness; radio failure is not GUI failure."""
    if not WIFI_ENABLED.is_file() or WIFI_DISABLED.exists():
        return None
    try:
        script = MOUNT / 'hardware/wifi-tools/wifi-autostart.py'
        private = MOUNT / 'hardware/wifi-private'
        if not script.is_file() or private.is_symlink() or not private.is_dir():
            raise Failure('optional Wi-Fi deployment missing')
        if private.stat().st_mode & 0o077:
            raise Failure('optional Wi-Fi private directory permissions')
        fd = os.open(private / 'autostart.log', os.O_WRONLY | os.O_CREAT |
                     os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'ab', buffering=0) as out:
            os.fchmod(out.fileno(), 0o600)
            child = subprocess.Popen(['/usr/bin/python3', str(script), '--start'],
                                     stdin=subprocess.DEVNULL, stdout=out,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     close_fds=True, cwd='/')
        say(f'optional Wi-Fi startup launched pid={child.pid}')
        return child
    except Exception as error:
        say(f'optional Wi-Fi startup unavailable: {type(error).__name__}')
        return None


def prepare_data_mount(reuse: bool) -> list[Path]:
    """Never own an existing data mount; reuse only after full validation."""
    if reuse and is_mounted(MOUNT):
        preflight(mounted_ok=True)
        return []
    preflight()
    mount_fs(MOUNT, DEVICE, fstype="ext4", options="rw,noatime,nosuid,nodev,errors=remount-ro")
    return [MOUNT]


def start_clock_keeper() -> None:
    """Fix the 2021 boot clock before Tailscale needs valid TLS dates.

    `restore` is synchronous and needs no network (RTC / last saved time).
    The daemon then refines from HTTP Date/NTP once Wi-Fi is up and persists
    the time periodically.  Best effort: never blocks or fails startup.
    """
    script = MOUNT / 'hardware/bin/s22-clock'
    if not script.is_file():
        return
    try:
        result = command('/bin/sh', str(script), 'restore', check=False)
        say((result.stdout or result.stderr).strip() or 'clock keeper ran')
        subprocess.Popen(['/bin/sh', str(script), 'daemon'], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    except (OSError, subprocess.SubprocessError) as error:
        say(f'optional clock keeper unavailable: {type(error).__name__}')


def start_optional_tailscale() -> None:
    if not TAILSCALE_ENABLED.is_file():
        return
    try:
        result = command('/usr/bin/python3', str(MOUNT / 'network/start-tailscale.py'), '--start')
        say(result.stdout.strip())
    except Exception as error:
        say(f'optional Tailscale startup unavailable: {type(error).__name__}')


AUDIO_FIRMWARE_SOURCE = MOUNT / 'hardware/firmware/audio-fyi3'
KERNEL_FIRMWARE_DIR = Path('/proc/1/root/vendor/firmware')


def stage_optional_audio_firmware(source: Path = AUDIO_FIRMWARE_SOURCE,
                                  target: Path = KERNEL_FIRMWARE_DIR) -> int:
    """Copy missing stock audio firmware where the kernel loader looks.

    firmware_class.path=/vendor/firmware resolves in PID 1's ramdisk root.
    The ABOX topology (sectiongraph_tplg.bin), amp/haptic DSP images and VTS
    are requested after handoff (~60 s), so staging them here (~10 s) lets
    the stock drivers load them.  Existing files are never replaced.
    """
    copied = 0
    try:
        if not source.is_dir() or source.is_symlink() or not target.is_dir():
            return 0
        for item in sorted(source.iterdir()):
            dest = target / item.name
            if item.is_symlink() or not item.is_file() or dest.exists():
                continue
            tmp = target / ('.' + item.name + '.tmp')
            tmp.write_bytes(item.read_bytes())
            os.chmod(tmp, 0o644)
            os.rename(tmp, dest)
            copied += 1
        say(f'optional audio firmware staged: {copied} file(s)')
    except Exception as error:
        say(f'optional audio firmware staging unavailable: {type(error).__name__}')
    return copied


FIRMWARE_FALLBACK_DIR = Path('/sys/class/firmware')


def answer_audio_firmware_requests(source: Path = AUDIO_FIRMWARE_SOURCE,
                                   requests: Path = FIRMWARE_FALLBACK_DIR,
                                   seconds: float = 90.0,
                                   interval: float = 0.5) -> list[str]:
    """Serve pending sysfs-fallback requests for files we hold.

    The ABOX topology asks for sectiongraph_tplg.bin at ~3 s, before userdata
    exists, then waits 60 s in the firmware sysfs fallback.  Answer only
    requests whose exact name exists in the audio firmware directory; every
    other request (e.g. charger or Wi-Fi files) is left untouched.
    """
    served: list[str] = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            pending = sorted(requests.iterdir()) if requests.is_dir() else []
        except OSError:
            pending = []
        for req in pending:
            name = req.name.replace('!', '/')
            if name in served or '/' in name or name == 'timeout':
                continue
            image = source / name
            if image.is_symlink() or not image.is_file():
                continue
            try:
                data = image.read_bytes()
                (req / 'loading').write_text('1\n')
                with open(req / 'data', 'wb') as out:
                    out.write(data)
                (req / 'loading').write_text('0\n')
                served.append(name)
                say(f'answered firmware request {name} ({len(data)} bytes)')
            except OSError as error:
                say(f'firmware request {name} not answered: {type(error).__name__}')
                served.append(name)
        time.sleep(interval)
    return served


BUTTONS_ENABLED = MOUNT / 'buttons/enabled'
BUTTONS_DAEMON = MOUNT / 'hardware/bin/s22-buttons'


def start_optional_buttons() -> subprocess.Popen | None:
    """Physical-key daemon (logs presses, volume keys, agent hooks)."""
    if not BUTTONS_ENABLED.is_file():
        return None
    try:
        st = BUTTONS_DAEMON.stat()
        if BUTTONS_DAEMON.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise Failure('button daemon ownership changed')
        log = open(MOUNT / 'buttons/daemon.log', 'ab')
        proc = subprocess.Popen(['/usr/bin/python3', str(BUTTONS_DAEMON)],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True)
        log.close()
        say(f'optional button daemon started pid={proc.pid}')
        return proc
    except Exception as error:
        say(f'optional button daemon unavailable: {type(error).__name__}')
        return None


OPENUNUM_AUTOSTART = MOUNT / 'state/openunum/autostart'
OPENUNUM_CONTROL = MOUNT / 'hardware/bin/s22-openunum'


def start_optional_openunum() -> subprocess.Popen | None:
    """OpenUnum server for the push-to-talk assistant (opt-in marker).

    s22-openunum start is idempotent and detaches the server, so it outlives
    a desktop restart; the voice assistant also starts it on demand.
    """
    if not OPENUNUM_AUTOSTART.is_file():
        return None
    try:
        st = OPENUNUM_CONTROL.stat()
        if OPENUNUM_CONTROL.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise Failure('openunum control script ownership changed')
        log = open(OPENUNUM_AUTOSTART.parent / 'autostart.log', 'ab')
        proc = subprocess.Popen(['/bin/sh', str(OPENUNUM_CONTROL), 'start'],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True)
        log.close()
        say(f'optional OpenUnum start pid={proc.pid}')
        return proc
    except Exception as error:
        say(f'optional OpenUnum unavailable: {type(error).__name__}')
        return None


KEEPALIVE_ENABLED = MOUNT / 'state/keepalive/enabled'
KEEPALIVE_DAEMON = MOUNT / 'hardware/bin/s22-keepalive'


def start_optional_keepalive() -> subprocess.Popen | None:
    """Service keepalive: restarts OpenUnum/unumsearch, keeps volume 0 (opt-in marker).

    Detached and single-instance (flock), so a desktop restart does not
    duplicate it.
    """
    if not KEEPALIVE_ENABLED.is_file():
        return None
    try:
        st = KEEPALIVE_DAEMON.stat()
        if KEEPALIVE_DAEMON.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise Failure('keepalive ownership changed')
        log = open(KEEPALIVE_ENABLED.parent / 'daemon.log', 'ab')
        proc = subprocess.Popen(['/usr/bin/python3', str(KEEPALIVE_DAEMON)],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True)
        log.close()
        say(f'optional keepalive started pid={proc.pid}')
        return proc
    except Exception as error:
        say(f'optional keepalive unavailable: {type(error).__name__}')
        return None


def start_optional_watchdog() -> None:
    """Heat watchdog for capped jobs: best effort, idempotent (launcher checks the live pid).

    Rollback: rename /srv/s22/rust-trial/watchdog-boot.sh.
    """
    launcher = MOUNT / 'rust-trial/watchdog-boot.sh'
    try:
        if not launcher.is_file():
            return
        subprocess.run(['/bin/sh', str(launcher)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        say('optional heat watchdog launcher ran')
    except Exception as error:
        say(f'optional heat watchdog unavailable: {type(error).__name__}')


def optional_agent_web(action: str) -> None:
    """The web terminal is optional; Tailscale/rescue remain independent."""
    base = MOUNT / 'agent-web'
    if not (base / 'enabled').is_file():
        return
    try:
        script = base / 'start-agent-web.py'
        st = script.stat()
        if script.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise Failure('optional web helper ownership changed')
        result = command('/usr/bin/python3', str(script), action)
        say('optional agent web: ' + result.stdout.strip())
    except Exception as error:
        say(f'optional agent web {action} unavailable: {type(error).__name__}')


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="read-only identity and layout check")
    ap.add_argument("--foreground", action="store_true", help="run supervisor in foreground (default)")
    ap.add_argument("--reuse-data-mount", action="store_true",
                    help="reuse a validated userdata mount during a desktop-only restart")
    args = ap.parse_args()
    def stop_signal(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)
    signal.signal(signal.SIGHUP, stop_signal)
    try:
        if args.check:
            info = preflight(mounted_ok=is_mounted(MOUNT))
            print(json.dumps(info, sort_keys=True))
            return 0
        if Path("/proc/1/comm").read_text().strip() != "native-guardian":
            raise Failure("PID 1 is not native-guardian")
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        lockfd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EAGAIN):
                raise AlreadyRunning("another persistent desktop supervisor owns the lock")
            raise
        if command('pidof', 'weston', 'Hyprland', 'sway', check=False).returncode == 0:
            raise AlreadyRunning('an existing compositor is active; refusing to take it over')
        if Path("/etc/s22-persistent-disabled").exists() or Path('/run/s22-persistent-disabled').exists():
            raise Failure("persistent desktop explicitly disabled")
        owned_mounts = prepare_data_mount(args.reuse_data_mount)
        try:
            readiness = preflight(mounted_ok=True)
            profile = str(readiness['model_profile'])
            # Remote access must not depend on the model or compositor starting.
            start_clock_keeper()  # before tailscaled: TLS needs a sane date
            start_optional_tailscale()
            stage_optional_audio_firmware()
            threading.Thread(target=answer_audio_firmware_requests, daemon=True).start()
            RUNTIME_READY.unlink(missing_ok=True)
            if command('pidof', 'udevd', check=False).returncode:
                command('/sbin/udevd', '--daemon')
            # Sound is optional for desktop startup.  Trigger only the
            # verified control node; PCM nodes and mixer state remain hidden.
            audio_control = prepare_optional_audio_control()
            command('udevadm', 'trigger', '--action=add', '--subsystem-match=input')
            command('udevadm', 'trigger', '--subsystem-match=drm')
            command('udevadm', 'settle', '--timeout=10')
            # Bind the complete candidate first; all runtime submounts then
            # become visible through the same root used by chroot(2).
            bind(ARCH, CHROOT); owned_mounts.append(CHROOT)
            for p, mode, size in ((CHROOT / 'dev', '0755', '8m'),
                                  (CHROOT / "run", "0755", "64m"),
                                  (CHROOT / "tmp", "1777", "128m")):
                tmpfs(p, mode, size)
                owned_mounts.append(p)
            (CHROOT / "run/user").mkdir(parents=True, exist_ok=True)
            (CHROOT / "run/user/0").mkdir(exist_ok=True)
            os.chmod(CHROOT / "run/user/0", 0o700)
            for src, dst, ro in ((Path("/dev/dri"), CHROOT / "dev/dri", False),
                                 (Path("/dev/input"), CHROOT / "dev/input", False),
                                 (Path("/dev/pts"), CHROOT / "dev/pts", False),
                                 (Path("/proc"), CHROOT / "proc", True),
                                 (Path("/sys"), CHROOT / "sys", True),
                                 (Path("/run/udev"), CHROOT / "run/udev", True)):
                bind(src, dst, readonly=ro); owned_mounts.append(dst)
            for name in ("null", "zero", "random", "urandom"):
                bind_file(Path("/dev") / name, CHROOT / "dev" / name)
                owned_mounts.append(CHROOT / "dev" / name)
            if audio_control is not None:
                audio_target = CHROOT / "dev/snd/controlC0"
                try:
                    bind_file(audio_control, audio_target)
                except (Failure, OSError, ValueError, subprocess.SubprocessError) as exc:
                    # bind_file may have created its private placeholder before
                    # mount(2) failed; never leave that non-device in /dev.
                    if not is_mounted(audio_target) and audio_target.exists() and not audio_target.is_symlink():
                        audio_target.unlink()
                    say(f"optional ALSA control bind unavailable; continuing without it: {exc}")
                else:
                    owned_mounts.append(audio_target)
            for name, target in {'ptmx':'pts/ptmx','fd':'/proc/self/fd',
                                 'stdin':'/proc/self/fd/0','stdout':'/proc/self/fd/1',
                                 'stderr':'/proc/self/fd/2'}.items():
                (CHROOT/'dev'/name).symlink_to(target)
            (CHROOT/'dev/shm').mkdir(mode=0o1777)
            os.chmod(CHROOT/'dev/shm', 0o1777)
            tmpfs(CHROOT/'dev/shm', '1777', '128m')
            owned_mounts.append(CHROOT/'dev/shm')
            # Candidate images may carry a desktop-host stub resolver
            # (127.0.0.53).  Use the live Alpine resolver, read-only.
            bind_file(Path("/etc/resolv.conf"), CHROOT / "etc/resolv.conf", readonly=True)
            owned_mounts.append(CHROOT / "etc/resolv.conf")
            bind(MODEL, Path("/mnt/model-bench")); owned_mounts.append(Path("/mnt/model-bench"))
            bind(MODEL, CHROOT / "mnt/model-bench", readonly=True)
            owned_mounts.append(CHROOT / "mnt/model-bench")
            state = MOUNT / "state"; state.mkdir(exist_ok=True)
            model = seat = desktop = buttons = None
            try:
                model = start_model(state / "model-server.log", profile=profile)
                seat, desktop, desktop_profile = start_desktop_with_fallback(
                    state / "desktop.log", selected_desktop())
                runtime = {"uuid": UUID, "device": DEVICE,
                    "arch": str(ARCH), "model": str(MODEL), "model_port": 8089 if model else None,
                    "model_profile": profile, "model_id": model_id(profile),
                    "desktop_profile": desktop_profile, "desktop_pid": desktop.pid, "model_pid": model.pid if model else None,
                    "supervisor_pid": os.getpid(), "started_at": int(time.time())}
                RUNTIME_READY.write_text(json.dumps(runtime, sort_keys=True) + "\n")
                say("persistent desktop and model ready")
                late_audio_deadline = time.monotonic() + 90.0 if audio_control is None else None
                late_audio_done = audio_control is not None
                optional_agent_web('--start')
                buttons = start_optional_buttons()
                start_optional_openunum()
                start_optional_keepalive()
                start_optional_watchdog()
                wifi_startup = start_optional_wifi()
                model_restarts = 0
                while desktop.poll() is None:
                    if not late_audio_done:
                        if time.monotonic() >= late_audio_deadline:
                            late_audio_done = True
                        elif SOUND_CARD_SYSFS.exists() and SOUND_CONTROL_SYSFS.exists():
                            # Card registration is now observable; make one
                            # narrow attempt and never repeat after failure.
                            late_control = late_prepare_optional_audio_control(
                                deadline=late_audio_deadline)
                            late_audio_done = True
                            if late_control is not None:
                                audio_target = CHROOT / "dev/snd/controlC0"
                                try:
                                    bind_file(late_control, audio_target)
                                except (Failure, OSError, ValueError, subprocess.SubprocessError) as exc:
                                    if (not is_mounted(audio_target) and audio_target.exists() and
                                            not audio_target.is_symlink()):
                                        audio_target.unlink()
                                    say(f"late optional ALSA control bind unavailable; continuing without it: {exc}")
                                else:
                                    owned_mounts.append(audio_target)
                                    say("late optional ALSA controlC0 bound; PCM nodes remain hidden")
                    if wifi_startup is not None and wifi_startup.poll() is not None:
                        say(f'optional Wi-Fi startup exited status={wifi_startup.returncode}; no retry')
                        wifi_startup = None
                    if model is not None and model.poll() is not None:
                        if model_restarts >= 2:
                            raise Failure("model server exceeded bounded runtime restarts")
                        model_restarts += 1
                        model = start_model(state / "model-server.log", profile=profile)
                        runtime['model_pid'] = model.pid
                        runtime['model_restarts'] = model_restarts
                        RUNTIME_READY.write_text(json.dumps(runtime, sort_keys=True) + '\n')
                    time.sleep(1)
                raise Failure(f"desktop exited with status {desktop.returncode}")
            finally:
                optional_agent_web('--stop')
                terminate(buttons)
                RUNTIME_READY.unlink(missing_ok=True)
                terminate(desktop); terminate(seat); terminate(model)
        finally:
            for p in reversed(owned_mounts):
                result = command("umount", str(p), check=False)
                if result.returncode:
                    say(f'cleanup could not unmount {p}: {result.stderr.strip()}')
    except AlreadyRunning as e:
        say(f'ERROR: {e}')
        return 1
    except Exception as e:
        say(f"ERROR: {e}")
        if not args.check:
            rescue_if_requested()
        return 1
    except KeyboardInterrupt:
        say("stopping on signal")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
