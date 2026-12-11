"""hardware-nvidia profile — NVIDIA driver stack (applied when an NVIDIA GPU is detected).

Fedora path: akmod-nvidia + RPM Fusion (NvidiaAkmod, Cuda, LibvaNvidiaDriver,
             NvidiaContainerToolkit, SecurebootMok, NvidiaResignService).
Ubuntu path: NvidiaDriverUbuntu (keeps an installed driver, adding its matching
             nvidia-utils; ubuntu-drivers autoinstall only when none is installed) and
             NvidiaContainerToolkit from NVIDIA's own apt repository.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

from devboost.core import log
from devboost.core.errors import InstallError, UnsupportedOS
from devboost.core.osinfo import OsMap
from devboost.core.registry import register
from devboost.exec.primitives import pkg, systemd
from devboost.model import AptRepo, Ctx, Module
from devboost.modules.base import Rpmfusion
from devboost.modules.docker import Docker


@register
class NvidiaAkmod(Module):
    name = "nvidia-akmod"
    category = "hardware-nvidia"
    description = "akmod-nvidia driver (RPM Fusion, Fedora-only)."
    requires = (Rpmfusion,)
    profiles = ("hardware-nvidia",)
    families: ClassVar[tuple[str, ...]] = ("fedora",)

    def verify(self, ctx: Ctx) -> bool:
        if ctx.os.family != "fedora":
            return False
        return ctx.ex.run(["rpm", "-q", "akmod-nvidia"]).ok

    def install(self, ctx: Ctx) -> None:
        if ctx.os.family != "fedora":
            raise UnsupportedOS(
                f"nvidia-akmod uses akmod/RPM Fusion (Fedora-only); detected {ctx.os.distro!r}"
            )
        pkg.install(ctx, "akmod-nvidia", "xorg-x11-drv-nvidia-cuda")


@register
class Cuda(Module):
    name = "cuda"
    category = "hardware-nvidia"
    description = "CUDA toolkit (Fedora-only via RPM Fusion)."
    requires = (NvidiaAkmod,)
    profiles = ("hardware-nvidia",)
    families: ClassVar[tuple[str, ...]] = ("fedora",)

    def verify(self, ctx: Ctx) -> bool:
        if ctx.os.family != "fedora":
            return False
        return ctx.ex.run(["rpm", "-q", "xorg-x11-drv-nvidia-cuda"]).ok

    def install(self, ctx: Ctx) -> None:
        if ctx.os.family != "fedora":
            raise UnsupportedOS(
                f"cuda (RPM Fusion variant) is Fedora-only; detected {ctx.os.distro!r}"
            )
        pkg.install(ctx, "xorg-x11-drv-nvidia-cuda")


@register
class LibvaNvidiaDriver(Module):
    name = "libva-nvidia-driver"
    category = "hardware-nvidia"
    description = "VA-API bridge for NVIDIA (Fedora-only via RPM Fusion)."
    requires = (NvidiaAkmod,)
    profiles = ("hardware-nvidia",)
    families: ClassVar[tuple[str, ...]] = ("fedora",)

    def verify(self, ctx: Ctx) -> bool:
        if ctx.os.family != "fedora":
            return False
        return ctx.ex.run(["rpm", "-q", "libva-nvidia-driver"]).ok

    def install(self, ctx: Ctx) -> None:
        if ctx.os.family != "fedora":
            raise UnsupportedOS(
                f"libva-nvidia-driver (RPM Fusion) is Fedora-only; detected {ctx.os.distro!r}"
            )
        pkg.install(ctx, "libva-nvidia-driver")


@register
class SecurebootMok(Module):
    name = "secureboot-mok"
    category = "hardware-nvidia"
    description = "Enroll a MOK so the signed NVIDIA modules load under Secure Boot (Fedora-only)."
    requires = (NvidiaAkmod,)
    profiles = ("hardware-nvidia",)
    families: ClassVar[tuple[str, ...]] = ("fedora",)

    def _key(self) -> Path:
        return Path("/etc/pki/akmods/certs/public_key.der")

    def verify(self, ctx: Ctx) -> bool:
        # Already enrolled when mokutil reports the akmods key in the enrolled list.
        return "akmods" in ctx.ex.run(["mokutil", "--list-enrolled"]).stdout.lower()

    def install(self, ctx: Ctx) -> None:
        if ctx.os.family != "fedora":
            raise UnsupportedOS(
                f"secureboot-mok uses akmods PKI paths (Fedora-only); detected {ctx.os.distro!r}"
            )
        if not self._key().exists():
            log.warn("secureboot-mok: akmods signing key absent yet — re-run after akmod build")
            return
        # Enrollment is interactive at next boot (one-time MOK screen); import is non-blocking.
        ctx.ex.run(["mokutil", "--import", str(self._key())], sudo=True)


@register
class NvidiaResignService(Module):
    name = "nvidia-resign-service"
    category = "hardware-nvidia"
    description = "Re-sign NVIDIA modules after a kernel/akmod rebuild (Fedora-only)."
    requires = (SecurebootMok,)
    profiles = ("hardware-nvidia",)
    families: ClassVar[tuple[str, ...]] = ("fedora",)

    def _unit(self) -> Path:
        d = os.environ.get("DEVBOOST_SYSTEMD_SYSTEM_DIR", "/etc/systemd/system")
        return Path(d) / "nvidia-resign.service"

    def verify(self, ctx: Ctx) -> bool:
        return self._unit().exists()

    def install(self, ctx: Ctx) -> None:
        if ctx.os.family != "fedora":
            raise UnsupportedOS(
                f"nvidia-resign-service uses akmods (Fedora-only); detected {ctx.os.distro!r}"
            )
        unit = (
            "[Unit]\nDescription=devboost NVIDIA module re-sign\nAfter=akmods.service\n\n"
            "[Service]\nType=oneshot\nExecStart=/usr/sbin/akmods --force\n\n"
            "[Install]\nWantedBy=multi-user.target\n"
        )
        path = self._unit()
        if os.access(path.parent, os.W_OK):
            path.write_text(unit, encoding="utf-8")
        else:
            ctx.ex.run(["tee", str(path)], sudo=True, stdin=unit)
        systemd.enable_system_unit(ctx, "nvidia-resign.service")


#: The utils package of the driver branch a ``libnvidia-compute-<branch>`` belongs to.
_COMPUTE_PREFIX = "libnvidia-compute-"


def _installed_driver_branches(ctx: Ctx) -> dict[str, str]:
    """{branch: package version} of every Ubuntu NVIDIA driver installed, e.g.
    ``{"595-server": "595.112.07-0ubuntu1"}``. Every driver flavour (desktop, server,
    headless, open) depends on its branch's ``libnvidia-compute-<branch>``."""
    res = ctx.ex.run(["dpkg-query", "-W", "-f=${Package} ${Version}\\n", f"{_COMPUTE_PREFIX}*"])
    found: dict[str, str] = {}
    for line in res.stdout.splitlines() if res.ok else ():
        name, _, version = line.strip().partition(" ")
        if name.startswith(_COMPUTE_PREFIX) and version:
            found[name[len(_COMPUTE_PREFIX):]] = version
    return found


def _loaded_driver_version(ctx: Ctx) -> str:
    """The version of the NVIDIA kernel module now loaded, or '' when none is."""
    res = ctx.ex.run(["cat", "/proc/driver/nvidia/version"])
    if not res.ok:
        return ""
    for word in res.stdout.split():
        if word[:1].isdigit() and word.count(".") >= 1:
            return word
    return ""


@register
class NvidiaDriverUbuntu(Module):
    """Ubuntu NVIDIA driver.

    A driver that is already installed (the Ubuntu installer adds one when it sees the
    GPU) is kept, and only the ``nvidia-utils-<branch>`` of that same branch is added for
    ``nvidia-smi``: running ``ubuntu-drivers autoinstall`` there would add a second,
    different branch beside the working one. Autoinstall runs only when no driver is
    installed. Ubuntu's prebuilt driver modules are signed by Canonical, so they load
    under Secure Boot with no MOK step.
    """

    name = "nvidia-driver-ubuntu"
    category = "hardware-nvidia"
    description = "NVIDIA driver + nvidia-smi: keeps an installed driver, else ubuntu-drivers."
    profiles = ("hardware-nvidia",)
    families: ClassVar[tuple[str, ...]] = ("debian",)

    def verify(self, ctx: Ctx) -> bool:
        # nvidia-smi present AND able to talk to a loaded driver.
        return ctx.ex.which("nvidia-smi") and ctx.ex.run(["nvidia-smi", "-L"]).ok

    def install(self, ctx: Ctx) -> None:
        if ctx.os.family != "debian":
            raise UnsupportedOS(
                "nvidia-driver-ubuntu uses ubuntu-drivers (Ubuntu/Debian-only);"
                f" detected {ctx.os.distro!r}"
            )
        branches = _installed_driver_branches(ctx)
        if not branches:
            pkg.install(ctx, "ubuntu-drivers-common")
            ctx.ex.run(["ubuntu-drivers", "autoinstall"], sudo=True)
            return
        if len(branches) == 1:
            branch = next(iter(branches))
        else:
            loaded = _loaded_driver_version(ctx)
            matching = [b for b, v in branches.items() if loaded and v.startswith(loaded)]
            if len(matching) != 1:
                raise InstallError(
                    self.name,
                    f"choose one NVIDIA driver branch: {', '.join(sorted(branches))} are "
                    "installed and none is loaded — remove the unused ones, reboot, re-run",
                    1,
                )
            branch = matching[0]
        log.info(f"nvidia-driver-ubuntu: keeping installed driver {branch}; adding its utils")
        pkg.install(ctx, f"nvidia-utils-{branch}")


#: NVIDIA's stable apt repository, as its install guide writes it
#: (https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list),
#: with the keyring named in signed-by. apt itself substitutes ``$(ARCH)``.
NVIDIA_CONTAINER_REPO = AptRepo(
    list_line=(
        "deb [signed-by=/etc/apt/keyrings/nvidia-github-io.gpg] "
        "https://nvidia.github.io/libnvidia-container/stable/deb/$(ARCH) /"
    ),
    key_url="https://nvidia.github.io/libnvidia-container/gpgkey",
)


@register
class NvidiaContainerToolkit(Module):
    name = "nvidia-container-toolkit"
    category = "hardware-nvidia"
    description = "GPU access for Docker containers (nvidia-ctk)."
    # Each family's driver: the planner drops the other family's one.
    requires = (Docker, NvidiaAkmod, NvidiaDriverUbuntu)
    profiles = ("hardware-nvidia",)
    families: ClassVar[tuple[str, ...]] = ("fedora", "debian")

    def verify(self, ctx: Ctx) -> bool:
        return ctx.ex.which("nvidia-ctk")

    def install(self, ctx: Ctx) -> None:
        if ctx.os.family not in ("fedora", "debian"):
            raise UnsupportedOS(
                "nvidia-container-toolkit supports Fedora and Ubuntu/Debian;"
                f" detected {ctx.os.distro!r}"
            )
        if ctx.os.family == "debian":
            pkg.install(ctx, "nvidia-container-toolkit", source=OsMap(debian=NVIDIA_CONTAINER_REPO))
        else:
            pkg.install(ctx, "nvidia-container-toolkit")
        ctx.ex.run(["nvidia-ctk", "runtime", "configure", "--runtime=docker"], sudo=True)
        # Docker reads the runtime it was just given only when it starts again.
        ctx.ex.run(["systemctl", "restart", "docker"], sudo=True)
