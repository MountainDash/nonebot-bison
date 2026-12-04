"""A station selects an opaque resource identity for each newly admitted parcel."""

from collections.abc import Callable

from .parcel import Parcel

__all__ = ["ResourceSelector"]

type ResourceSelector = Callable[[Parcel], str]
