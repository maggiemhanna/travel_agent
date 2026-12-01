# Copyright (c) 2024 Maggie Mhanna
# All rights reserved.

import logging
import coloredlogs

import sys
import json
from typing import Any, Dict, List, Optional, Sequence
from copy import deepcopy
from tabulate import tabulate

# Define the constants for the log format
# We use the same format string as before, coloredlogs handles the coloring automatically.
LOG_FORMAT = (
    "%(levelname)s "             # Log level (will be colored)
    "[%(asctime)s] "             # Timestamp
    "{%(filename)s:%(lineno)d} " # File name and line number
    "%(funcName)s "              # Function name
    "- %(message)s"              # The actual log message
)

DATE_FORMAT = '%Y-%m-%d %H:%M:%S'

def setup_logging(level=logging.INFO, name: Optional[str] = None) -> logging.Logger:
    """
    Configures and installs coloredlogs for consistent formatting.
    """
    # Define custom styles for standard levels
    custom_level_styles = deepcopy(coloredlogs.DEFAULT_LEVEL_STYLES)
    custom_level_styles['error'] = {'color': 'red'}
    custom_level_styles['info'] = {'color': 'green', 'bold': True}
    custom_level_styles['warning'] = {'color': 'yellow'}

    # Define custom styles for fields
    custom_field_styles = deepcopy(coloredlogs.DEFAULT_FIELD_STYLES)
    custom_field_styles['filename'] = {'color': 'cyan', 'bold': True}
    custom_field_styles['funcName'] = {'color': 'white', 'bold': True}    
    custom_field_styles['lineno'] = {'color': 'cyan', 'bold':  True} # e.g., make lineno cyan
    
    root_logger = logging.getLogger()
    
    if not root_logger.handlers:
        coloredlogs.install(
            level=level,
            fmt=LOG_FORMAT,
            datefmt=DATE_FORMAT,
            logger=root_logger,  # Ensure it configures the root logger,
            level_styles=custom_level_styles,
            field_styles=custom_field_styles,
            stream=sys.stdout
        )
    
    # 2. Retrieve the specific logger instance
    logger = logging.getLogger(name)
    logger.setLevel(level) # Ensure the retrieved logger uses the specified level
    
    return logger

def format_dict_for_logs(state_dict: Any, max_len: int = 100) -> str:
    """
    Formats a dictionary into a pretty-printed JSON string.
    It deep-copies the dictionary and truncates string values if they exceed max_len.
    """
    # 1. Use deepcopy to avoid modifying the original session state
    truncated_dict = deepcopy(state_dict)

    # 2. Define a recursive function to walk through the dictionary/list structure
    def truncate_recursive(data):
        if isinstance(data, dict):
            return {k: truncate_recursive(v) for k, v in data.items()}
        
        elif isinstance(data, list):
            return [truncate_recursive(item) for item in data]
        
        elif isinstance(data, str) and len(data) > max_len:
            # 3. Perform truncation
            return data[:max_len] + f" ... (TRUNCATED, length {len(data)})"
        
        else:
            # 4. Return other types (int, float, bool, None) as is
            return data

    # Apply truncation
    truncated_dict = truncate_recursive(truncated_dict)

    # 5. Pretty print the resulting dictionary as JSON
    return json.dumps(truncated_dict, indent=4, default=str, ensure_ascii=False)


def format_table_for_logs(
    title: str,
    rows: Sequence[Sequence[Any]],
    headers: Sequence[str],
    tablefmt: str = "github",
    width: int = 95,
) -> str:
    """
    Formats a tabular summary with a bordered title banner for structured logging.
    """
    separator = "=" * width
    table_str = tabulate(rows, headers=headers, tablefmt=tablefmt)
    return f"\n{separator}\n{title}\n{separator}\n{table_str}\n{separator}"


def sanitize_request_metadata(payload_dict: Any) -> Dict[str, Any]:
    """Extract PII-safe request metadata for structured application logging.

    Retains only non-sensitive operational fields (such as ``session_id``,
    message/history lengths, flight counts, route parameters, and numeric
    filter bounds) and explicitly excludes free-text user content such as
    ``user_message`` and ``conversational_history``.

    Args:
        payload_dict: Request payload dictionary (e.g., ``model_dump()`` from
            ``ConversationalInput`` or ``FlightsSearchInput``).

    Returns:
        Dictionary containing only safe, structured metadata fields.
    """
    if not isinstance(payload_dict, dict):
        return {}

    metadata: Dict[str, Any] = {}

    if "session_id" in payload_dict:
        metadata["session_id"] = payload_dict.get("session_id")

    if "user_message" in payload_dict:
        raw_message = payload_dict.get("user_message")
        metadata["user_message_length"] = (
            len(raw_message) if isinstance(raw_message, str) else 0
        )

    if "conversational_history" in payload_dict:
        history = payload_dict.get("conversational_history")
        metadata["conversational_history_turns"] = (
            len(history) if isinstance(history, list) else 0
        )

    if "flights_input" in payload_dict:
        flights = payload_dict.get("flights_input")
        metadata["flights_count"] = len(flights) if isinstance(flights, list) else 0

    search_source = (
        payload_dict.get("flights_search_input")
        if isinstance(payload_dict.get("flights_search_input"), dict)
        else payload_dict
    )
    for field in ("origin", "destination", "departure_date", "return_date", "passengers"):
        if field in search_source and search_source[field] is not None:
            metadata[field] = search_source[field]

    filters = payload_dict.get("filters")
    if isinstance(filters, dict):
        safe_filters = {
            key: filters[key]
            for key in ("direct", "max_price", "max_stops")
            if key in filters and filters[key] is not None
        }
        if safe_filters:
            metadata["filters"] = safe_filters

    return metadata
