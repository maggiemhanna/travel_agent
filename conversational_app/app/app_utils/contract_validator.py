# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

"""Deterministic runtime and evaluation contract validation for ConversationalOutput.

This module is the single source of truth for validating the structured JSON
contract emitted by ``conversational_app`` (shared between live runtime
enforcement and offline GEAP evaluation metrics). It checks:

1. Pydantic schema conformance against :class:`app.schema.ConversationalOutput`.
2. Non-empty natural-language ``agent_response``.
3. Decision-specific invariants for ``filter``, ``filter_smart``,
   ``inspiration``, and ``continue``.
4. Zero hallucinated flight numbers and zero mutated flight fields in
   ``filter_smart`` outputs compared against the canonical session
   ``flights_input``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from pydantic import ValidationError

from app.app_utils.logging import setup_logging
from app.schema import ConversationalOutput, Flight, FlightParams

logger = setup_logging(name=__name__)


@dataclass
class ContractValidationResult:
    """Result of validating a raw conversational agent output dictionary.

    Attributes:
        is_valid: ``True`` when the output satisfies all schema and decision
            invariants; ``False`` otherwise.
        score: Numeric score (``1.0`` when valid, ``0.0`` when invalid) for
            compatibility with deterministic evaluation metrics.
        explanation: Human-readable summary of the validation outcome or the
            first contract violation encountered.
        sanitized_output: Validated dictionary representation of the
            ``ConversationalOutput`` model when ``is_valid`` is ``True``, or
            ``None`` when validation fails.
    """

    is_valid: bool
    score: float
    explanation: str
    sanitized_output: Optional[Dict[str, Any]] = None


def _build_canonical_flights_map(
    flights_input: Optional[Sequence[Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Index canonical session input flights by their ``flight_number``.

    Args:
        flights_input: Optional sequence of ``Flight`` instances or flight
            dictionaries from the session state.

    Returns:
        Mapping from ``flight_number`` string to a list of canonicalized flight
        dictionaries matching that flight number.
    """
    canonical_by_number: Dict[str, List[Dict[str, Any]]] = {}
    if not flights_input:
        return canonical_by_number

    for item in flights_input:
        if isinstance(item, Flight):
            canonical = item.model_dump()
            flight_num = str(item.flight_number)
            canonical_by_number.setdefault(flight_num, []).append(canonical)
        elif isinstance(item, dict) and item.get("flight_number"):
            try:
                canonical = Flight.model_validate(item).model_dump()
            except ValidationError:
                canonical = dict(item)
            canonical_by_number.setdefault(str(item["flight_number"]), []).append(
                canonical
            )
    return canonical_by_number


def validate_conversational_output(
    output_dict: Any,
    flights_input: Optional[Sequence[Any]] = None,
) -> ContractValidationResult:
    """Validate a conversational output payload against schema and contract invariants.

    Args:
        output_dict: Raw parsed JSON dictionary (or object) returned by the
            conversational workflow.
        flights_input: Optional sequence of canonical session input flights
            used to verify that ``filter_smart`` outputs contain no
            hallucinated flight numbers or mutated flight fields.

    Returns:
        :class:`ContractValidationResult` indicating validity, score,
        explanation, and normalized ``sanitized_output`` on success.
    """
    if not isinstance(output_dict, dict):
        return ContractValidationResult(
            is_valid=False,
            score=0.0,
            explanation=(
                f"Expected ConversationalOutput dictionary, got {type(output_dict).__name__}."
            ),
        )

    try:
        parsed = ConversationalOutput.model_validate(output_dict)
    except ValidationError as exc:
        return ContractValidationResult(
            is_valid=False,
            score=0.0,
            explanation=f"ConversationalOutput Pydantic validation failed: {exc}",
        )

    if not parsed.agent_response or not parsed.agent_response.strip():
        return ContractValidationResult(
            is_valid=False,
            score=0.0,
            explanation="agent_response is empty.",
        )

    decision = parsed.agent_decision

    if decision == "filter":
        if parsed.filter_type not in {"direct", "max_price", "max_stops"}:
            return ContractValidationResult(
                is_valid=False,
                score=0.0,
                explanation=(
                    f"Invalid filter_type '{parsed.filter_type}' for agent_decision='filter'. "
                    "Expected one of {'direct', 'max_price', 'max_stops'}."
                ),
            )
        if (
            parsed.filter_value is None
            or isinstance(parsed.filter_value, bool)
            or not isinstance(parsed.filter_value, int)
        ):
            return ContractValidationResult(
                is_valid=False,
                score=0.0,
                explanation=(
                    f"Missing or non-integer filter_value '{parsed.filter_value}' "
                    "for agent_decision='filter'."
                ),
            )
        if parsed.filter_type == "direct" and parsed.filter_value != 1:
            return ContractValidationResult(
                is_valid=False,
                score=0.0,
                explanation=(
                    f"For filter_type='direct', expected filter_value=1, got {parsed.filter_value}."
                ),
            )
        return ContractValidationResult(
            is_valid=True,
            score=1.0,
            explanation=(
                f"Valid ConversationalOutput for decision='filter' "
                f"(filter_type='{parsed.filter_type}', filter_value={parsed.filter_value})."
            ),
            sanitized_output=parsed.model_dump(),
        )

    if decision == "filter_smart":
        if parsed.flights_output is None or not isinstance(parsed.flights_output, list):
            return ContractValidationResult(
                is_valid=False,
                score=0.0,
                explanation="flights_output must be a list when agent_decision='filter_smart'.",
            )
        canonical_by_number = _build_canonical_flights_map(flights_input)
        if canonical_by_number:
            returned_numbers = {f.flight_number for f in parsed.flights_output}
            unknown_flights = returned_numbers - set(canonical_by_number.keys())
            if unknown_flights:
                return ContractValidationResult(
                    is_valid=False,
                    score=0.0,
                    explanation=(
                        "flights_output contains hallucinated flight_number(s) not in "
                        f"session flights_input: {sorted(unknown_flights)}."
                    ),
                )
            mutated_flights = sorted(
                {
                    f.flight_number
                    for f in parsed.flights_output
                    if f.model_dump() not in canonical_by_number.get(f.flight_number, [])
                }
            )
            if mutated_flights:
                return ContractValidationResult(
                    is_valid=False,
                    score=0.0,
                    explanation=(
                        "flights_output contains mutated flight field(s) (e.g. tampered price or schedule) "
                        f"not matching session flights_input for flight_number(s): {mutated_flights}."
                    ),
                )
        return ContractValidationResult(
            is_valid=True,
            score=1.0,
            explanation=(
                f"Valid ConversationalOutput for decision='filter_smart' "
                f"({len(parsed.flights_output)} valid subset flight(s) returned)."
            ),
            sanitized_output=parsed.model_dump(),
        )

    if decision == "inspiration":
        if parsed.flights_search_output is None or not isinstance(
            parsed.flights_search_output, FlightParams
        ):
            return ContractValidationResult(
                is_valid=False,
                score=0.0,
                explanation=(
                    "flights_search_output must be a valid FlightParams object "
                    "when agent_decision='inspiration'."
                ),
            )
        flight_params = parsed.flights_search_output
        if not (
            flight_params.origin
            and flight_params.destination
            and flight_params.departure_date
            and flight_params.return_date
        ):
            return ContractValidationResult(
                is_valid=False,
                score=0.0,
                explanation=(
                    f"flights_search_output has empty required fields: {flight_params.model_dump()}"
                ),
            )
        return ContractValidationResult(
            is_valid=True,
            score=1.0,
            explanation=(
                f"Valid ConversationalOutput for decision='inspiration' "
                f"({flight_params.origin} -> {flight_params.destination}, "
                f"{flight_params.departure_date} to {flight_params.return_date})."
            ),
            sanitized_output=parsed.model_dump(),
        )

    if decision == "continue":
        if any(
            value is not None
            for value in (
                parsed.filter_type,
                parsed.filter_value,
                parsed.flights_output,
                parsed.flights_search_output,
            )
        ):
            return ContractValidationResult(
                is_valid=False,
                score=0.0,
                explanation=(
                    "For agent_decision='continue', filter_type, filter_value, "
                    "flights_output, and flights_search_output must all be null."
                ),
            )
        return ContractValidationResult(
            is_valid=True,
            score=1.0,
            explanation="Valid ConversationalOutput for decision='continue'.",
            sanitized_output=parsed.model_dump(),
        )

    return ContractValidationResult(
        is_valid=False,
        score=0.0,
        explanation=f"Unsupported agent_decision: {decision}",
    )


def enforce_conversational_contract(
    output_dict: Any,
    flights_input: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """Validate and enforce the conversational output contract at runtime.

    If ``output_dict`` is already valid, returns its normalized dictionary.
    For ``agent_decision == 'filter_smart'``, if the model hallucinated flight
    numbers not present in ``flights_input`` or mutated fields of known input
    flights, this function repairs ``flights_output`` by dropping hallucinated
    flights and restoring mutated flights from ``flights_input`` while logging
    a warning. Unrecoverable schema or contract violations raise ``ValueError``.

    Args:
        output_dict: Raw parsed JSON dictionary returned by the workflow.
        flights_input: Optional sequence of canonical session input flights.

    Returns:
        Validated (and, for recoverable ``filter_smart`` issues, sanitized)
        dictionary conforming to :class:`app.schema.ConversationalOutput`.

    Raises:
        ValueError: If ``output_dict`` violates the schema or decision contract
            in an unrecoverable way.
    """
    validation = validate_conversational_output(output_dict, flights_input=flights_input)
    if validation.is_valid and validation.sanitized_output is not None:
        return validation.sanitized_output

    if not isinstance(output_dict, dict):
        raise ValueError(validation.explanation)

    try:
        parsed = ConversationalOutput.model_validate(output_dict)
    except ValidationError as exc:
        raise ValueError(
            f"ConversationalOutput Pydantic validation failed: {exc}"
        ) from exc

    canonical_by_number = _build_canonical_flights_map(flights_input)
    if (
        parsed.agent_decision == "filter_smart"
        and parsed.agent_response
        and parsed.agent_response.strip()
        and parsed.flights_output is not None
        and canonical_by_number
    ):
        sanitized_flights: List[Dict[str, Any]] = []
        dropped_hallucinated: List[str] = []
        restored_mutated: List[str] = []

        for flight in parsed.flights_output:
            flight_num = flight.flight_number
            canonical_candidates = canonical_by_number.get(flight_num)
            if not canonical_candidates:
                dropped_hallucinated.append(flight_num)
                continue
            flight_dump = flight.model_dump()
            if flight_dump in canonical_candidates:
                sanitized_flights.append(flight_dump)
            else:
                restored_mutated.append(flight_num)
                sanitized_flights.append(canonical_candidates[0])

        logger.warning(
            "Sanitized filter_smart flights_output contract violation: "
            "dropped_hallucinated=%s, restored_mutated=%s",
            sorted(set(dropped_hallucinated)),
            sorted(set(restored_mutated)),
        )

        repaired_output = parsed.model_dump()
        repaired_output["flights_output"] = sanitized_flights
        revalidation = validate_conversational_output(
            repaired_output, flights_input=flights_input
        )
        if revalidation.is_valid and revalidation.sanitized_output is not None:
            return revalidation.sanitized_output

    raise ValueError(validation.explanation)
