#!/usr/bin/env python3
"""Boot public images on disposable hosted runners, with bounded software fallback."""
import argparse
import base64
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import zipfile
import fcntl
import ipaddress

HOSTED_NIC_MAC='52:54:00:12:34:56'

CHECK = """set -eu
test -s /etc/os-release || test -s /usr/lib/os-release || test -s /etc/alpine-release || test -s /etc/openwrt_release || test -s /etc/redhat-release || test -s /etc/lsb-release || { echo 'Missing guest OS identity' >&2; exit 1; }
awk '$2 ~ /:0016$/ && $4 == "0A" {found=1} END {exit !found}' /proc/net/tcp /proc/net/tcp6 || { echo 'Guest SSH port 22 is not listening' >&2; exit 1; }
https_check() {
  for url in https://github.com https://deb.debian.org; do
    if command -v curl >/dev/null 2>&1; then
      curl -fLsS --connect-timeout 5 --max-time 15 "$url" -o /dev/null && return 0
    elif command -v uclient-fetch >/dev/null 2>&1; then
      uclient-fetch -T 15 -O /dev/null "$url" && return 0
    elif command -v wget >/dev/null 2>&1 && wget --version 2>/dev/null | grep -q 'GNU Wget'; then
      wget --https-only --timeout=15 --tries=1 -q -O /dev/null "$url" && return 0
    else
      echo 'No HTTPS client with certificate verification is available' >&2
      return 1
    fi
  done
  return 1
}
network_recovery() {
  command -v ip >/dev/null 2>&1 || return 0
  interface=$(ip -o route show default 2>/dev/null | awk 'NR == 1 {for (i=1;i<=NF;i++) if ($i == "dev") {print $(i+1); exit}}')
  if [ -z "$interface" ]; then
    interface=$(ip -o link show | awk -F': ' '$2 != "lo" {sub(/@.*/, "", $2); print $2; exit}')
  fi
  [ -n "$interface" ] || return 0
  if command -v dhclient >/dev/null 2>&1; then
    if command -v timeout >/dev/null 2>&1; then timeout 20 dhclient -1 "$interface" >/dev/null 2>&1 || true
    else dhclient -1 "$interface" >/dev/null 2>&1 || true; fi
  elif command -v udhcpc >/dev/null 2>&1; then
    udhcpc -n -q -t 3 -T 3 -i "$interface" >/dev/null 2>&1 || true
  elif command -v dhcpcd >/dev/null 2>&1; then
    if command -v timeout >/dev/null 2>&1; then timeout 20 dhcpcd -n "$interface" >/dev/null 2>&1 || true
    else dhcpcd -n "$interface" >/dev/null 2>&1 || true; fi
  fi
}
if ! https_check; then
  network_recovery
  https_check || { echo 'Guest HTTPS/DNS network check failed' >&2; exit 1; }
fi
cat /proc/sys/kernel/random/boot_id
"""


def isolated_environment(overrides=None):
    environment=os.environ.copy()
    if overrides is not None:
        environment.update(overrides)
    environment.pop('GH_TOKEN',None)
    environment.pop('GITHUB_TOKEN',None)
    return environment


def run(args, **kwargs):
    environment=isolated_environment(kwargs.pop('env',None))
    return subprocess.run(args, check=True, timeout=kwargs.pop('timeout', 120), env=environment, **kwargs)


def kvm_available():
    try:
        with open('/dev/kvm','rb') as kvm:
            vmfd=fcntl.ioctl(kvm,0xAE01,0)
            os.close(vmfd)
        return True
    except OSError:return False


def qemu_accelerated(mode):
    if mode not in ('auto', 'kvm', 'tcg'):
        raise ValueError('invalid QEMU acceleration mode')
    if mode == 'tcg':
        return False
    available = kvm_available()
    if mode == 'kvm' and not available:
        raise RuntimeError('KVM was explicitly requested but is unavailable')
    return available


def guestfs_command(tool, accelerated):
    # sudo resets the caller environment. Pass the backend explicitly so
    # a forced TCG test also provisions its overlay without using KVM.
    command = ['sudo', 'env', 'LIBGUESTFS_BACKEND=direct']
    if not accelerated:
        command.append('LIBGUESTFS_BACKEND_SETTINGS=force_tcg')
    return command + [tool]


def native_test(folder, metadata, rootfs, vm=False, cli='incus'):
    alias='image-'+uuid.uuid4().hex[:12]; name='test-'+uuid.uuid4().hex[:12]
    prefix=['sudo', cli]
    def execute(script):
        result=run(prefix+['exec',name,'--','/bin/sh','-c',script],capture_output=True,text=True,timeout=50)
        return result.stdout.strip()
    def ready(previous=None):
        deadline=time.monotonic()+(600 if vm else 180)
        last_error='guest execution unavailable'
        while time.monotonic()<deadline:
            try:
                boot=execute(CHECK)
                if boot and boot!=previous: return boot
            except subprocess.CalledProcessError as error:
                last_error=(error.stderr or str(error))[-1500:]
            except (subprocess.SubprocessError,OSError) as error:
                last_error=type(error).__name__
            time.sleep(5)
        subprocess.run(prefix+['info',name,'--show-log'],timeout=30,env=isolated_environment())
        print('Last guest readiness error: '+last_error)
        raise RuntimeError('guest boot, SSH listener or external network check timed out')
    try:
        run(prefix+['image','import',str(metadata),str(rootfs),'--alias',alias],timeout=180)
        command=prefix+['init',alias,name,'-c','limits.memory=1GiB']
        if vm: command+=['--vm','-c','security.secureboot=false']
        run(command)
        if metadata.name=='metadata.tar.xz':
            address=run(prefix+['network','get','imagebr0','ipv4.address'],capture_output=True,text=True).stdout.strip()
            gateway=str(ipaddress.IPv4Interface(address).ip)
            run(prefix+['config','set',name,'user.hosted_dns',gateway])
        # Older images have init systems that need nesting for their own mount units.
        if not vm: run(prefix+['config','set',name,'security.nesting','true'])
        try:
            run(prefix+['start',name],timeout=180)
        except (subprocess.CalledProcessError,subprocess.TimeoutExpired) as error:
            start_output='\n'.join(part for part in [getattr(error,'stdout',None),getattr(error,'stderr',None)] if part).strip()
            if start_output:
                print('Incus start output:\n'+start_output[-2000:],file=sys.stderr)
            try:
                diagnostic=subprocess.run(prefix+['info',name,'--show-log'],capture_output=True,
                                           text=True,timeout=30,check=False,env=isolated_environment())
                details='\n'.join(part for part in [diagnostic.stdout,diagnostic.stderr] if part).strip()
                if details:
                    print('Incus instance diagnostics:\n'+details[-6000:],file=sys.stderr)
                elif diagnostic.returncode:
                    print('Incus instance diagnostics unavailable (exit '+str(diagnostic.returncode)+')',file=sys.stderr)
            except (OSError,subprocess.SubprocessError) as diagnostic_error:
                print('Incus instance diagnostics unavailable: '+type(diagnostic_error).__name__,file=sys.stderr)
            raise
        boot=ready()
        run(prefix+['restart',name,'--force'],timeout=180)
        ready(boot)
        print('Runtime validation: native '+('VM' if vm else 'container')+' boot, SSH listener, network and restart passed')
    finally:
        for command in [prefix+['delete',name,'--force'],prefix+['image','delete',alias]]:
            try:
                subprocess.run(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                               timeout=60,check=False,env=isolated_environment())
            except (OSError,subprocess.SubprocessError):
                pass


def qga_command(sock, command, arguments=None, expect_response=True):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as stream:
        stream.settimeout(10);stream.connect(str(sock))
        identifier=uuid.uuid4().hex
        stream.sendall((json.dumps({'execute':command,'arguments':arguments or {},'id':identifier})+'\n').encode())
        # QGA guest-shutdown deliberately returns no response. Readiness after
        # the request proves the reboot; a missing response is not a timeout.
        if not expect_response:return None
        buffer=b''
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            stream.settimeout(max(0.001,deadline-time.monotonic()))
            chunk=stream.recv(65536)
            if not chunk:raise ConnectionError('guest agent disconnected before its response')
            buffer+=chunk
            if len(buffer)>1024*1024:raise ValueError('guest agent response exceeded size limit')
            while b'\n' in buffer:
                line,buffer=buffer.split(b'\n',1)
                if not line.strip():continue
                value=json.loads(line)
                if value.get('id')!=identifier:continue
                if 'error' in value:raise RuntimeError('guest agent rejected command: '+str(value['error'])[:500])
                if 'return' in value:return value['return']
        raise TimeoutError('guest agent response budget exhausted')


def qga_check(sock):
    response=qga_command(sock,'guest-exec',{'path':'/bin/sh','arg':['-c',CHECK],'capture-output':True})
    deadline=time.monotonic()+60
    while time.monotonic()<deadline:
        value=qga_command(sock,'guest-exec-status',{'pid':response['pid']})
        if value.get('exited'):
            if value.get('exitcode')!=0:
                detail=base64.b64decode(value.get('err-data','')).decode(errors='replace')[-1500:]
                raise RuntimeError('guest runtime assertion failed: '+detail)
            return base64.b64decode(value.get('out-data','')).decode().strip()
        time.sleep(2)
    raise TimeoutError('guest assertion budget exhausted')


def firmware(arch, folder):
    candidates=[('/usr/share/AAVMF/AAVMF_CODE.fd','/usr/share/AAVMF/AAVMF_VARS.fd'),
                ('/usr/share/qemu-efi-aarch64/QEMU_EFI.fd',None)] if arch=='arm64' else [
                ('/usr/share/OVMF/OVMF_CODE_4M.fd','/usr/share/OVMF/OVMF_VARS_4M.fd'),
                ('/usr/share/OVMF/OVMF_CODE.fd','/usr/share/OVMF/OVMF_VARS.fd')]
    for code,variables in candidates:
        if Path(code).exists():
            if variables and Path(variables).exists():
                target=folder/'firmware-vars.fd';shutil.copyfile(variables,target)
                return ['-drive',f'if=pflash,format=raw,readonly=on,file={code}',
                        '-drive',f'if=pflash,format=raw,file={target}']
            return ['-bios',code]
    raise RuntimeError('hosted UEFI firmware is unavailable')


def ssh_command(port, key, script, password=None):
    command=['ssh','-p',str(port),'-i',str(key),'-o','IdentitiesOnly=yes',
             '-o','StrictHostKeyChecking=no','-o','UserKnownHostsFile=/dev/null',
             '-o','ConnectTimeout=5','-o','ConnectionAttempts=1','-o','LogLevel=ERROR']
    environment=dict(os.environ)
    if password:
        # These are the documented public legacy image credentials. Never put
        # a password in a command line or include it in diagnostic output.
        environment['SSHPASS']=password
        command=['sshpass','-e']+command+['-o','PreferredAuthentications=password']
    else:command+=['-o','BatchMode=yes']
    result=run(command+['root@127.0.0.1',script],capture_output=True,text=True,env=environment,timeout=50)
    return result.stdout.strip()


def firmware_without_kernel(console):
    # An EFI boot entry can hang in shim after a guest-requested first-boot
    # relabel/reboot. The earlier kernel's log is not evidence of this boot.
    last = console.rfind('BdsDxe: starting Boot')
    if last < 0:
        return False
    attempt = console[last:]
    return not any(marker in attempt for marker in ('Linux version ', 'Command line:', 'Booting Linux'))


def qemu_network_config():
    return f'version: 2\nethernets:\n  hosted:\n    match:\n      macaddress: "{HOSTED_NIC_MAC}"\n    dhcp4: true\n'


def qemu_network_device():
    return ['-device',f'virtio-net-pci,netdev=net0,mac={HOSTED_NIC_MAC},bus=hosted-port5,addr=0']


def guest_root_storage_failure(console):
    """Only retry a controller on a root-device failure in the latest boot."""
    # A relabel can reboot the guest without restarting QEMU or its serial log.
    text = re.sub(r'\x1b\[[0-9;?]*[ -/]*[@-~]', '', console).lower().replace(r'\x2d', '-')
    text = re.split(r'\blinux version |reboot: restarting system|bdsdxe: starting boot|'
                    r'\b(?:kernel )?command line:', text)[-1]
    if re.search(r'\bmounted /sysroot\b|switching root|initrd-switch-root\.service: succeeded|'
                 r'vfs: mounted root|(?:^|\s)login:\s*$', text, re.M):
        return False
    if 'mounting root: failed' in text or 'vfs: unable to mount root fs' in text:
        return True
    root = re.search(r'\broot=(?:uuid=|/dev/disk/by-uuid/)([0-9a-f-]+)\b', text)
    if not root:
        return False
    device = re.compile(r'(?:/dev/disk/by-uuid/|dev-disk-by-uuid-|\buuid=)'
                        + re.escape(root[1]) + r'(?![0-9a-f-])')
    waiting = report = False
    for line in text.splitlines():
        if device.search(line) and 'root=' not in line:
            if re.search(r'timed out waiting for device|does not exist|not found', line):
                return True
            if re.search(r'expecting device|a start job is running for', line):
                waiting = True
            if 'found device' in line:
                waiting = report = False
        if waiting:
            if re.search(r'failed to mount /sysroot|dependency failed for (?:/sysroot|initrd root)', line):
                return True
            if '/run/initramfs/rdsosreport.txt' in line:
                report = True
            if report and re.search(r'entering emergency mode|you are in emergency mode', line):
                return True
    return False


def qemu_host_diagnostics(monitor):
    # Read-only HMP commands expose runtime state, never guest memory.
    for command in ['info status', 'info cpus', 'info block']:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
                stream.settimeout(5)
                stream.connect(str(monitor))
                stream.sendall((command + '\n').encode())
                chunks = []
                limit = 16384
                deadline = time.monotonic() + 5
                while limit > 0 and time.monotonic() < deadline:
                    stream.settimeout(max(0.001, deadline - time.monotonic()))
                    chunk = stream.recv(min(4096, limit))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    limit -= len(chunk)
                    data = b''.join(chunks)
                    # The first prompt is the greeting; await the reply prompt.
                    if data.count(b'(qemu)') >= 2:
                        break
                detail = b''.join(chunks).decode(errors='replace')
                if detail:
                    print('QEMU '+command+' diagnostics:\n'+detail[-8000:], file=sys.stderr)
        except (OSError, socket.timeout) as error:
            print('QEMU '+command+' diagnostics unavailable: '+type(error).__name__, file=sys.stderr)


def qemu_cpu_model(arch, accelerated):
    # Hosted QEMU 8.2 ARM TCG advertises MOPS under max. New EL10 kernels
    # select its memset implementation and can panic in move_module while
    # SETGM crosses a page boundary. Use an ARMv8.2 baseline without MOPS:
    # QEMU 8.2 cannot disable MOPS with a CPU property. KVM keeps the real
    # host CPU; this changes only the disposable test machine.
    if accelerated:
        return 'host'
    return 'neoverse-n1' if arch == 'arm64' else 'max'


def qemu_entropy_devices():
    # EL initramfs can block waiting for CRNG initialization on a new VM,
    # particularly under ARM TCG. Supply real host entropy through virtio,
    # as native Incus/LXD already do, rather than weakening guest randomness.
    return ['-object', 'rng-random,id=hosted-rng,filename=/dev/urandom',
            '-device', 'virtio-rng-pci,rng=hosted-rng,max-bytes=1024,period=1000']


def qemu_guest_diagnostics(disk, accelerated=True):
    # QEMU must already be stopped. These tools only read the disposable
    # overlay; the published image and its boot configuration stay intact.
    for title, command in [
        ('guest journal', guestfs_command('virt-log', accelerated) + ['-a', str(disk)]),
        ('cloud-init log', guestfs_command('virt-cat', accelerated) + ['-a', str(disk), '/var/log/cloud-init.log']),
        ('SSH authentication log', guestfs_command('virt-cat', accelerated) + ['-a', str(disk), '/var/log/secure']),
        ('SELinux audit log', guestfs_command('virt-cat', accelerated) + ['-a', str(disk), '/var/log/audit/audit.log']),
        ('SSH configuration', guestfs_command('virt-cat', accelerated) + ['-a', str(disk), '/etc/ssh/sshd_config']),
    ]:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=60,
                                    check=False, env=isolated_environment())
            details = '\n'.join(part for part in (result.stdout, result.stderr) if part).strip()
            if details:
                print('Offline '+title+' diagnostics:\n'+details[-5000:], file=sys.stderr)
        except (OSError, subprocess.SubprocessError) as error:
            print('Offline '+title+' diagnostics unavailable: '+type(error).__name__, file=sys.stderr)


def request_ssh_reboot(port, key, password):
    try:
        ssh_command(port, key, 'reboot', password)
    except subprocess.CalledProcessError as error:
        # SSH can disconnect before the reboot command returns.
        if error.returncode != 255:
            raise


def retry_unchanged_boot(previous, observed, elapsed, attempted):
    # QGA guest-shutdown does not acknowledge success. Only retry a live
    # guest after authenticating and reading its original kernel boot ID.
    return bool(previous and observed == previous and elapsed >= 45 and not attempted)


def qemu_test(folder, disk, acceleration='auto'):
    arch='arm64' if os.uname().machine=='aarch64' else 'amd64'
    accelerated=qemu_accelerated(acceleration)
    print('VM_TEST_ACCELERATION requested='+acceleration+' selected='+('kvm' if accelerated else 'tcg')+
          ' libguestfs='+('auto' if accelerated else 'tcg'), flush=True)
    overlay=folder/'validation-overlay.qcow2'
    run(['qemu-img','create','-f','qcow2','-F','qcow2','-b',str(disk.resolve()),str(overlay)])
    info=json.loads(run(['qemu-img','info','--output=json',str(disk)],capture_output=True,text=True).stdout)
    run(['qemu-img','resize',str(overlay),str(max(info['virtual-size'],10*1024**3))])
    key=folder/'test-key'
    run(['ssh-keygen','-q','-t','ed25519','-N','','-f',str(key)],capture_output=True)
    public=key.with_suffix('.pub').read_text().strip()
    seed=folder/'seed.img';user=folder/'user-data';meta=folder/'meta-data';network=folder/'network-config'
    user.write_text('#cloud-config\nssh_pwauth: false\ndisable_root: false\nusers:\n  - default\n  - name: root\n    lock_passwd: false\n    ssh_authorized_keys:\n      - '+public+'\n')
    meta.write_text('instance-id: hosted-'+uuid.uuid4().hex+'\nlocal-hostname: image-test\n')
    network.write_text(qemu_network_config())
    run(['cloud-localds','--network-config='+str(network),str(seed),str(user),str(meta)])
    # Seed only the temporary overlay so cloud images that ignore the
    # NoCloud root user entry remain testable without changing the release.
    try:
        consumer_password=secrets.token_urlsafe(32)
        run(guestfs_command('virt-customize', accelerated)+['-a',str(overlay),'--ssh-inject','root:file:'+str(key.with_suffix('.pub')),
             '--root-password','password:'+consumer_password,'--selinux-relabel','--no-network'],capture_output=True,timeout=600,
            env=isolated_environment())
    except subprocess.CalledProcessError:
        raise RuntimeError('consumer key provisioning failed on the disposable overlay') from None
    serial=folder/'serial.log';sock=folder/'guest-agent.sock';monitor=folder/'monitor.sock'
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
    command=['qemu-system-aarch64' if arch=='arm64' else 'qemu-system-x86_64',
             '-machine','virt' if arch=='arm64' else 'q35','-accel','kvm' if accelerated else 'tcg,thread=multi',
             '-cpu',qemu_cpu_model(arch,accelerated),'-m','2048','-smp','2',
             '-display','none','-serial',f'file:{serial}','-monitor',f'unix:{monitor},server=on,wait=off',
             '-drive',f'file={overlay},format=qcow2,if=none,id=guestdisk','-drive',f'file={seed},format=raw,if=virtio',
             '-netdev',f'user,id=net0,hostfwd=tcp:127.0.0.1:{port}-:22',
             '-device','virtio-serial-pci','-chardev',f'socket,path={sock},server=on,wait=off,id=qga',
             '-device','virtserialport,chardev=qga,name=org.qemu.guest_agent.0']
    command += qemu_entropy_devices()
    for bus in range(1,6):
        command+=['-device',f'pcie-root-port,id=hosted-port{bus},chassis={bus},bus=pcie.0,addr={bus+15:#x}']
    command+=qemu_network_device()
    log=(folder/'qemu.log').open('wb');process=None;mode='UEFI';storage_mode='virtio';retry_reason=None;transport='QGA';ssh_password=None
    repository=os.environ.get('GITHUB_REPOSITORY','')
    legacy_password='oneclickvirt' if repository.endswith('/pve_kvm_images') else 'password' if repository.endswith('/kvm_images') else None
    def stop():
        if process is not None:
            process.terminate()
            try:process.wait(timeout=30)
            except subprocess.TimeoutExpired:process.kill();process.wait()
    def start(bios=False,storage="virtio"):
        nonlocal process,mode,storage_mode
        for path in [serial,sock,monitor]:path.unlink(missing_ok=True)
        mode='BIOS' if bios else 'UEFI'
        storage_mode=storage
        devices=['-device','virtio-blk-pci,drive=guestdisk,bootindex=1']
        if storage=='scsi':devices=['-device','virtio-scsi-pci,id=guest-scsi','-device','scsi-hd,drive=guestdisk,bus=guest-scsi.0,bootindex=1']
        if storage=='sata':devices=['-device','ide-hd,drive=guestdisk,bus=ide.0,bootindex=1']
        process=subprocess.Popen([command[0]]+devices+command[1:]+([] if bios else firmware(arch,folder)),
                                 stdout=log,stderr=log,env=isolated_environment())
    initial_deadline=None
    readiness_budget=1500 if not accelerated else 600
    def ready(previous=None, allow_bios=False):
        nonlocal transport,ssh_password,retry_reason
        # Compatibility attempts share one boot budget. Reboot receives its
        # own bounded budget, rather than resetting time for every fallback.
        deadline=initial_deadline if previous is None else time.monotonic()+readiness_budget
        last_error='guest execution unavailable';agent_disabled=False
        ssh_errors={}
        began=time.monotonic()
        reboot_retried=False
        serial_size=-1;serial_changed=began
        while time.monotonic()<deadline:
            if process.poll() is not None: raise RuntimeError('QEMU terminated before guest readiness')
            if not agent_disabled:
                try:
                    boot=qga_check(sock)
                    if boot and boot!=previous:transport='QGA';return boot
                except (OSError,RuntimeError,TimeoutError,ValueError) as error:
                    last_error=str(error)[-1500:]
                    agent_disabled='guest-exec' in last_error and ('disabled' in last_error or 'not found' in last_error)
            for password in [None]+([consumer_password] if consumer_password else [])+([legacy_password] if legacy_password else []):
                try:
                    boot=ssh_command(port,key,CHECK,password)
                    if boot and boot!=previous:transport='SSH';ssh_password=password;return boot
                    if boot and boot == previous:
                        ssh_errors.clear()
                        last_error = 'Guest is reachable but kernel boot ID has not changed'
                        if retry_unchanged_boot(previous, boot, time.monotonic()-began, reboot_retried):
                            reboot_retried = True
                            print(last_error + '; requesting one graceful SSH reboot', flush=True)
                            request_ssh_reboot(port, key, password)
                        # Authentication succeeded. Password fallbacks would
                        # obscure the real diagnostic with permission errors.
                        break
                except subprocess.CalledProcessError as error:
                    label='key' if password is None else 'consumer password' if password==consumer_password else 'legacy password'
                    details='\n'.join(part for part in (error.stdout,error.stderr) if part)
                    ssh_errors[label]=f'exit={error.returncode}: '+details[-1500:]
                    last_error=ssh_errors[label]
                except (subprocess.SubprocessError,OSError) as error:last_error=type(error).__name__
            # A confirmed firmware shell has no guest kernel. Retry once with
            # SeaBIOS on AMD64; keep the same guest assertions and overlay.
            if time.monotonic()-began>45 and serial.exists():
                size=serial.stat().st_size
                if size!=serial_size:
                    serial_size=size;serial_changed=time.monotonic()
                console=serial.read_text(errors='replace')
                # OVMF versions format the shell banner differently. Treat
                # both the banner and its prompt/startup script as proof that
                # firmware did not find a bootable loader.
                firmware_shell = ('UEFI Interactive Shell' in console or
                                  '\nShell>' in console or '\nShell> ' in console or
                                  'startup.nsh' in console and 'Press ' in console)
                stalled_loader=firmware_without_kernel(console) and time.monotonic()-serial_changed>=90
                if allow_bios and arch=='amd64' and mode=='UEFI' and (firmware_shell or stalled_loader):
                    retry_reason='bios'
                    print('UEFI did not reach a guest kernel; retrying the image with SeaBIOS within the same boot budget')
                    return None
                if guest_root_storage_failure(console):
                    if allow_bios and storage_mode=='virtio':retry_reason='scsi';return None
                    if allow_bios and arch=='amd64' and storage_mode=='scsi':retry_reason='sata';return None
                    print(console[-12000:])
                    raise RuntimeError('guest kernel cannot mount its root filesystem with compatible storage controllers')
            time.sleep(5)
        if serial.exists():
            console=serial.read_text(errors='replace');print(console if len(console)<=131072 else console[:8192]+'\n...\n'+console[-122880:])
        qemu_host_diagnostics(monitor)
        print((folder/'qemu.log').read_text(errors='replace')[-3000:])
        print('Last guest readiness error: '+last_error)
        for label,details in ssh_errors.items():
            print('Last SSH '+label+' check: '+details)
        raise RuntimeError('software or hardware VM readiness budget exhausted')
    accepted=False
    try:
        initial_deadline=time.monotonic()+readiness_budget
        start();boot=ready(allow_bios=True)
        for _ in range(3):
            if boot is not None:break
            next_bios=mode=='BIOS' or retry_reason=='bios'
            next_storage=storage_mode if retry_reason=='bios' else retry_reason
            print('Retrying compatible VM boot: '+('BIOS' if next_bios else 'UEFI')+' '+next_storage)
            stop();start(bios=next_bios,storage=next_storage);boot=ready(allow_bios=True)
        if boot is None:raise RuntimeError('VM compatibility retry budget exhausted')
        if transport=='SSH':
            request_ssh_reboot(port, key, ssh_password)
        else:
            qga_command(sock,'guest-shutdown',{'mode':'reboot'},expect_response=False)
        time.sleep(15);ready(boot)
        accepted=True
        print('Runtime validation: QEMU '+('KVM' if accelerated else 'TCG')+' '+mode+' '+storage_mode+' '+transport+' guest execution, SSH listener, network and reboot passed')
    finally:
        stop()
        log.close()
        if not accepted:qemu_guest_diagnostics(overlay, accelerated)


def unpack(path, folder, runtime):
    if path.name.endswith('.qcow2'): return None,path
    if path.name.endswith('.zip'):
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() is not None:raise ValueError('corrupt image ZIP')
            expected=('lxd.tar.xz' if runtime=='lxd' else 'incus.tar.xz')
            paths={}
            for name in (expected,'rootfs.squashfs','disk.qcow2'):
                matches=[i for i in archive.infolist() if Path(i.filename).name==name and not i.is_dir()]
                if len(matches)>1:raise ValueError('ambiguous image member')
                if not matches:continue
                if not 0<matches[0].file_size<=2*1024**3:raise ValueError('invalid image member size')
                target=folder/name
                with archive.open(matches[0]) as src,target.open('wb') as dst:shutil.copyfileobj(src,dst,1024**2)
                paths[name]=target
        if expected not in paths or not ({'rootfs.squashfs','disk.qcow2'}&paths.keys()):raise ValueError('incomplete image pair')
        return paths[expected],paths.get('disk.qcow2',paths.get('rootfs.squashfs'))
    if not path.name.endswith(('.tar.xz','.tar.zst')):raise ValueError('unknown image format')
    arch='aarch64' if os.uname().machine=='aarch64' else 'x86_64'
    metadata=folder/'metadata.tar.xz'
    value=f'architecture: {arch}\ncreation_date: {int(time.time())}\nproperties:\n  description: Hosted validation of public LXC rootfs\n'
    templates={}
    if '_cloud.' in path.name:
        # Raw LXC/PVE rootfs has no Incus cloud-init template manifest. Supply
        # the NoCloud instance/network data a real consumer must provision.
        templates={'/etc/cloud/cloud.cfg.d/90-hosted-datasource.cfg':('datasource.tpl','datasource_list: [NoCloud]\n'),
                   '/var/lib/cloud/seed/nocloud-net/meta-data':('meta-data.tpl','instance-id: hosted-'+uuid.uuid4().hex+'\nlocal-hostname: image-test\n'),
                   '/var/lib/cloud/seed/nocloud-net/user-data':('user-data.tpl','#cloud-config\nssh_pwauth: true\ndisable_root: false\n'),
                   '/var/lib/cloud/seed/nocloud-net/network-config':('network-config.tpl','version: 2\nethernets:\n  eth0:\n    dhcp4: true\n    nameservers:\n      addresses: [{{ config_get("user.hosted_dns", "") }}]\n')}
    elif path.name.endswith('.tar.zst') or os.environ.get('GITHUB_REPOSITORY')=='oneclickvirt/pve_lxc_images':
        # Proxmox templates intentionally contain static placeholder network
        # data. Proxmox replaces it when creating a guest. Apply the equivalent
        # DHCP provisioning on this disposable Incus test host.
        templates={'/etc/network/interfaces':('interfaces.tpl','auto lo\niface lo inet loopback\nauto eth0\niface eth0 inet dhcp\n'),
                   '/etc/sysconfig/network-scripts/ifcfg-eth0':('ifcfg.tpl','DEVICE=eth0\nBOOTPROTO=dhcp\nONBOOT=yes\nTYPE=Ethernet\n'),
                   '/etc/systemd/network/10-hosted-eth0.network':('network.tpl','[Match]\nName=eth0\n[Network]\nDHCP=yes\n')}
        print('Provisioning legacy Proxmox template network for the disposable test guest')
    # Raw LXC/PVE archives require consumer-provided DNS, just as pct create
    # supplies nameserver settings. Use the disposable bridge DNS, never the
    # host's loopback stub resolver, and retain this provisioning after restart.
    templates['/etc/resolv.conf']=('resolv.conf.tpl','nameserver {{ config_get("user.hosted_dns", "") }}\n')
    value+='templates:\n'
    for target,(name,content) in templates.items():
        value+=f'  {target}:\n    when: [create]\n    template: {name}\n'
    value=value.encode()
    with tarfile.open(metadata,'w:xz') as archive:
        info=tarfile.TarInfo('metadata.yaml');info.size=len(value);archive.addfile(info,io.BytesIO(value))
        for name,content in templates.values():
            data=content.encode();info=tarfile.TarInfo('templates/'+name);info.size=len(data);archive.addfile(info,io.BytesIO(data))
    return metadata,path


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--file',type=Path,required=True)
    parser.add_argument('--runtime',choices=['incus','lxd','qemu'],default='incus')
    parser.add_argument('--accel', choices=['auto', 'kvm', 'tcg'], default='auto')
    args=parser.parse_args()
    if args.accel != 'auto' and args.runtime != 'qemu':
        parser.error('--accel requires --runtime qemu')
    if os.environ.get('RUNNER_ENVIRONMENT')!='github-hosted':raise RuntimeError('disposable hosted runner required')
    with tempfile.TemporaryDirectory(prefix='hosted-image-',dir=os.environ.get('RUNNER_TEMP')) as temporary:
        folder=Path(temporary);metadata,rootfs=unpack(args.file,folder,args.runtime)
        vm=rootfs.name.endswith('.qcow2')
        if args.runtime=='qemu' or (vm and not kvm_available()):
            qemu_test(folder,rootfs,args.accel)
        else:
            native_test(folder,metadata,rootfs,vm=vm,cli='/snap/bin/lxc' if args.runtime=='lxd' else 'incus')
    print('IMAGE_TEST_RESULT success=true image='+args.file.name)

if __name__=='__main__':main()
