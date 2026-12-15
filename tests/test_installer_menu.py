from unittest.mock import AsyncMock, patch

import pytest

from truenas_installer.disks import Disk
from truenas_installer.installer_menu import InstallerMenu
from truenas_installer.utils import GiB


def disk(name, size=128 * GiB):
    return Disk(name, size, "Model", "", [], False)


@pytest.mark.asyncio
async def test__free_partitions_text__names():
    get_partitions = AsyncMock(side_effect=lambda device, partitions: {
        4: {"/dev/sda": "/dev/sda4", "/dev/nvme0n1": "/dev/nvme0n1p4"}[device],
    })
    with patch("truenas_installer.installer_menu.get_partitions", get_partitions):
        text = await InstallerMenu(None)._free_partitions_text([disk("sda"), disk("nvme0n1")])

    assert "  sda4\n" in text
    assert "  nvme0n1p4\n" in text
    assert "zpool export" in text
    assert "Storage -> Import Pool" in text


@pytest.mark.asyncio
async def test__free_partitions_text__falls_back_when_partition_not_found():
    get_partitions = AsyncMock(return_value={4: None})
    with patch("truenas_installer.installer_menu.get_partitions", get_partitions):
        text = await InstallerMenu(None)._free_partitions_text([disk("sda")])

    assert "  partition 4 on sda" in text
