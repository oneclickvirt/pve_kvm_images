import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import hosted_image_test as runtime

UUID = '8b191a6f-9ac3-430f-be5a-b2a43e402434'
CMD = 'Kernel command line: root=UUID=' + UUID + ' ro\n'
WAIT = 'Expecting device /dev/disk/by-uuid/' + UUID + '...\n'
DRACUT = 'Generating "/run/initramfs/rdsosreport.txt"\nEntering emergency mode.\n'


class RootDeviceTests(unittest.TestCase):
    def test_current_dracut_failure_or_matching_timeout(self):
        for log in (CMD + WAIT + DRACUT,
                    CMD + 'Timed out waiting for device dev-disk-by\\x2duuid-' +
                    UUID.replace('-', '\\x2d') + '.device\n',
                    CMD + 'dracut-initqueue: Warning: /dev/disk/by-uuid/' + UUID + ' does not exist'):
            with self.subTest(log=log):
                self.assertTrue(runtime.guest_root_storage_failure(log))

    def test_waiting_and_unrelated_devices_are_not_root_failures(self):
        for tail in ('A start job is running for /dev/disk/by-uuid/' + UUID,
                     'Timed out waiting for device /dev/disk/by-uuid/1111-2222\n',
                     'Found device /dev/disk/by-uuid/' + UUID + '\n' + DRACUT,
                     'Mounted /sysroot.\n' + DRACUT, 'Switching root.\n' + DRACUT,
                     'Entering emergency mode.\n', 'localhost login:\n',
                     DRACUT + 'Linux version 6.1\n' + CMD, DRACUT + 'reboot: Restarting system\n'):
            with self.subTest(tail=tail):
                self.assertFalse(runtime.guest_root_storage_failure(CMD + WAIT + tail))

    def test_retry_uses_the_same_disk_and_waits_for_a_new_boot_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'test-key.pub').write_text('ssh-ed25519 fixture')
            attempts = []

            def start(args, **kwargs):
                attempts.append(args)
                if len(attempts) < 3:
                    (folder / 'serial.log').write_text(CMD + WAIT + DRACUT)
                return Mock(**{'poll.return_value': None})

            def check(*args):
                if len(attempts) < 3:
                    raise OSError('guest unavailable')
                return next(ids)

            ids = iter(['boot-1', 'boot-1', 'boot-2'])
            with patch.object(runtime.os, 'uname', return_value=SimpleNamespace(machine='x86_64')), \
                 patch.object(runtime, 'run', return_value=SimpleNamespace(stdout='{"virtual-size": 1}')), \
                 patch.object(runtime, 'kvm_available', return_value=False), \
                 patch.object(runtime, 'firmware', return_value=[]), \
                 patch.object(runtime.subprocess, 'Popen', side_effect=start), \
                 patch.object(runtime, 'time') as clock, \
                 patch.object(runtime, 'qga_check', side_effect=check) as check_guest, \
                 patch.object(runtime, 'qga_command') as command, \
                 patch.object(runtime, 'ssh_command', side_effect=OSError()):
                clock.monotonic.side_effect = iter(range(0, 3000, 50))
                runtime.qemu_test(folder, folder / 'image.qcow2')
            self.assertEqual(len(attempts), 3)
            for args, driver in zip(attempts, ['virtio-blk-pci', 'scsi-hd', 'ide-hd']):
                self.assertTrue(any(arg.startswith(driver + ',drive=guestdisk') for arg in args))
                self.assertIn('file=' + str(folder / 'validation-overlay.qcow2') +
                              ',format=qcow2,if=none,id=guestdisk', args)
            self.assertEqual(command.call_args.args[1:3], ('guest-shutdown', {'mode': 'reboot'}))
            self.assertEqual(check_guest.call_count, 5)
