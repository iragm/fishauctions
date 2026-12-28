"""The action registry, as MCP tools.

Generated from :data:`auctions.palette_actions.ACTIONS`, which the palette's own model reads too,
so both callers always see the same catalogue.

Each parameter description opens with ``"<type>, required|optional."``; :func:`param_schema` reads
the JSON Schema off that prefix, so there is no second type table.

Annotations come from the danger tier: ``safe`` and ``navigate`` are read-only, ``confirm`` writes.
There is deliberately no catch-all "execute" tool.

Permissions are not enforced here; the resolvers re-check them in ``run_action``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
from typing import Any

from django.core.cache import cache

from auctions import palette_actions

from . import auth, icons, resources, widgets

logger = logging.getLogger(__name__)

#: Bounded, so a runaway ``list_lots`` can't fill a host's context.
MAX_RESULT_CHARS = 20000

#: How much of a too-big result's own summary line to echo back with the refusal.
SUMMARY_CHARS = 500

#: Result keys stripped at any depth before a result leaves. ``undo`` is consumed by
#: ``remember_undo``; handing it out would let a caller bypass ``undo_last``. ``lot_id`` is a
#: primary key: a lot's public name is ``lot_number_display`` (see ``_lot_echo``), and resolvers
#: still accept ``lot_id`` as an alias.
_INTERNAL_RESULT_KEYS = ("undo", "lot_id", *palette_actions.INTERNAL_RESULT_KEYS)

#: The words the registry uses for a parameter's type, mapped onto JSON Schema's.
_JSON_TYPES = {
    "string": "string",
    "integer": "integer",
    "number": "number",
    "boolean": "boolean",
    "array": "array",
    "object": "object",
}

#: The ``"<types>, required|optional"`` prefix every registry parameter description opens with.
_PARAM_PREFIX = re.compile(
    r"^(?P<types>[a-z]+(?:\s+of\s+[a-z]+(?:\s+or\s+[a-z]+)*)?(?:\s+or\s+[a-z]+)*)\s*,\s*(?P<need>required|optional)\b",
    re.IGNORECASE,
)


#: How long an identical write from the same person is answered from the first one instead of
#: being done again. ChatGPT sent every add_lot and edit_lot twice, within the same minute and
#: byte-for-byte identical, for one organizer (Sep 2026): two lots per item, four for "two of these".
#: Keyed on the person, not the credential, because that organizer had two connections open.
REPEAT_WINDOW_SECONDS = 60

#: How long a duplicate that arrives while the first is still running waits for its answer. Short,
#: because it holds a worker while it waits: past this it answers "still running, check with a read".
REPEAT_WAIT_SECONDS = 2

#: Writes where the same call twice is two things: two door prizes, two undos.
REPEATS_ARE_MEANT = frozenset({"draw_door_prize", "undo_last"})

_IN_FLIGHT = "in-flight"


class UnknownTool(Exception):
    """No action by that name. Never guessed at -- see :func:`palette_actions.get_action`."""


def _types_to_schema(words: str) -> dict[str, Any]:
    """``"string or boolean"`` -> ``{"type": ["string", "boolean"]}``; ``"array of string"`` -> items."""
    words = words.strip().lower()
    if words.startswith("array of "):
        return {"type": "array", "items": _types_to_schema(words[len("array of ") :])}
    names = [_JSON_TYPES[word] for word in re.split(r"\s+or\s+", words) if word in _JSON_TYPES]
    if not names:
        # An unknown type word is a registry typo (the audit test catches it). Loose beats invalid.
        return {}
    if len(names) == 1:
        return {"type": names[0]}
    return {"type": names}


def param_schema(description: str) -> tuple[dict[str, Any], bool]:
    """One parameter's JSON Schema and whether it is required, read off its description.

    The prefix moves into the schema rather than being repeated in the description. A description
    that is only the prefix comes back with none.
    """
    match = _PARAM_PREFIX.match(description or "")
    if not match:
        return {"description": description}, False
    schema = _types_to_schema(match.group("types"))
    rest = (description[match.end() :]).lstrip(" ,.").strip()
    if rest:
        schema["description"] = rest[0].upper() + rest[1:]
    return schema, match.group("need").lower() == "required"


def input_schema(action: palette_actions.Action) -> dict[str, Any]:
    """The ``inputSchema`` for one action.

    ``Action.aliases`` is left out: aliases catch near-misses from prose, and a schema has none.
    """
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, description in action.params.items():
        properties[name], is_required = param_schema(description)
        if is_required:
            required.append(name)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    # run_action refuses unadvertised parameters, so say so up front.
    schema["additionalProperties"] = False
    if action.name == "add_lots":
        single = input_schema(palette_actions.ACTIONS["add_lot"])
        count = {"type": "integer", "minimum": 1, "maximum": palette_actions.MAX_LOTS_PER_BATCH}
        item_properties = {key: single["properties"][key] for key in palette_actions._PER_LOT_KEYS}
        properties["lots"].update(
            minItems=1,
            maxItems=palette_actions.MAX_LOTS_PER_BATCH,
            items={
                "anyOf": [
                    {"type": "string", "minLength": 1},
                    {
                        "type": "object",
                        "properties": {**item_properties, "count": count},
                        "required": ["name"],
                    },
                ]
            },
        )
        properties["count"].update(count)
    return schema


def read_only(action: palette_actions.Action) -> bool:
    """True when running this tool changes nothing. ``navigate`` only resolves a URL."""
    return action.danger != palette_actions.DANGER_CONFIRM


def idempotent(action: palette_actions.Action) -> bool:
    """Whether a repeat call leaves the same state. Writes aren't, unless the action says so."""
    if action.idempotent is not None:
        return action.idempotent
    return read_only(action)


def title_for(action: palette_actions.Action) -> str:
    """A human label for the tool list. ``set_lot_winner`` -> "Set lot winner"."""
    return action.name.replace("_", " ").capitalize()


def describe(action: palette_actions.Action, *, palette: bool = False) -> str:
    """The tool description: what the registry says, plus the examples it carries.

    ``palette`` keeps the website's own wording: the palette navigates by itself and offers the lot
    form instead of ``add_lot``, so ``Action.mcp_description`` would tell its model the opposite.
    """
    if action.mcp_description and not palette:
        return action.mcp_description.strip()
    description = action.description.strip()
    if action.examples:
        # Phrased as data, never as an instruction to the model.
        description += " Examples: " + "; ".join(f"“{example}”" for example in action.examples) + "."
    return description


def descriptor(action: palette_actions.Action, *, palette: bool = False) -> dict[str, Any]:
    """One MCP tool descriptor.

    ``tools/list`` is paid for in context every session, so keys that restate the spec's default are
    omitted: ``annotations.title``, and ``idempotentHint`` wherever it would be ``false``.

    The three hints a directory reads are always sent, defaults or not. ``openWorldHint`` because
    its default is ``true``; ``destructiveHint`` on a read because OpenAI's plugin review counts a
    hint it has to infer as a missing one, and forty-one reads' worth of ``false`` is the cheapest
    thing on this endpoint.
    """
    annotations: dict[str, Any] = {
        "readOnlyHint": read_only(action),
        "openWorldHint": action.open_world,
        "destructiveHint": action.destructive,
    }
    if not read_only(action) and idempotent(action):
        annotations["idempotentHint"] = True
    built = {
        "name": action.name,
        "title": title_for(action),
        "description": describe(action, palette=palette),
        "inputSchema": input_schema(action),
        "annotations": annotations,
        # A URL, not inline SVG; see auctions.mcp.icons.
        "icons": icons.for_action(action),
    }
    # Tools with a widget advertise it; the widget draws from the same structuredContent the model reads.
    ui = widgets.tool_meta(action.name)
    if ui:
        built["_meta"] = ui
    return built


#: Which half of the site a tool belongs to, for ``?tools=``. Derived from the action's parameters.
AREA_GENERAL = "general"
AREA_AUCTION = "auction"
AREA_CLUB = "club"
AREA_READ = "read"

#: The handful the derivation gets wrong, because their parameters don't say what they are about.
_AREA_OVERRIDES = {
    "my_context": AREA_GENERAL,
    "auctions_near_me": AREA_GENERAL,
    "clubs_near_me": AREA_GENERAL,
    "search_help": AREA_GENERAL,
    # Personal documents too, not only a club's, though it takes a ``club``.
    "search_documents": AREA_GENERAL,
    "find_page": AREA_GENERAL,
    "go_to_page": AREA_GENERAL,
    "update_preferences": AREA_GENERAL,
    "undo_last": AREA_GENERAL,
    "renew_membership": AREA_CLUB,
    "send_membership_card": AREA_CLUB,
    # BAP is a club's, though these three also take an ``auction``.
    "points_queue": AREA_CLUB,
    "review_points": AREA_CLUB,
    "my_points": AREA_CLUB,
}


def area_of(action: palette_actions.Action) -> str:
    """Which area one tool belongs to."""
    if action.name in _AREA_OVERRIDES:
        return _AREA_OVERRIDES[action.name]
    if action.accepts("club") and not action.accepts("auction"):
        return AREA_CLUB
    if action.accepts("auction") or action.accepts("lot"):
        return AREA_AUCTION
    return AREA_GENERAL


def parse_areas(raw: str) -> set[str]:
    """``"club,read"`` -> the filter set. Unknown words are ignored rather than refused."""
    known = {AREA_GENERAL, AREA_AUCTION, AREA_CLUB, AREA_READ}
    return {word.strip().lower() for word in (raw or "").split(",")} & known


def wanted(action: palette_actions.Action, areas: set[str]) -> bool:
    """Whether one tool survives a ``?tools=`` filter. ``general`` is always kept alongside an area."""
    if not areas:
        return True
    if AREA_READ in areas and not read_only(action):
        return False
    areas = areas - {AREA_READ}
    if not areas:
        return True
    return area_of(action) in (areas | {AREA_GENERAL})


def tool_descriptors(
    user=None, *, writes: bool = True, areas: set[str] | None = None, palette: bool = False
) -> list[dict[str, Any]]:
    """The catalogue for one caller.

    ``user=None`` means every action (for the audit test). ``actions_for`` filters for relevance, not
    security. ``writes=False`` drops write tools from the list as well as the call. ``areas`` is the
    ``?tools=`` filter, since the protocol has no way to ask for a subset. ``palette`` is the command
    palette asking, which gets the website wording (see :func:`describe`).
    """
    areas = areas or set()
    return [
        descriptor(action, palette=palette)
        for action in palette_actions.actions_for(user)
        if (writes or read_only(action)) and wanted(action, areas)
    ]


def _payload(result: Any) -> Any:
    """A resolver's result with our own bookkeeping taken out of it, however deeply it is nested."""
    if isinstance(result, dict):
        return {key: _payload(value) for key, value in result.items() if key not in _INTERNAL_RESULT_KEYS}
    if isinstance(result, list):
        return [_payload(item) for item in result]
    return result


#: Keys holding a link. A suffix rule, because matching only ``url`` left ``renew_url`` relative.
def _is_url_key(key: Any) -> bool:
    return isinstance(key, str) and (key == "url" or key.endswith("_url"))


def _absolute(value: Any, base) -> Any:
    """Every link in a result made absolute. Resolvers return relative paths for the palette."""
    if isinstance(value, dict):
        return {
            key: (
                base(item)
                if _is_url_key(key) and isinstance(item, str) and item.startswith("/")
                else _absolute(item, base)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_absolute(item, base) for item in value]
    return value


def _dump(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)


_OLD_PAGING = re.compile(
    r"\s*Showing \d+-\d+ of \d+(?:\.|: the full page was over \d+ characters\.)(?: Ask again with offset=\d+ for the rest\.)?"
)


def first_page_that_fits(payload: Any, render=_dump) -> dict[str, Any] | None:
    """A list result too big to send, cut to the rows that fit; ``None`` when it isn't a list result.
    ``render`` turns a candidate into the text actually sent, so the budget is spent on that text.

    Every list resolver answers ``count`` (the whole answer), ``offset``, ``showing`` and one list of
    ``showing`` rows. The rows that fit go back with ``next_offset`` and a one-line ``note``, rather than
    an error that makes the caller guess a smaller ``limit``. Not even one row fitting is still an error.
    """
    if not isinstance(payload, dict):
        return None
    total, offset, showing = payload.get("count"), payload.get("offset"), payload.get("showing")
    if not all(isinstance(number, int) and not isinstance(number, bool) for number in (total, offset, showing)):
        return None
    keys = [key for key, value in payload.items() if isinstance(value, list) and len(value) == showing and value]
    if not keys:
        return None
    key = max(keys, key=lambda name: len(_dump(payload[name])))
    rows = payload[key]

    def page(kept: int) -> dict[str, Any]:
        end = offset + kept
        more = end < total
        note = f"Showing {offset + 1}-{end} of {total}: the full page was over {MAX_RESULT_CHARS} characters."
        if more:
            note += f" Ask again with offset={end} for the rest."
        summary = payload.get("summary")
        result = {**payload, key: rows[:kept], "showing": kept, "note": note}
        if more:
            result["next_offset"] = end
        if isinstance(summary, str):
            # The resolver's own "Showing 1-50 ... offset=50" sentence describes the page that was cut.
            result["summary"] = f"{_OLD_PAGING.sub('', summary).rstrip()} {note}"
        return result

    low, high = 0, len(rows) - 1  # the most rows that fit: the full page was already too big
    while low < high:
        middle = (low + high + 1) // 2
        if len(render(page(middle))) <= MAX_RESULT_CHARS:
            low = middle
        else:
            high = middle - 1
    if low == 0:
        return None
    return page(low)


def _first_page_that_fits(payload: Any) -> str | None:
    paged = first_page_that_fits(payload)
    return None if paged is None else _dump(paged)


def too_large_error(payload: Any, *, operation_completed: bool = False) -> dict[str, Any]:
    """The answer that replaces a result nothing can cut down to size."""
    # The summary is a resolver's string and may itself be the oversized part.
    summary = payload.get("summary") if isinstance(payload, dict) else None
    if isinstance(summary, str) and len(summary) > SUMMARY_CHARS:
        summary = summary[:SUMMARY_CHARS] + "…"
    return {
        "status": "error",
        "error_code": "result_too_large",
        "error": "That result was too big to send.",
        "summary": summary,
        "operation_completed": operation_completed,
        "retryable": False,
        "what_to_do": (
            "The operation completed. Do not repeat the write; inspect the result with a read tool."
            if operation_completed
            else "Ask for less of it: most list tools take limit and offset, and the search tools "
            f"take a narrower query. The ceiling is {MAX_RESULT_CHARS} characters."
        ),
    }


def _text(payload: Any, *, operation_completed: bool = False) -> str:
    """Serialise a result, replacing (never slicing) one over budget, so it stays valid JSON.

    Compact and unescaped: indenting and ``\\u00ab`` for every fence mark were a fifth of a list's
    tokens, paid again on every later turn of the conversation.
    """
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)
    if len(body) <= MAX_RESULT_CHARS:
        return body
    paged = _first_page_that_fits(payload)
    if paged is not None:
        return paged
    return json.dumps(
        too_large_error(payload, operation_completed=operation_completed), separators=(",", ":"), ensure_ascii=False
    )


def _result(
    text: str, *, is_error: bool = False, structured: Any = None, links: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """One ``CallToolResult``: a text block plus ``structuredContent`` (object only).

    No ``outputSchema``: one loose enough to fit every result validates nothing.
    """
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if is_error and structured is None:
        structured = {"status": "error", "error_code": "execution_error", "error": text}
    if links:
        result["content"].extend(links)
    if isinstance(structured, dict):
        result["structuredContent"] = structured
    return result


def _needs_more_information(action: palette_actions.Action, result: dict[str, Any]) -> dict[str, Any]:
    """A disambiguation is a successful result, not ``isError``: the tool hasn't tried yet.

    Elicitation would be MCP's answer, but it needs a session this transport doesn't hold.
    """
    options = [option for option in result.get("options") or [] if isinstance(option, dict)]
    payload: dict[str, Any] = {
        "status": "needs_more_information",
        "nothing_was_changed": True,
        "question": str(result["more_info_needed"]),
        "what_to_do": (
            f"Ask the user this question, then call {action.name} again with their answer. "
            "Do not guess, and do not report this as done."
        ),
    }
    if options:
        payload["choices"] = [
            {
                "answer": option.get("value") or option.get("label"),
                "label": option.get("label"),
                # The exact parameters that pick this choice, where the answer alone could be read two ways.
                **({"call_with": option["params"]} if isinstance(option.get("params"), dict) else {}),
            }
            for option in options
        ]
    body = _text(payload)
    return _result(body, structured=json.loads(body))


def call_tool(request, name: str, arguments: Any, *, writes: bool = True) -> dict[str, Any]:
    """Run one tool for the user on ``request`` and return an MCP ``CallToolResult``.

    Everything goes through :func:`palette_actions.run_action`. ``{"error"}`` becomes ``isError``;
    ``{"more_info_needed"}`` is a successful result (:func:`_needs_more_information`). A write repeated
    exactly within :data:`REPEAT_WINDOW_SECONDS` is answered with the first call's result, not done twice.
    """
    if not isinstance(arguments, dict):
        arguments = {}
    action = palette_actions.get_action(name)
    if action is None:
        raise UnknownTool(name)
    if not writes and not read_only(action):
        return _result(
            f"“{action.name}” changes data and this credential is read-only. Only read-only tools "
            "are available to it. To change that, disconnect and reconnect this assistant from "
            "/ai/connect/ — a credential's read/write ceiling is fixed when it is issued.",
            is_error=True,
        )
    repeat_key = _repeat_key(request, action, arguments)
    if repeat_key and not cache.add(repeat_key, _IN_FLIGHT, REPEAT_WINDOW_SECONDS):
        return _answer_repeat(repeat_key, action)
    try:
        result = _call_tool(request, action, arguments)
    except BaseException:
        if repeat_key:
            cache.delete(repeat_key)
        raise
    if repeat_key:
        payload = result.get("structuredContent") or {}
        if (result.get("isError") and not payload.get("operation_completed")) or payload.get("nothing_was_changed"):
            # Nothing happened, so the same call again is a retry, not a duplicate.
            cache.delete(repeat_key)
        else:
            cache.set(repeat_key, result, REPEAT_WINDOW_SECONDS)
    return result


def _repeat_key(request, action: palette_actions.Action, arguments: dict[str, Any]) -> str | None:
    """The cache key for "this person already asked for exactly this", or ``None`` for calls that
    are safe or meant to repeat."""
    if read_only(action) or idempotent(action) or action.name in REPEATS_ARE_MEANT:
        return None
    user_id = getattr(getattr(request, "user", None), "pk", None)
    if user_id is None:
        return None
    digest = hashlib.sha256(json.dumps(arguments, sort_keys=True, default=str).encode()).hexdigest()
    return f"mcp-repeat:{user_id}:{action.name}:{digest}"


def _answer_repeat(repeat_key: str, action: palette_actions.Action) -> dict[str, Any]:
    """The first call's answer, once it has one. Parallel duplicates arrive together, so the second
    usually finds the first still running."""
    deadline = time.monotonic() + REPEAT_WAIT_SECONDS
    first = cache.get(repeat_key)
    while first == _IN_FLIGHT and time.monotonic() < deadline:
        time.sleep(0.25)
        first = cache.get(repeat_key)
    logger.info("Answered a repeated %s from the first call", action.name)
    if isinstance(first, dict):
        note = (
            f"This exact {action.name} call arrived twice, so it was done once and this is that answer "
            "again. If a second one really is wanted, say so to the user; for lots, add_lots with a count."
        )
        return {**first, "content": [*first["content"], {"type": "text", "text": note}]}
    if first is None:
        # The first failed and let go of the key while this one waited.
        return _result(
            f"An identical {action.name} call just failed. Nothing was changed; look at that answer.",
            is_error=True,
        )
    return _result(
        f"An identical {action.name} call is still running. Don't send it again -- check the result "
        "with a read before trying.",
        is_error=True,
    )


def _call_tool(request, action: palette_actions.Action, arguments: dict[str, Any]) -> dict[str, Any]:
    credential = getattr(request, "mcp_credential", None)
    if credential is not None and not read_only(action) and not auth.within_write_budget(credential):
        # Caps how far an instruction hidden in someone's lot description can get.
        return _result(
            f"This connection has changed {credential.write_budget} things in the last hour, which "
            "is its limit. Reads still work. If this wasn't you, disconnect it at "
            "/ai/connect/.",
            is_error=True,
        )
    # Agents have no page to infer an auction from. /ai/ has the one its visitor came from.
    request.palette_page = dict(getattr(request, "assistant_page", None) or {})
    result = palette_actions.run_action(request, action.name, arguments)
    if "error" in result:
        return _result(str(result["error"]), is_error=True)
    if "more_info_needed" in result:
        return _needs_more_information(action, result)
    # Same undo stack as the palette.
    palette_actions.remember_undo(request.user, action.name, result)
    # Reads only. ChatGPT shows each link as a file attachment and asks before opening it, so every
    # add_lot came back with two "files" and a prompt, which one organizer took for the duplicate lots.
    links = resources.links_for(action.name, result.get(palette_actions.KEY_ABOUT)) if read_only(action) else []
    # A page of a scan for the agent to read: an image block, never inside the JSON.
    links += [
        {"type": "image", "data": base64.b64encode(picture).decode(), "mimeType": "image/jpeg"}
        for picture in result.get(palette_actions.KEY_IMAGES) or []
    ]
    payload = _absolute(_payload(result), request.build_absolute_uri)
    if action.danger == palette_actions.DANGER_NAVIGATE and payload.get("url"):
        # The palette performs navigation; MCP only resolves the destination for its host.
        # Its own summary still says which page was found ("the bulk page, nothing filled in").
        found = payload.get("summary") if isinstance(payload.get("summary"), str) else ""
        payload.update(
            status="destination_resolved",
            navigation_performed=False,
            summary=f"Not opened yet; give the user the link. {found}".strip(),
        )
    body = _text(payload, operation_completed=not read_only(action))
    # Parsed back from the text so both say the same thing and the structure is JSON-safe (Decimals).
    structured = json.loads(body)
    if auth.reads_structured_content(credential) and isinstance(structured.get("summary"), str):
        # ChatGPT hands its model structuredContent *and* the text, so the JSON went in twice.
        body = structured["summary"]
        if structured.get("status") == "destination_resolved":
            body += f"\n[Open page]({structured['url']})"
        elif structured.get("error_code") == "result_too_large":
            body = f"{structured['error']} {structured['what_to_do']}"
    # A write that went through is not a failure because its receipt was too long to send: a host
    # shown an error says so to the user, who then does it again.
    failed = structured.get("status") == "error" and not structured.get("operation_completed")
    return _result(body, is_error=failed, structured=structured, links=links)
