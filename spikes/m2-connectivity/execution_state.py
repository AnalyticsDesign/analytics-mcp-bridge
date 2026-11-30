"""Request-local execution evidence. Never populated from MCP headers/_meta."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

@dataclass
class ExecutionState:
    uncertain: bool = False

_current=ContextVar('ga_execution_state',default=None)

@contextmanager
def track_execution():
    state=ExecutionState();marker=_current.set(state)
    try:yield state
    finally:_current.reset(marker)

def mark_uncertain():
    state=_current.get()
    if state is not None:state.uncertain=True
