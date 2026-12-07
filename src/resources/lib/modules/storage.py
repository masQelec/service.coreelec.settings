# SPDX-License-Identifier: GPL-2.0-or-later

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
from threading import Thread

import xbmc
import xbmcgui


def read(path):
    try:
        return path.read_text(errors='replace').strip()
    except OSError:
        return ''


def mount_table(path):
    mounts = {}
    for line in path.read_text().splitlines():
        fields, _, filesystem = line.partition(' - ')
        fields, filesystem = fields.split(), filesystem.split()
        if len(fields) < 6 or not filesystem:
            continue
        if len(filesystem) < 2:
            continue
        target = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), fields[4])
        source = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), filesystem[1])
        for key in (fields[2], source):
            mounts.setdefault(key, []).append((target, filesystem[0]))
    return mounts


def usb_disks(block=Path('/sys/block')):
    for link in sorted(block.iterdir()):
        disk = link.resolve()
        if not any((parent / 'subsystem').resolve().name == 'usb'
                   for parent in disk.parents):
            continue
        identity = read(disk / 'dev')
        if not identity or not (disk / 'size').is_file():
            continue
        try:
            partitions = sorted(path for path in disk.iterdir() if (path / 'partition').is_file())
        except FileNotFoundError:
            continue
        yield disk, identity, partitions


MOUNTINFO = Path('/proc/self/mountinfo')
USB_MEDIA_ROOTS = ('/media/', '/var/media/')


# Formatter names, arguments, blkid type and compatible mount drivers.
FORMATS = {
    'ext4': (('mkfs.ext4',), ('-O', '^orphan_file'), 'ext4', ('ext4',)),
    'FAT32': (('mkfs.vfat', 'mkfs.fat', 'mkdosfs'), ('-F', '32'), 'vfat', ('vfat',)),
    'exFAT': (('mkfs.exfat', 'mkexfatfs'), (), 'exfat', ('exfat', 'fuseblk')),
    'NTFS': (('mkfs.ntfs', 'mkntfs'), ('-Q',), 'ntfs', ('ntfs3', 'ntfs', 'fuseblk')),
}


def available_formatters():
    commands = {}
    for name, (binaries, arguments, _, _) in FORMATS.items():
        formatter = next((path for binary in binaries if (path := shutil.which(binary))), None)
        if formatter:
            commands[name] = [formatter, *arguments]
    return commands


def volume_mounts(volume, mounts):
    return list(dict.fromkeys([*mounts.get(read(volume / 'dev'), ()),
                               *mounts.get(f'/dev/{volume.name}', ())]))


def has_system_mount(volumes, mounts):
    for member in volumes:
        if any(target == '/' or target == '/flash' or target.startswith('/flash/')
               or target == '/storage' or target.startswith('/storage/')
               for target, _ in volume_mounts(member, mounts)):
            return True
    return False


def preflight(disk, partitions, volume, mounts):
    if has_system_mount([disk, *partitions], mounts):
        return 32980
    if any(read(device / 'ro') != '0' for device in (disk, volume)):
        return 32981
    if any((volume / 'holders').iterdir()):
        return 32982
    return None


class storage:
    ENABLED = True
    menu = {'90': {'name': 32970, 'menuLoader': 'load_menu', 'listTyp': 'usblist', 'InfoText': 33022}}

    def __init__(self, oeMain):
        self.oe = oeMain
        self.watched_window = None
        self.snapshot = None
        self.mount_status_cache = {}

    def load_menu(self, menuItem):
        window = self.oe.winOeMain
        self.update_devices(window)
        if self.watched_window is not window:
            self.watched_window = window
            Thread(target=self.watch_devices, args=(window,), daemon=True).start()

    def watch_devices(self, window):
        monitor = xbmc.Monitor()
        while window.visible and not monitor.waitForAbort(0.75):
            with window.menuLock:
                if window.visible and window.lastModul == 'storage':
                    self.update_devices(window, only_changes=True)

    def update_devices(self, window, only_changes=False):
        rows = {}
        try:
            mounts = mount_table(MOUNTINFO)
            for disk, identity, partitions in usb_disks():
                for volume in partitions or [disk]:
                    key = self.volume_key(disk, identity, volume)
                    props = self.volume_properties(volume, mounts)
                    props.update({'value': key, 'action': 'open_volume'})
                    rows[key] = (self.disk_label(disk), props)
        except OSError as error:
            self.oe.dbg_log('storage::load_menu', repr(error), self.oe.LOGERROR)
            rows.clear()
            rows['error'] = (self.oe._(32973), {})
        if not rows:
            rows['empty'] = (self.oe._(32971), {})
        if only_changes and rows == self.snapshot:
            return
        control = window.getControl(window.guiUsbList)
        if self.watched_window is window and list(rows) == list(self.snapshot or ()):
            for index, (key, (label, props)) in enumerate(rows.items()):
                item = control.getListItem(index)
                previous_label, previous_props = self.snapshot[key]
                if label != previous_label:
                    item.setLabel(label)
                for name in props.keys() | previous_props.keys():
                    if props.get(name) != previous_props.get(name):
                        item.setProperty(name, props.get(name, ''))
        else:
            previous = control.getSelectedItem()
            selected = previous.getProperty('value') if previous is not None else ''
            window.replaceConfigItems(window.guiUsbList, [
                window.createConfigItem(label, props) for label, props in rows.values()
            ])
            if selected in rows:
                control.selectItem(list(rows).index(selected))
        self.snapshot = rows

    @staticmethod
    def volume_key(disk, identity, volume):
        return f'{disk}:{identity}:{volume.name}:{read(volume / "dev")}'

    @staticmethod
    def disk_label(disk):
        return ' '.join(filter(None, (read(disk / 'device/vendor'),
                                      read(disk / 'device/model')))) or disk.name

    @staticmethod
    def display_size(size):
        return f'{size / 1024**3:.1f} GiB' if size >= 1024**3 else f'{size / 1024**2:.0f} MiB'

    def volume_properties(self, volume, mounts):
        props = {'device': f'/dev/{volume.name}', 'location': self.oe._(33004)}
        sectors = read(volume / 'size')
        if sectors.isdecimal():
            props['capacity'] = self.oe._(33016).format(self.display_size(int(sectors) * 512))
        metadata = read(Path('/run/udev/data') / f'b{read(volume / "dev")}')
        properties = dict(line[2:].split('=', 1) for line in metadata.splitlines()
                          if line.startswith('E:ID_FS_') and '=' in line)
        filesystem = properties.get('ID_FS_TYPE', '')
        mounted = volume_mounts(volume, mounts)
        if mounted:
            path, driver = mounted[0]
            props['location'] = path
            filesystem = filesystem if driver == 'fuseblk' else {'ntfs3': 'ntfs'}.get(driver, driver)
            try:
                stats = os.statvfs(path)
                props['available'] = self.oe._(33018).format(
                    self.display_size(stats.f_bavail * stats.f_frsize))
            except OSError:
                pass
        else:
            failure = self.mount_failure(volume)
            if failure:
                props['location'] = self.oe._(33026).format(failure)
        if filesystem:
            display_type = {'vfat': properties.get('ID_FS_VERSION', 'FAT'),
                            'ntfs': 'NTFS', 'exfat': 'exFAT'}.get(filesystem, filesystem)
            props['filesystem'] = self.oe._(33019).format(display_type)
        return props

    def mount_failure(self, volume):
        device = f'/dev/{volume.name}'
        cached = self.mount_status_cache.get(device)
        now = time.monotonic()
        if cached and cached[0] > now:
            return cached[1]

        unit = f'udevil-mount@{device.replace("/", "-")}.service'
        try:
            status = subprocess.run(
                ['/usr/bin/systemctl', 'show', '-p', 'ActiveState', '-p', 'Result',
                 '-p', 'ExecMainStatus', '--', unit],
                capture_output=True, text=True, timeout=2)
            values = dict(line.split('=', 1) for line in status.stdout.splitlines()
                          if '=' in line)
            if status.returncode or values.get('ActiveState') != 'failed':
                failure = ''
            else:
                result = values.get('ExecMainStatus', '')
                failure = f'exit {result}' if result.isdecimal() else values.get('Result', '')
                try:
                    journal = subprocess.run(
                        ['/usr/bin/journalctl', '-u', unit, '-n', '8', '--no-pager', '-o', 'cat'],
                        capture_output=True, text=True, timeout=2)
                    lines = [line.strip() for line in journal.stdout.splitlines()
                             if line.strip() and not line.startswith(('Starting ', 'Failed to start ', 'Stopped '))]
                    if journal.returncode == 0 and lines:
                        reason = ''.join(char for char in lines[-1] if char.isprintable())[:96]
                        if reason:
                            failure = reason
                except (OSError, subprocess.SubprocessError):
                    pass
        except (OSError, subprocess.SubprocessError):
            failure = ''

        self.mount_status_cache[device] = (now + 5, failure)
        return failure

    def open_volume(self, listItem):
        dialog = xbmcgui.Dialog()
        selected = listItem.getProperty('value')
        try:
            disk, identity, target = next(
                (disk, identity, volume)
                for disk, identity, partitions in usb_disks() for volume in (partitions or [disk])
                if self.volume_key(disk, identity, volume) == selected)
            before = self.partition_identity(disk, target) if disk != target else None
            disk_inode = disk.stat().st_ino
            disk_generation = read(disk / 'diskseq')
            if before is not None and not all(before):
                raise OSError('USB partition identity unavailable')
        except (OSError, StopIteration) as error:
            self.oe.dbg_log('storage::open_volume', repr(error), self.oe.LOGERROR)
            dialog.ok(self.oe._(32970), self.oe._(32973))
            return

        label = f'{self.disk_label(disk)} · /dev/{target.name}'
        actions = [self.oe._(33023)]
        if before is not None:
            actions = [self.oe._(33000), self.oe._(32984), *actions]
        action = dialog.select(label, actions)
        if action < 0:
            return
        if action == len(actions) - 1:
            self.eject_disk(dialog, disk, identity, disk_inode, disk_generation)
        elif action == 0:
            self.apply_partition_operation(dialog, disk, identity, target, before)
        else:
            formatters = available_formatters()
            formats = list(formatters)
            if not formats:
                dialog.ok(self.oe._(32984), self.oe._(32979))
                return
            index = dialog.select(self.oe._(32997), formats)
            if 0 <= index < len(formats):
                name = formats[index]
                self.apply_partition_operation(dialog, disk, identity, target, before,
                                               name, formatters[name])
        self.update_devices(self.oe.winOeMain, only_changes=True)

    def eject_disk(self, dialog, disk, identity, disk_inode, disk_generation):
        title = self.oe._(33023)
        try:
            partitions = next(parts for path, dev, parts in usb_disks()
                              if (path, dev) == (disk, identity))
            volumes = [disk, *partitions]
            mounts = mount_table(MOUNTINFO)
            if has_system_mount(volumes, mounts) or not self.system_disks_known(disk, mounts):
                dialog.ok(title, self.oe._(32980))
                return
            swap_devices = {line.split()[0] for line in read(Path('/proc/swaps')).splitlines()[1:]
                            if line.split()}
            if any(any((volume / 'holders').iterdir()) or f'/dev/{volume.name}' in swap_devices
                   for volume in volumes):
                dialog.ok(title, self.oe._(33025))
                return
            targets = sorted(
                ((path, volume) for volume in volumes for path, _ in volume_mounts(volume, mounts)),
                key=lambda entry: entry[0].count('/'), reverse=True)
            for path, volume in targets:
                if (read(disk / 'dev'), disk.stat().st_ino, read(disk / 'diskseq')) != (
                        identity, disk_inode, disk_generation):
                    raise OSError('USB disk changed during ejection')
                current = mount_table(MOUNTINFO)
                if not any(target == path for target, _ in volume_mounts(volume, current)):
                    continue
                self.unmount_path(path)
            current_volumes = next([path, *parts] for path, dev, parts in usb_disks()
                                   if (path, dev) == (disk, identity))
            current = mount_table(MOUNTINFO)
            if ((disk.stat().st_ino, read(disk / 'diskseq')) != (disk_inode, disk_generation)
                    or any(volume_mounts(volume, current) for volume in current_volumes)):
                raise OSError('USB changed or is still mounted after ejection')
        except (OSError, StopIteration, subprocess.SubprocessError) as error:
            details = getattr(error, 'stderr', None) or str(error) or repr(error)
            self.oe.dbg_log('storage::eject_disk', details, self.oe.LOGERROR)
            dialog.ok(title, self.oe._(33025))
            return
        dialog.notification(title, self.oe._(33024).format(self.disk_label(disk)),
                            xbmcgui.NOTIFICATION_INFO, 6000)

    def apply_partition_operation(self, dialog, disk, identity, target, before,
                                  format_name=None, formatter=None):
        title = self.oe._(32984 if format_name else 33000)
        device = Path('/dev') / target.name
        label = self.disk_label(disk)
        description = f'{device} → {format_name}' if format_name else str(device)
        warning = self.oe._(32986 if format_name else 33005)
        confirm = self.oe._(32988 if format_name else 33000)
        if not dialog.yesno(title, f'{label}\n{description}\n{warning}',
                            nolabel=self.oe._(32987), yeslabel=confirm):
            return
        try:
            current = next(parts for path, dev, parts in usb_disks()
                           if (path, dev) == (disk, identity) and target in parts)
            fd = os.open(device, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
            progress = None
            try:
                info = os.fstat(fd)
                number = f'{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}'
                if not stat.S_ISBLK(info.st_mode) or number != before[0]:
                    raise OSError('Unexpected block device')
                mounts = mount_table(MOUNTINFO)
                status = preflight(disk, current, target, mounts)
                if status:
                    dialog.ok(title, self.oe._(status))
                    return
                if not self.system_disks_known(disk, mounts):
                    raise OSError('System backing devices could not be excluded')
                if self.partition_identity(disk, target) != before:
                    raise OSError('USB partition changed')
                pinned_device = f'/proc/self/fd/{fd}'
                mount_types = ()
                if format_name:
                    _, _, probe_type, mount_types = FORMATS[format_name]
                else:
                    probe = self.probe_filesystem(pinned_device, fd)
                    mount_types = next((drivers for _, _, kind, drivers in FORMATS.values()
                                        if kind == probe.get('TYPE')), ())
                    if not mount_types:
                        dialog.ok(title, self.oe._(33010))
                        return
                progress = xbmcgui.DialogProgressBG()
                progress.create(title, self.oe._(32994))
                if not self.unmount_for_format(target, mounts):
                    progress.close()
                    progress = None
                    dialog.ok(title, self.oe._(32995))
                    return

                if self.partition_identity(disk, target) != before:
                    raise OSError('USB partition changed during unmount')
                mounts = mount_table(MOUNTINFO)
                status = preflight(disk, current, target, mounts)
                if status or volume_mounts(target, mounts):
                    progress.close()
                    progress = None
                    dialog.ok(title, self.oe._(status or 32995))
                    return

                if format_name:
                    progress.update(10, title, self.oe._(32990))
                    subprocess.run([*formatter, pinned_device], pass_fds=(fd,),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, text=True, check=True)
                    progress.update(33, title, self.oe._(32991).format(format_name))
                    metadata = self.probe_filesystem(pinned_device, fd)
                    if metadata.get('TYPE') != probe_type or (
                            format_name == 'FAT32' and metadata.get('VERSION') != 'FAT32'):
                        raise OSError(f'{format_name} verification failed')
                    if format_name == 'ext4' and 'orphan_file' in self.probe_ext4_features(
                            pinned_device, fd):
                        raise OSError('ext4 orphan_file feature is not supported')
                else:
                    progress.update(33, title, self.oe._(33006))
                    try:
                        self.clean_files(disk, target, before, fd, probe['TYPE'])
                    except (OSError, subprocess.SubprocessError):
                        # Restore public access after a cleanup error if the private mount is gone.
                        if not volume_mounts(target, mount_table(MOUNTINFO)):
                            self.mount_formatted_partition(disk, target, before, mount_types)
                        raise
                progress.update(66, title, self.oe._(32992))
                mountpoint = self.mount_formatted_partition(disk, target, before, mount_types)
            finally:
                os.close(fd)
                if progress is not None:
                    progress.close()
        except (OSError, StopIteration, subprocess.SubprocessError) as error:
            details = getattr(error, 'stderr', None) or str(error) or repr(error)
            self.oe.dbg_log('storage::apply_partition_operation', details, self.oe.LOGERROR)
            dialog.ok(title, self.oe._(32985 if format_name else 33008))
            return
        if mountpoint:
            dialog.notification(self.oe._(32970), self.oe._(32989 if format_name else 33011).format(mountpoint),
                                xbmcgui.NOTIFICATION_INFO, 6000)
        else:
            dialog.ok(title, self.oe._(32993).format(format_name) if format_name else self.oe._(33007))

    @staticmethod
    def probe_filesystem(device, fd):
        probe = subprocess.run(['/usr/sbin/blkid', '-p', '-s', 'TYPE', '-s', 'VERSION',
                                '-o', 'export', device], pass_fds=(fd,),
                               capture_output=True, text=True, check=True)
        return dict(line.split('=', 1) for line in probe.stdout.splitlines() if '=' in line)

    @staticmethod
    def probe_ext4_features(device, fd):
        formatter = shutil.which('tune2fs')
        if not formatter:
            raise OSError('ext4 feature verification is unavailable')
        probe = subprocess.run([formatter, '-l', device], pass_fds=(fd,),
                               capture_output=True, text=True, check=True)
        match = re.search(r'^Filesystem features:\s*(.*)$', probe.stdout, re.MULTILINE)
        if not match:
            raise OSError('ext4 feature verification failed')
        return set(match.group(1).split())

    def clean_files(self, disk, target, expected_identity, fd, filesystem):
        # Use a private mount so Tvheadend cannot start a new recording during deletion.
        directory = Path(tempfile.mkdtemp(prefix='kodielec-usb-'))
        root = directory / 'volume'
        root.mkdir()
        try:
            subprocess.run(['/usr/bin/mount', '-t', filesystem, '-o', 'nosuid,nodev,noexec',
                            f'/proc/self/fd/{fd}', str(root)],
                           pass_fds=(fd,), check=True, capture_output=True, text=True, timeout=20)
            mounts = mount_table(MOUNTINFO)
            if (self.partition_identity(disk, target) != expected_identity
                    or {path for path, _ in volume_mounts(target, mounts)} != {str(root)}):
                raise OSError('Private USB mount could not be verified')
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                for name in os.listdir(root_fd):
                    if name.casefold() == '.tvheadend-volume-id':
                        continue
                    mode = os.stat(name, dir_fd=root_fd, follow_symlinks=False).st_mode
                    if stat.S_ISDIR(mode):
                        shutil.rmtree(f'/proc/self/fd/{root_fd}/{name}')
                    else:
                        os.unlink(name, dir_fd=root_fd)
            finally:
                os.close(root_fd)
        finally:
            mounts = mount_table(MOUNTINFO)
            if any(path == str(root) for entries in mounts.values() for path, _ in entries):
                subprocess.run(['/usr/bin/umount', '--', str(root)], check=True,
                               capture_output=True, text=True, timeout=20)
            root.rmdir()
            directory.rmdir()

    def unmount_for_format(self, target, mounts):
        mounted = volume_mounts(target, mounts)
        if not mounted:
            return True
        if len(mounted) != 1:
            return False
        mountpoint, _ = mounted[0]
        try:
            self.unmount_path(mountpoint)
            return True
        except (OSError, subprocess.SubprocessError) as error:
            self.oe.dbg_log('storage::unmount_for_format',
                            getattr(error, 'stderr', None) or str(error), self.oe.LOGERROR)
            return False

    @staticmethod
    def unmount_path(mountpoint):
        # A normal unmount checks for open files and flushes pending writes.
        subprocess.run(['/usr/bin/umount', '--', mountpoint], check=True,
                       capture_output=True, text=True, timeout=20)

    def mount_formatted_partition(self, disk, target, expected_identity, mount_types):
        device = f'/dev/{target.name}'
        try:
            if self.partition_identity(disk, target) != expected_identity:
                raise OSError('USB partition changed before mount')
            # Request a metadata refresh without waiting for udev to finish the event.
            try:
                subprocess.run(['/usr/bin/udevadm', 'trigger', '--action=change',
                                str(target)], check=True, capture_output=True,
                               text=True, timeout=3)
            except (OSError, subprocess.SubprocessError) as error:
                details = getattr(error, 'stderr', None) or str(error)
                self.oe.dbg_log('storage::mount_formatted_partition (udev refresh)', details, self.oe.LOGWARNING)
            if self.partition_identity(disk, target) != expected_identity:
                raise OSError('USB partition changed before mount')
            if not volume_mounts(target, mount_table(MOUNTINFO)):
                # A previous mount may have left the oneshot unit active.
                subprocess.run(['/usr/bin/systemctl', 'restart',
                                f'udevil-mount@{device}.service'], check=True,
                               capture_output=True, text=True, timeout=15)
            if self.partition_identity(disk, target) != expected_identity:
                raise OSError('USB partition changed during mount')
            # The native unit can report success even when udevil fails.
            for mountpoint, filesystem in volume_mounts(target, mount_table(MOUNTINFO)):
                if filesystem in mount_types and mountpoint.startswith(USB_MEDIA_ROOTS):
                    return mountpoint
            raise OSError('No matching filesystem mounted under /media or /var/media')
        except (OSError, subprocess.SubprocessError) as error:
            details = getattr(error, 'stderr', None) or str(error)
            self.oe.dbg_log('storage::mount_formatted_partition', details, self.oe.LOGERROR)
            return None

    @staticmethod
    def partition_identity(disk, target):
        serial = next((value for parent in disk.parents
                       if (value := read(parent / 'serial'))), '')
        generation = read(disk / 'diskseq') or serial
        return (read(target / 'dev'), read(target / 'start'), read(target / 'size'),
                generation, disk.stat().st_ino, target.stat().st_ino)

    @staticmethod
    def system_disks_known(disk, mounts, sys_devices=Path('/sys/dev/block')):
        for essential in ('/flash', '/storage'):
            devices = [sys_devices / key for key, entries in mounts.items()
                       if re.fullmatch(r'[0-9]+:[0-9]+', key)
                       and any(path == essential for path, _ in entries)]
            if len(devices) != 1:
                return False
            backing = devices[0].resolve(strict=True)
            physical = backing.parent if (backing / 'partition').is_file() else backing
            if physical == disk or disk in backing.parents:
                return False
            if not read(physical / 'dev') or any((physical / 'slaves').iterdir()):
                return False
        return True
