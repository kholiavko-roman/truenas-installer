import asyncio
import json
import math
import os
import subprocess
import tempfile
from typing import Callable

from .disks import Disk, MIN_DISK_SIZE
from .exception import InstallError
from .lock import installation_lock
from .utils import GiB, get_partitions, run

__all__ = ["FREE_PARTITION_NUMBER", "InstallError", "install", "MIN_BOOT_POOL_SIZE_GIB", "validate_boot_pool_size"]

BOOT_POOL = "boot-pool"
# Smallest boot pool we allow when its size is limited: the same as the smallest disk we allow installing to
MIN_BOOT_POOL_SIZE_GIB = math.ceil(MIN_DISK_SIZE / GiB)
# Space taken by the BIOS boot and EFI partitions, GPT structures and partition alignment (rounded up)
RESERVED_PARTITIONS_SIZE = 600 * 1024 ** 2
# Smallest partition we are willing to leave after the limited-size boot pool
MIN_FREE_PARTITION_SIZE = GiB
# Partition that holds the space left after the limited-size boot pool
FREE_PARTITION_NUMBER = 4


def validate_boot_pool_size(disks: list[Disk], boot_pool_size_gib: int | None) -> str | None:
    """
    Returns an error message if the boot pool of `boot_pool_size_gib` GiB can't be created on every one of `disks`
    with some space left for the additional partition. `None` means that the boot pool takes the whole disk.
    """
    if boot_pool_size_gib is None:
        return None

    if boot_pool_size_gib < MIN_BOOT_POOL_SIZE_GIB:
        return f"Boot pool size must be at least {MIN_BOOT_POOL_SIZE_GIB} GiB."

    required = RESERVED_PARTITIONS_SIZE + boot_pool_size_gib * GiB + MIN_FREE_PARTITION_SIZE
    for disk in disks:
        if disk.size < required:
            max_size = (disk.size - RESERVED_PARTITIONS_SIZE - MIN_FREE_PARTITION_SIZE) // GiB
            return (
                f"Boot pool size of {boot_pool_size_gib} GiB does not leave any free space on {disk.name}. "
                f"Maximum boot pool size for this disk is {max_size} GiB."
            )

    return None


async def install(destination_disks: list[Disk], wipe_disks: list[Disk], set_pmbr: bool, authentication: dict | None,
                  post_install: dict | None, sql: str | None, callback: Callable,
                  boot_pool_size_gib: int | None = None):
    """
    `boot_pool_size_gib`: if set, the boot pool partition (3) is limited to this many GiB and the remaining space on
        each destination disk is left as an unformatted partition (4). If `None`, the boot pool takes the whole disk.
    """
    if (error := validate_boot_pool_size(destination_disks, boot_pool_size_gib)) is not None:
        raise InstallError(error)

    with installation_lock:
        try:
            if not os.path.exists("/etc/hostid"):
                await run(["zgenhostid"])

            for disk in destination_disks:
                callback(0, f"Formatting disk {disk.name}")
                await format_disk(disk, set_pmbr, callback, boot_pool_size_gib)

            for disk in wipe_disks:
                callback(0, f"Wiping disk {disk.name}")
                await wipe_disk(disk, callback)

            disk_parts = list()
            part_num = 3
            for disk in destination_disks:
                found = (await get_partitions(disk.device, [part_num]))[part_num]
                if found is None:
                    raise InstallError(f"Failed to find data partition on {disk.name}")
                else:
                    disk_parts.append(found)

            callback(0, "Creating boot pool")
            await create_boot_pool(disk_parts)
            try:
                await run_installer(
                    [disk.name for disk in destination_disks],
                    authentication,
                    post_install,
                    sql,
                    callback,
                )
            finally:
                await run(["zpool", "export", "-f", BOOT_POOL])
        except subprocess.CalledProcessError as e:
            raise InstallError(f"Command {' '.join(e.cmd)} failed:\n{e.stderr.rstrip()}")


async def wipe_disk(disk: Disk, callback: Callable):
    for zfs_member in disk.zfs_members:
        if (result := await run(["zpool", "labelclear", "-f", f"/dev/{zfs_member.name}"],
                                check=False)).returncode != 0:
            callback(0, f"Warning: unable to wipe ZFS label from {zfs_member.name}: {result.stderr.rstrip()}")
        pass

    if (result := await run(["wipefs", "-a", disk.device], check=False)).returncode != 0:
        callback(0, f"Warning: unable to wipe partition table for {disk.name}: {result.stderr.rstrip()}")

    await run(["sgdisk", "-Z", disk.device], check=False)


async def format_disk(disk: Disk, set_pmbr: bool, callback: Callable, boot_pool_size_gib: int | None = None):
    await wipe_disk(disk, callback)

    # Create BIOS boot partition
    await run(["sgdisk", "-a4096", "-n1:0:+1024K", "-t1:EF02", "-A1:set:2", disk.device])

    # Create EFI partition (Even if not used, allows user to switch to UEFI later)
    await run(["sgdisk", "-n2:0:+524288K", "-t2:EF00", disk.device])

    partitions = [1, 2, 3]
    if boot_pool_size_gib is None:
        # Create data partition
        await run(["sgdisk", "-n3:0:0", "-t3:BF01", disk.device])
    else:
        # Create data partition of a limited size
        await run(["sgdisk", f"-n3:0:+{boot_pool_size_gib}G", "-t3:BF01", disk.device])
        # Leave the rest of the disk as a separate partition (not formatted, not used by the boot pool)
        n = FREE_PARTITION_NUMBER
        await run(["sgdisk", f"-n{n}:0:0", f"-t{n}:BF01", disk.device])
        partitions.append(n)

    # Bad hardware is bad, but we've seen a few users
    # state that by the time we run `parted` command
    # down below OR the caller of this function tries
    # to do something with the partition(s), they won't
    # be present. This is almost _exclusively_ related
    # to bad hardware, but we will wait up to 30 seconds
    # for the partitions to show up in sysfs.
    disk_parts = await get_partitions(disk.device, partitions, tries=30)
    for partnum, part_device in disk_parts.items():
        if part_device is None:
            raise InstallError(f"Failed to find partition number {partnum} on {disk.name}")

    if set_pmbr:
        await run(["parted", "-s", disk.device, "disk_set", "pmbr_boot", "on"], check=False)


async def create_boot_pool(devices):
    await run(
        [
            "zpool", "create", "-f",
            "-o", "ashift=12",
            "-o", "cachefile=none",
            "-o", "compatibility=grub2",
            "-O", "acltype=off",
            "-O", "canmount=off",
            "-O", "compression=on",
            "-O", "devices=off",
            "-O", "mountpoint=none",
            "-O", "normalization=formD",
            "-O", "relatime=on",
            "-O", "xattr=sa",
            BOOT_POOL,
        ] +
        (["mirror"] if len(devices) > 1 else []) +
        devices
    )
    await run(["zfs", "create", "-o", "canmount=off", f"{BOOT_POOL}/ROOT"])
    await run(["zfs", "create", "-o", "canmount=off", "-o", "mountpoint=legacy", f"{BOOT_POOL}/grub"])


async def run_installer(disks, authentication, post_install, sql, callback):
    with tempfile.TemporaryDirectory() as src:
        await run(["mount", "/cdrom/TrueNAS.update", src, "-t", "squashfs", "-o", "loop"])
        try:
            params = {
                "authentication_method": authentication,
                "disks": disks,
                "json": True,
                "pool_name": BOOT_POOL,
                "post_install": post_install,
                "sql": sql,
                "src": src,
            }
            process = await asyncio.create_subprocess_exec(
                "python3", "-m", "truenas_install",
                cwd=src,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            process.stdin.write(json.dumps(params).encode("utf-8"))
            process.stdin.close()
            error = None
            stderr = ""
            while True:
                line = await process.stdout.readline()
                if not line:
                    break

                line = line.decode("utf-8", "ignore")

                try:
                    data = json.loads(line)
                except ValueError:
                    stderr += line
                else:
                    if "progress" in data and "message" in data:
                        callback(data["progress"], data["message"])
                    elif "error" in data:
                        error = data["error"]
                    else:
                        raise ValueError(f"Invalid truenas_install JSON: {data!r}")
            await process.wait()

            if error is not None:
                result = error
            else:
                result = stderr

            if process.returncode != 0:
                raise InstallError(result or f"Abnormal installer process termination with code {process.returncode}")
        finally:
            await run(["umount", "-f", src])
