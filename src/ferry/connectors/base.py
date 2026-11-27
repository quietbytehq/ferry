from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from ..models import VMSpec


@dataclass
class StoragePool:
    name: str
    total_bytes: int
    free_bytes: int
    kind: str = ""          # "vmfs", "nfs", "lvmthin", "dir", "zfspool", "volume"...
    shared: bool = False


class Connector(ABC):
    platform: str = ""

    @abstractmethod
    def list_vms(self) -> list[VMSpec]: ...

    @abstractmethod
    def get_vm(self, name: str) -> VMSpec: ...

    @abstractmethod
    def storage(self) -> list[StoragePool]: ...

    def close(self) -> None:  # pragma: no cover - optional
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
