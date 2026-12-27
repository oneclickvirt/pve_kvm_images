#!/bin/sh
set -eu

module_root=${ALPINE_MODULE_ROOT:-/lib/modules}
mkinitfs_config=${ALPINE_MKINITFS_CONFIG:-/etc/mkinitfs/mkinitfs.conf}
extlinux_config=${ALPINE_EXTLINUX_CONFIG:-/etc/update-extlinux.conf}
boot_dir=${ALPINE_BOOT_DIR:-/boot}

# The guest kernel may differ from the libguestfs appliance kernel.
kernel_release=$(
    for module_dir in "$module_root"/*-virt; do
        [ -d "$module_dir" ] || continue
        printf '%s\n' "${module_dir##*/}"
    done | sort -V | tail -n 1
)
if [ -z "$kernel_release" ]; then
    echo 'Unable to identify the installed Alpine virt kernel modules' >&2
    exit 1
fi
test -f "$mkinitfs_config"
test -d "$boot_dir"

# A package upgrade can leave the previous kernel's modules in the initramfs.
# Preserve the image's own features and drivers. LXC cloud images can use GRUB.
. "$mkinitfs_config"
echo "Rebuilding Alpine initramfs for $kernel_release"
mkinitfs -c "$mkinitfs_config" -F "${features:?missing mkinitfs features} virtio" \
    -o "$boot_dir/initramfs-virt" "$kernel_release"
test -s "$boot_dir/initramfs-virt"

if [ -f "$extlinux_config" ]; then
    # The BIOS image uses a comma-separated modules= line in update-extlinux.conf.
    . "$extlinux_config"
    for driver in virtio_pci virtio_blk virtio_scsi; do
        case ",${modules:-}," in
            *,"$driver",*) ;;
            *) modules="${modules:+$modules,}$driver" ;;
        esac
    done
    temporary_config=$(mktemp "${extlinux_config}.XXXXXX")
    sed '/^modules=/d' "$extlinux_config" > "$temporary_config"
    cat "$temporary_config" > "$extlinux_config"
    rm -f "$temporary_config"
    printf 'modules=%s\n' "$modules" >> "$extlinux_config"
    update-extlinux
fi
