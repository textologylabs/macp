"""Shared MACP adapter runtime. Provider integrations enter through trusted composition."""

from .discovery import AdapterManifest, Discovery, discover, inspect_manifest
from .runtime import (
    AdapterDenied,
    AdapterRuntime,
    Binding,
    CapabilityChallenge,
    CapabilityEvidence,
    Challenge,
    HostAttestation,
    HostIdentity,
    HostVerifier,
    Lease,
    LeaseRotation,
    Scope,
    SpoolReceipt,
    Wake,
)
from .steering import ManagedBrief, ReloadChallenge, SteeringManager, SteeringPreview

__all__ = [
    "AdapterDenied",
    "AdapterManifest",
    "AdapterRuntime",
    "Binding",
    "CapabilityChallenge",
    "CapabilityEvidence",
    "Challenge",
    "Discovery",
    "HostAttestation",
    "HostIdentity",
    "HostVerifier",
    "Lease",
    "LeaseRotation",
    "ManagedBrief",
    "ReloadChallenge",
    "Scope",
    "SpoolReceipt",
    "SteeringManager",
    "SteeringPreview",
    "Wake",
    "discover",
    "inspect_manifest",
]
