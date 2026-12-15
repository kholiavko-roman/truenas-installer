import errno
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from truenas_installer.disks import Disk
from truenas_installer.exception import InstallError
from truenas_installer.install import format_disk, install, MIN_BOOT_POOL_SIZE_GIB, validate_boot_pool_size
from truenas_installer.utils import GiB


def disk(name="sda", size=128 * GiB):
    return Disk(name, size, "Model", "", [], False)


async def run_format_disk(*args):
    run = AsyncMock()
    get_partitions = AsyncMock(side_effect=lambda device, partitions, tries: {i: f"{device}{i}" for i in partitions})
    with patch("truenas_installer.install.wipe_disk", AsyncMock()):
        with patch("truenas_installer.install.run", run):
            with patch("truenas_installer.install.get_partitions", get_partitions):
                await format_disk(*args)

    sgdisk = [call.args[0] for call in run.call_args_list if call.args[0][0] == "sgdisk"]
    return sgdisk, get_partitions.call_args.args[1]


@pytest.mark.asyncio
async def test__format_disk__whole_disk():
    sgdisk, partitions = await run_format_disk(disk(), False, Mock())

    assert sgdisk == [
        ["sgdisk", "-a4096", "-n1:0:+1024K", "-t1:EF02", "-A1:set:2", "/dev/sda"],
        ["sgdisk", "-n2:0:+524288K", "-t2:EF00", "/dev/sda"],
        ["sgdisk", "-n3:0:0", "-t3:BF01", "/dev/sda"],
    ]
    assert partitions == [1, 2, 3]


@pytest.mark.asyncio
async def test__format_disk__limited_boot_pool():
    sgdisk, partitions = await run_format_disk(disk(), False, Mock(), 64)

    assert sgdisk == [
        ["sgdisk", "-a4096", "-n1:0:+1024K", "-t1:EF02", "-A1:set:2", "/dev/sda"],
        ["sgdisk", "-n2:0:+524288K", "-t2:EF00", "/dev/sda"],
        ["sgdisk", "-n3:0:+64G", "-t3:BF01", "/dev/sda"],
        ["sgdisk", "-n4:0:0", "-t4:BF01", "/dev/sda"],
    ]
    assert partitions == [1, 2, 3, 4]


@pytest.mark.parametrize("disks,size,valid", [
    ([disk()], None, True),
    ([disk(size=8 * GiB)], None, True),
    ([disk()], 64, True),
    ([disk()], MIN_BOOT_POOL_SIZE_GIB, True),
    ([disk()], MIN_BOOT_POOL_SIZE_GIB - 1, False),
    ([disk()], 128, False),
    ([disk()], 126, True),
    ([disk("sda"), disk("sdb", 64 * GiB)], 64, False),
    ([disk("sda"), disk("sdb", 80 * GiB)], 64, True),
])
def test__validate_boot_pool_size(disks, size, valid):
    assert (validate_boot_pool_size(disks, size) is None) == valid


@pytest.mark.asyncio
async def test__install__invalid_boot_pool_size():
    format_disk_ = AsyncMock()
    with patch("truenas_installer.install.format_disk", format_disk_):
        with pytest.raises(InstallError):
            await install([disk(size=32 * GiB)], [], False, None, None, None, Mock(), 64)

    format_disk_.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [None, 64])
async def test__install__boot_pool_uses_partition_3(size):
    disks = [disk("sda"), disk("sdb")]
    format_disk_ = AsyncMock()
    create_boot_pool = AsyncMock()
    get_partitions = AsyncMock(side_effect=lambda device, partitions: {i: f"{device}{i}" for i in partitions})
    with (
        patch("truenas_installer.install.installation_lock", MagicMock()),
        patch("truenas_installer.install.os.path.exists", Mock(return_value=True)),
        patch("truenas_installer.install.format_disk", format_disk_),
        patch("truenas_installer.install.get_partitions", get_partitions),
        patch("truenas_installer.install.create_boot_pool", create_boot_pool),
        patch("truenas_installer.install.run_installer", AsyncMock()),
        patch("truenas_installer.install.run", AsyncMock()),
    ):
        await install(disks, [], False, None, None, None, Mock(), size)

    assert [call.args[3] for call in format_disk_.call_args_list] == [size, size]
    create_boot_pool.assert_called_once_with(["/dev/sda3", "/dev/sdb3"])


def test__api_install_schema():
    # The API server dependencies are not installed in CI
    jsonschema = pytest.importorskip("jsonschema")
    pytest.importorskip("truenas_installer.server.api.install")
    from truenas_installer.server.method import methods

    schema = methods["install"].schema
    params = {"disks": ["sda"], "set_pmbr": False, "authentication": None}
    jsonschema.validate(params, schema)
    jsonschema.validate({**params, "boot_pool_size_gib": None}, schema)
    jsonschema.validate({**params, "boot_pool_size_gib": 64}, schema)
    for invalid in [MIN_BOOT_POOL_SIZE_GIB - 1, 64.5, "64"]:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**params, "boot_pool_size_gib": invalid}, schema)


@pytest.mark.asyncio
async def test__api_install__invalid_boot_pool_size_is_not_installation_error():
    # The API server dependencies are not installed in CI
    pytest.importorskip("jsonschema")
    api = pytest.importorskip("truenas_installer.server.api.install")
    from truenas_installer.server.error import Error

    server = Mock(installation_error=None, installation_completed=False)
    install_ = AsyncMock()
    with (
        patch.object(api, "list_disks", AsyncMock(return_value=[disk(size=32 * GiB)])),
        patch.object(api, "install_", install_),
    ):
        with pytest.raises(Error) as e:
            await api.install(Mock(server=server), {
                "disks": ["sda"], "set_pmbr": False, "authentication": None, "boot_pool_size_gib": 64,
            })

    assert e.value.code == errno.EINVAL
    install_.assert_not_called()
    assert server.installation_error is None
