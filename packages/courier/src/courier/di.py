"""Instance-owned dependency registration, validation and execution."""

from ._di.binding import BindingBackend, ExactKeyBindingBackend
from ._di.dispatcher import BoundCall, DependencyDispatcher, PreparedCall
from ._di.errors import (
    DependencyValidationError,
    DIError,
    DispatcherFrozenError,
    DispatcherNotFrozenError,
    DuplicateProviderError,
    ResolutionError,
    SignatureError,
)
from ._di.inputs import FromMetadata, FromPayload, MetaKey, MissingCurrentParcelError, ParcelInputError
from ._di.model import (
    Binding,
    BindingPlan,
    DependencyKey,
    Depends,
    ExactBinding,
    ExactProviderSpec,
    ParameterSpec,
    ProviderSpec,
    RegistrySnapshot,
    ValidationIssue,
    ValidationReport,
)
from ._di.validation import StrictGraphValidationBackend, ValidationBackend

__all__ = [
    "Binding",
    "BindingBackend",
    "BindingPlan",
    "BoundCall",
    "DIError",
    "DependencyDispatcher",
    "DependencyKey",
    "DependencyValidationError",
    "Depends",
    "DispatcherFrozenError",
    "DispatcherNotFrozenError",
    "DuplicateProviderError",
    "ExactBinding",
    "ExactKeyBindingBackend",
    "ExactProviderSpec",
    "FromMetadata",
    "FromPayload",
    "MetaKey",
    "MissingCurrentParcelError",
    "ParameterSpec",
    "ParcelInputError",
    "PreparedCall",
    "ProviderSpec",
    "RegistrySnapshot",
    "ResolutionError",
    "SignatureError",
    "StrictGraphValidationBackend",
    "ValidationBackend",
    "ValidationIssue",
    "ValidationReport",
]
