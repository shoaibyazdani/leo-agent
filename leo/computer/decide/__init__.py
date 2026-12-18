"""Bounded, typed judgments for the computer operator.

A decision backend answers short questions the planner cannot answer from the
command alone: is this action irreversible, is the step done, is the plan
stale, is this speech addressed to the agent.

* :class:`leo.computer.decide.base.Decider` is the contract.
* :mod:`leo.computer.decide.local` is the offline heuristic; it needs no key
  and no network, and the safety gate falls back to it when a remote backend
  is slow or down.
* :mod:`leo.computer.decide.fake` is scripted, for tests.

Model-backed backends arrive with the model integration: they are ordinary LEO
providers behind :class:`leo.contracts.ModelProvider`, not a second SDK stack.
"""

from __future__ import annotations

from .base import Answer, Decider, MalformedDecision, Question

__all__ = ["Answer", "Decider", "MalformedDecision", "Question"]
