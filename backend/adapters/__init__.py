"""Chain adapter package.

Importing this package registers every adapter (Solana + stubs) into the
registry defined in :mod:`adapters.base`. Import the submodules for their
``@register`` side effects, then re-export the registry helpers.
"""
from adapters.base import (  # noqa: F401
    ChainAdapter,
    StubAdapter,
    get_adapter,
    known_chains,
    register,
    supported_chains,
)

# Side-effect imports: each module's @register call populates the registry.
from adapters import solana  # noqa: F401,E402
from adapters import evm  # noqa: F401,E402
from adapters import tron  # noqa: F401,E402
from adapters import ton  # noqa: F401,E402
from adapters import hyperliquid  # noqa: F401,E402

__all__ = [
    "ChainAdapter",
    "StubAdapter",
    "get_adapter",
    "known_chains",
    "register",
    "supported_chains",
]
