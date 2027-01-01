"""Application container: settings, DB, plugin registry, vault, worker id."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings, get_settings
from .db import create_db_engine, create_session_factory
from .plugins.base import PluginRegistry, build_registry
from .security import CredentialVault


@dataclass
class AppContainer:
    settings: Settings
    registry: PluginRegistry = field(init=False)
    _engine: Engine | None = field(default=None, init=False)
    _session_factory: sessionmaker[Session] | None = field(default=None, init=False)
    _vault: CredentialVault | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.registry = build_registry(self.settings)

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            self._engine = create_db_engine(self.settings)
        return self._engine

    @property
    def session_factory(self) -> sessionmaker[Session]:
        if self._session_factory is None:
            self._session_factory = create_session_factory(self.engine)
        return self._session_factory

    @property
    def vault(self) -> CredentialVault:
        if self._vault is None:
            self._vault = CredentialVault(self.settings)
        return self._vault

    def dispose(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
            self._session_factory = None


def default_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def build_container(settings: Settings | None = None) -> AppContainer:
    return AppContainer(settings=settings or get_settings())
