"""Instance-owned dependency registration, validation and execution."""

from ._di.binding import BindingBackend, ExactKeyBindingBackend
from ._di.dispatcher import DependencyDispatcher, PreparedStation
from ._di.errors import (
    DependencyValidationError,
    DIError,
    DispatcherFrozenError,
    DispatcherNotFrozenError,
    DuplicateProviderError,
    ResolutionError,
    SignatureError,
)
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
    "ParameterSpec",
    "PreparedStation",
    "ProviderSpec",
    "RegistrySnapshot",
    "ResolutionError",
    "SignatureError",
    "StrictGraphValidationBackend",
    "ValidationBackend",
    "ValidationIssue",
    "ValidationReport",
]
