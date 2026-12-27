import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / '.github/scripts/rebuild_alpine_initramfs.sh'


class AlpineInitramfsTests(unittest.TestCase):
    def test_rebuild_selects_newest_kernel_and_enables_virtio_storage(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            modules = root / 'modules'
            (modules / '6.6.134-0-virt').mkdir(parents=True)
            (modules / '6.6.142-0-virt').mkdir()
            boot = root / 'boot'
            boot.mkdir()
            mkinitfs_config = root / 'mkinitfs.conf'
            mkinitfs_config.write_text('features="base ext4"\n')
            extlinux_config = root / 'update-extlinux.conf'
            extlinux_config.write_text('modules=sd-mod,usb-storage,ext4\n')
            calls = root / 'calls'
            bindir = root / 'bin'
            bindir.mkdir()
            (bindir / 'mkinitfs').write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS_FILE"\n'
                'while [ "$#" -gt 0 ]; do\n'
                '  if [ "$1" = -o ]; then shift; printf "fixture" > "$1"; break; fi\n'
                '  shift\n'
                'done\n'
            )
            (bindir / 'update-extlinux').write_text(
                '#!/bin/sh\nprintf "update-extlinux\\n" >> "$CALLS_FILE"\n'
            )
            for executable in bindir.iterdir():
                executable.chmod(0o755)

            result = subprocess.run(
                ['sh', str(SCRIPT)],
                env=dict(os.environ, PATH=str(bindir) + ':' + os.environ['PATH'],
                         CALLS_FILE=str(calls), ALPINE_MODULE_ROOT=str(modules),
                         ALPINE_MKINITFS_CONFIG=str(mkinitfs_config),
                         ALPINE_EXTLINUX_CONFIG=str(extlinux_config),
                         ALPINE_BOOT_DIR=str(boot)),
                check=False, capture_output=True, text=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Rebuilding Alpine initramfs for 6.6.142-0-virt', result.stdout)
            self.assertIn('-c ' + str(mkinitfs_config) + ' -F base ext4 virtio -o ' +
                          str(boot / 'initramfs-virt') + ' 6.6.142-0-virt',
                          calls.read_text())
            self.assertIn('modules=sd-mod,usb-storage,ext4,virtio_pci,virtio_blk,virtio_scsi',
                          extlinux_config.read_text())
            self.assertTrue((boot / 'initramfs-virt').is_file())
            self.assertIn('update-extlinux', calls.read_text())

    def test_missing_kernel_modules_fail_without_building_an_initramfs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            modules = root / 'modules'
            modules.mkdir()
            boot = root / 'boot'
            boot.mkdir()
            mkinitfs_config = root / 'mkinitfs.conf'
            mkinitfs_config.write_text('features="base ext4"\n')
            extlinux_config = root / 'update-extlinux.conf'
            extlinux_config.write_text('modules=sd-mod,usb-storage,ext4\n')

            result = subprocess.run(
                ['sh', str(SCRIPT)],
                env=dict(os.environ, ALPINE_MODULE_ROOT=str(modules),
                         ALPINE_MKINITFS_CONFIG=str(mkinitfs_config),
                         ALPINE_EXTLINUX_CONFIG=str(extlinux_config),
                         ALPINE_BOOT_DIR=str(boot)),
                check=False, capture_output=True, text=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Unable to identify the installed Alpine virt kernel modules', result.stderr)
            self.assertFalse((boot / 'initramfs-virt').exists())


if __name__ == '__main__':
    unittest.main()
