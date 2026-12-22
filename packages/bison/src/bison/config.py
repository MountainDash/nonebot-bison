"""Plugin configuration loaded through NoneBot's settings system."""

from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from .storage.backend import SQLiteStorageConfig, StorageConfig

__all__ = ["Config"]


class Config(BaseModel):
    """Host-level configuration for the bison NoneBot plugin."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="ignore")

    bison_storage: StorageConfig = Field(default_factory=SQLiteStorageConfig)
