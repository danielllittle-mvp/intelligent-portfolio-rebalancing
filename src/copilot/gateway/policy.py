"""Policy-aware routing: decide where a payload may go before any provider call."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class DataClass(str, Enum):
    HOLDINGS = "holdings"            # positions, par amounts, client identifiers
    DERIVED = "derived_metrics"      # approved aggregates only (duration, tracking error)
    MANDATE_TEXT = "mandate_text"    # policy language with no client data


class Route(str, Enum):
    LOCAL = "local"                  # self-hosted open-weights model inside the VPC
    EXTERNAL = "external"            # Amazon Bedrock


ALLOWED: dict[DataClass, tuple[Route, ...]] = {
    DataClass.HOLDINGS: (Route.LOCAL,),
    DataClass.DERIVED: (Route.LOCAL, Route.EXTERNAL),
    DataClass.MANDATE_TEXT: (Route.LOCAL, Route.EXTERNAL),
}


@dataclass(frozen=True)
class Decision:
    allowed: bool
    route: Route | None
    reason: str


def decide(data_class: DataClass, attempt: int) -> Decision:
    """attempt 0 = first try; attempt 1 = fallback after a local failure."""
    routes = ALLOWED[data_class]
    if attempt < len(routes):
        return Decision(True, routes[attempt], f"{data_class.value}: route {routes[attempt].value} permitted")
    return Decision(False, None,
                    f"{data_class.value}: external processing is not permitted; please rephrase the request")
