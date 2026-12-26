"""Decode the optional guided reply carried by a verified native host turn."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from macpd.store.wire import IDENTIFIER, MAX_BODY, MAX_INTEGER

NATIVE_GUIDE_MARKER = "AGENT CROWD GUIDE 1"
_MAX_TEXT = 32768
_MAX_DEPTH = 3
_MAX_SIBLINGS = 32
_MAX_STEPS = 256
# The client uses JavaScript String.trim() for child text.
_CLIENT_WHITESPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_LINK = re.compile(r"""https?://[^\s<>"'`]+""", re.IGNORECASE)
_PLAN_FIELDS = ("kind", "mode", "planId", "revision", "fallback", "source", "steps")
# Unexpected field names are repeated to the agent only when they look like plain names.
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_SOURCE_FORMS = (
    'plan.source must be {"request": true} for the user\'s message, '
    '{"url": "<URL copied from the message>"} or {"file": "<path>"} with that file in sources. '
    'A folder cannot be a source: for a walkthrough of folders, use {"request": true}, '
    "no sources, and one plain-text step per folder."
)
_STEP_FIELDS = (
    "A step has stepId and text, and may have children, quote, fragment (URL sources only) "
    'and source (its own {"file": "<path>"} listed in sources).'
)
Object = dict[str, Any]


class PlanError(ValueError):
    """A plan refusal worded for the agent that sent it.

    The message names fields and step positions. It never repeats a path or other
    content from the plan.
    """


def _names(keys: Any) -> str:
    listed = sorted(key for key in keys if isinstance(key, str) and _FIELD_NAME.fullmatch(key))
    others = len(keys) - len(listed)
    if others:
        listed.append(f"{others} other" if others == 1 else f"{others} others")
    return ", ".join(listed)


def check_plan_fields(payload: Object) -> None:
    """Refuse a plan without exactly the native plan fields, naming the difference."""
    missing = [name for name in _PLAN_FIELDS if name not in payload]
    extra = payload.keys() - set(_PLAN_FIELDS)
    if missing or extra:
        problems = ([f"is missing {', '.join(missing)}"] if missing else []) + (
            [f"has unexpected {_names(extra)}"] if extra else []
        )
        raise PlanError(
            f"plan {' and '.join(problems)}. A plan has exactly kind, mode, planId, revision, "
            "fallback, source and steps."
        )


@dataclass(frozen=True)
class NativeSource:
    """An immutable reference, or an excerpt reported by the bound guide."""

    source_id: str
    revision: str
    text: str


@dataclass(frozen=True)
class NativeReply:
    body: Object
    sources: tuple[NativeSource, ...] = ()
    step_context: Object | None = None


class SourceBinder(Protocol):
    def bind_source(self, topic_id: str, source_id: str, revision: str, text: str) -> None: ...


def guide_prompt(
    message: Object,
    guide_endpoint_id: str,
    *,
    enabled: bool = True,
) -> str:
    """Advertise the guide envelope alongside the normal addressed delivery."""

    if not enabled or message.get("sourceAnchor") or message.get("stepContext"):
        return ""
    if message["destination"]["kind"] == "room" and guide_endpoint_id not in message["mentions"]:
        return ""
    return (
        "AgentCrowd optional guided conversation, version 1. Answer normally for most requests. "
        "If the human asks for a sequence, or asks for a review and you find multiple distinct "
        "issues worth discussing, you may return an addressed start. An unsolicited suggestion "
        "uses an offer. The app will attach your verified identity and the original request ID.\n"
        "Use your existing access to read the requested source before authoring any steps. "
        "Receiving a URL does not grant access. If the source cannot be read, give a plain reply "
        "asking for an accessible copy or pasted text. A single finding or clean review is plain. "
        "Write instructions for the human to run. Do not execute them for the walkthrough.\n"
        "To send a structured reply, use this exact first line after any delivery marker:\n"
        + NATIVE_GUIDE_MARKER
        + "\n"
        "Then send one JSON object, with no fences or surrounding prose. Required fields are "
        '"kind" ("start" or "offer"), "mode" ("walkthrough" or "drill"), "planId" (your stable '
        'ASCII identifier), "revision" (a positive integer), "fallback" (readable plain text), '
        '"source" ({"url":"exact URL from the user message"} or {"request":true} for pasted text), '
        'and "steps" (the full ordered list of top-level steps). '
        "For a walkthrough request with a URL, use that URL.\n"
        'Walkthrough step example: {"stepId":"verify","text":"Open Settings and check the '
        'displayed version."}\n'
        'A step may include a nonempty "children" list of steps in the same format, up to '
        "three levels including the top level, 32 siblings per list and 256 steps total. "
        "Use a unique step ID for every step across the plan.\n"
        "A drill requires at least two top-level findings. Every drill step is a JSON object "
        'with three required properties: "stepId", "quote" and "text". The "quote" must contain a '
        "unique, verbatim substring of the actual pasted text or fetched source, with original "
        "whitespace. Separately, put the full finding, consequence and proposed correction "
        'in "text". A quote written inside "text" does not satisfy the required "quote" property. '
        'An optional "fragment" gives the URL source location without its #, for example "L20-27". '
        'Drill step example: {"stepId":"cursor-order","quote":"save_cursor(position)",'
        '"text":"Save the cursor after the write succeeds so a failed write can be retried.",'
        '"fragment":"L20"}\n'
        "Include complete step text and key source information in the fallback. "
        "Keep the plan and step IDs stable across "
        "revisions and increase the revision when changing the plan. Do not include endpoint "
        "or message IDs.\n"
    )


def _text(value: Any, field: str = "text") -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_TEXT:
        raise PlanError(f"{field} must be nonempty text of at most {_MAX_TEXT} characters.")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise PlanError(f"{field} must be valid Unicode text.") from None
    if "\x00" in value:
        raise PlanError(f"{field} must not contain NUL characters.")
    return value


def _identifier(value: Any, field: str = "stepId") -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise PlanError(
            f"{field} must be an ASCII identifier of 1 to 128 letters, digits, '.', '_', ':' "
            "or '-', starting with a letter or digit."
        )
    return value


def _requested_url(value: Any, request_text: str) -> str:
    refusal = "plan.source.url must be a URL copied exactly from the user's message."
    if not isinstance(value, str) or len(value) > 2048:
        raise PlanError(refusal)
    urls: set[str] = set()
    for match in _LINK.finditer(request_text):
        candidate = match.group()
        urls.add(candidate)
        candidate = candidate.rstrip(".,;:!?")
        for opening, closing in (("(", ")"), ("[", "]")):
            while candidate.endswith(closing) and candidate.count(closing) > candidate.count(
                opening
            ):
                candidate = candidate[:-1]
        urls.add(candidate)
    parsed = urlsplit(value)
    if (
        value not in urls
        or parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "\\" in value
        or any(ord(char) < 33 or ord(char) == 127 for char in value)
    ):
        raise PlanError(refusal)
    return value


def _external_source(
    locator: str,
    reported: str | None,
    sources: dict[str, NativeSource],
) -> Object:
    # The root URL is a reference only. A step has a distinct immutable source
    # for the exact excerpt supplied by the authenticated agent that read it.
    text = locator if reported is None else reported
    kind = "url" if reported is None else "excerpt"
    digest = hashlib.sha256(json.dumps([kind, locator, text]).encode()).hexdigest()
    source_id = f"native-{kind}-{digest}"
    sources[source_id] = NativeSource(source_id, digest, text)
    return {"kind": "external", "sourceId": source_id, "revision": digest, "locator": locator}


def _step_nodes(steps: Any, *, minimum: int = 1, label: str = "plan.steps") -> tuple[Object, ...]:
    """Validate the tree shape shared by native input and wire steps."""
    nodes: list[Object] = []
    ids: set[str] = set()

    def visit(siblings: Any, depth: int, where: str, min_siblings: int = 1) -> None:
        if not isinstance(siblings, list) or not min_siblings <= len(siblings) <= _MAX_SIBLINGS:
            drill = " A drill has at least two findings." if min_siblings > 1 else ""
            raise PlanError(
                f"{where} must be a list of {min_siblings} to {_MAX_SIBLINGS} step objects.{drill}"
            )
        for index, step in enumerate(siblings):
            at = f"{where}[{index}]"
            if not isinstance(step, dict):
                raise PlanError(f"{at} must be an object. {_STEP_FIELDS}")
            step_id = _identifier(step.get("stepId"), f"{at}.stepId")
            if step_id in ids:
                raise PlanError(f"{at}.stepId repeats an earlier step. Every stepId is unique.")
            if len(nodes) == _MAX_STEPS:
                raise PlanError(f"The plan has more than {_MAX_STEPS} steps.")
            if depth > 1:
                text = step.get("text")
                if (
                    not isinstance(text, str)
                    or len(text) > _MAX_TEXT
                    or not text.strip(_CLIENT_WHITESPACE)
                    or "\x00" in text
                ):
                    raise PlanError(f"{at}.text must be nonempty text.")
            ids.add(step_id)
            nodes.append(step)
            if "children" in step:
                if depth == _MAX_DEPTH:
                    raise PlanError(
                        f"{at}.children is too deep. Steps nest at most {_MAX_DEPTH} levels."
                    )
                visit(step["children"], depth + 1, f"{at}.children")

    visit(steps, 1, label, minimum)
    return tuple(nodes)


def guide_steps(steps: Any, *, mode: str) -> tuple[Object, ...]:
    """Return a bounded, structurally validated wire plan in preorder."""
    nodes = _step_nodes(steps, label="steps")
    # Earlier wire clients may have stored a one-step drill.
    if mode == "drill" and len(steps) == 1 and len(nodes) > 1:
        raise ValueError("A nested drill requires two top-level steps")
    for step in nodes:
        text = step.get("text")
        if (
            not step.keys() <= {"stepId", "text", "anchor", "children"}
            or not isinstance(text, str)
            or not 1 <= len(text) <= _MAX_TEXT
            or (("anchor" in step or mode == "drill") and not isinstance(step.get("anchor"), dict))
        ):
            raise ValueError("Invalid guide wire step")
    return nodes


def _step(
    value: Object,
    mode: str,
    source: Object,
    request_text: str,
    sources: dict[str, NativeSource],
    where: str = "step",
) -> Object:
    if not value.keys() <= {"stepId", "text", "quote", "fragment"}:
        extra = value.keys() - {"stepId", "text", "quote", "fragment"}
        if extra == {"source"}:
            raise PlanError(f"{where}.source names a file, so that file must be in sources.")
        raise PlanError(f"{where} has unsupported {_names(extra)}. {_STEP_FIELDS}")
    step: Object = {"stepId": value["stepId"], "text": _text(value.get("text"), f"{where}.text")}
    if "quote" in value:
        quote = _text(value["quote"], f"{where}.quote")
        if source["kind"] == "message":
            if "fragment" in value:
                raise PlanError(f"{where}.fragment is only for URL sources.")
            start = request_text.find(quote)
            if start < 0 or request_text.find(quote, start + 1) >= 0:
                raise PlanError(
                    f"{where}.quote must be copied exactly from the user's message and appear "
                    "there once."
                )
            anchor_source = source
        else:
            locator = source["locator"]
            if "fragment" in value:
                fragment = value["fragment"]
                if not isinstance(fragment, str) or not re.fullmatch(
                    r"[A-Za-z0-9._:/%=-]{1,256}", fragment
                ):
                    raise PlanError(
                        f"{where}.fragment must be a URL fragment without the #, such as L20-27."
                    )
                locator = locator.partition("#")[0] + "#" + fragment
                if len(locator) > 2048:
                    raise PlanError(f"{where}.fragment makes the source URL too long.")
            anchor_source = _external_source(locator, quote, sources)
            start = 0
        step["anchor"] = {
            "source": anchor_source,
            "start": start,
            "end": start + len(quote),
            "quote": quote,
        }
    elif mode == "drill":
        raise PlanError(f"{where} needs a quote: every drill step quotes its source.")
    elif "fragment" in value:
        raise PlanError(f"{where}.fragment needs a quote.")
    return step


def parse_native_reply(
    text: str,
    *,
    request: Object,
    guide_endpoint_id: str,
    enabled: bool = True,
) -> NativeReply:
    """Validate data from a reply already attributed to the delivered native turn."""

    step_context = request.get("stepContext")
    marker, separator, raw = text.partition("\n")
    if marker.rstrip("\r") != NATIVE_GUIDE_MARKER or not separator:
        return NativeReply({"text": text}, step_context=step_context)

    fallback = "The guide returned a plan that could not be opened. Ask for the steps in chat."
    try:
        if len(raw.encode("utf-8")) > MAX_BODY:
            raise ValueError("Guide payload is too large")
        payload = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(payload, dict):
            raise ValueError("Expected a guide object")
        fallback = _text(payload.get("fallback"))
        if (
            not enabled
            or step_context
            or request.get("sourceAnchor")
            or set(payload) != {"fallback", "kind", "mode", "planId", "revision", "source", "steps"}
        ):
            return NativeReply({"text": fallback}, step_context=step_context)
        return validate_plan(payload, request=request, guide_endpoint_id=guide_endpoint_id)
    except (ValueError, UnicodeError, RecursionError):
        return NativeReply({"text": fallback}, step_context=step_context)


def validate_plan(
    payload: Object,
    *,
    request: Object,
    guide_endpoint_id: str,
    files: dict[str, tuple[str, ...]] | None = None,
) -> NativeReply:
    """Validate a native plan, optionally with authorised file excerpts."""

    check_plan_fields(payload)
    fallback = _text(payload["fallback"], "plan.fallback")
    kind, mode, revision = payload["kind"], payload["mode"], payload["revision"]
    if kind not in ("start", "offer"):
        raise PlanError('plan.kind must be "start".')
    if mode not in ("drill", "walkthrough"):
        raise PlanError('plan.mode must be "walkthrough" or "drill".')
    if type(revision) is not int or not 1 <= revision <= MAX_INTEGER:
        raise PlanError("plan.revision must be a positive integer, such as 1.")
    if kind == "start" and (
        request["intent"] != "ask"
        or request["destination"]["kind"] == "room"
        and guide_endpoint_id not in request["mentions"]
    ):
        raise PlanError("This message is not a request addressed to you, so no guide can start.")

    references: dict[str, NativeSource] = {}
    request_text = request["body"]["text"]
    selector = payload["source"]
    if (
        isinstance(selector, dict)
        and selector.keys() == {"request"}
        and selector["request"] is True
    ):
        if mode == "walkthrough" and _LINK.search(request_text):
            raise PlanError(
                'The user\'s message has a URL, so plan.source must be {"url": "<that URL>"}.'
            )
        source: Object = {
            "kind": "message",
            "messageId": request["messageId"],
            "revision": request["revision"],
        }
    elif isinstance(selector, dict) and selector.keys() == {"url"}:
        source = _external_source(_requested_url(selector["url"], request_text), None, references)
    elif (path := _file_selector(selector)) is not None:
        if files is None or path not in files:
            raise PlanError(
                "plan.source.file must also be listed in sources, with an excerpt copied "
                "exactly from the file."
            )
        source = _external_source(_file_locator(path), files[path][0], references)
    else:
        raise PlanError(_SOURCE_FORMS)

    items = payload["steps"]
    _step_nodes(items, minimum=2 if mode == "drill" else 1)
    default_file = _file_selector(selector) if files is not None else None

    def build_step(value: Object, where: str) -> Object:
        fields = {name: part for name, part in value.items() if name != "children"}
        if files is None:
            step = _step(fields, mode, source, request_text, references, where)
        else:
            step = _file_step(
                fields, mode, source, request_text, references, files, default_file, where
            )
        if "children" in value:
            step["children"] = [
                build_step(child, f"{where}.children[{index}]")
                for index, child in enumerate(value["children"])
            ]
        return step

    steps = [build_step(value, f"plan.steps[{index}]") for index, value in enumerate(items)]
    guide: Object = {
        "kind": kind,
        "mode": mode,
        "guideEndpointId": guide_endpoint_id,
        "planId": _identifier(payload["planId"], "plan.planId"),
        "revision": revision,
        "source": source,
        "steps": steps,
    }
    if kind == "start":
        guide["answersMessageId"] = request["messageId"]
    body = {"text": fallback, "guided": guide}
    if len(json.dumps(body, ensure_ascii=False).encode()) > MAX_BODY - 4096:
        raise PlanError(
            "The guide is larger than one message allows. Shorten the steps or fallback."
        )
    return NativeReply(body, tuple(references.values()))


def _file_selector(value: Any) -> str | None:
    if isinstance(value, dict) and value.keys() == {"file"} and isinstance(value["file"], str):
        return value["file"]
    return None


def _file_locator(path: str) -> str:
    locator = "file:" + path
    if len(locator) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise PlanError("A guide file path is too long or contains control characters.")
    return locator


def _file_step(
    value: Any,
    mode: str,
    source: Object,
    request_text: str,
    references: dict[str, NativeSource],
    files: dict[str, tuple[str, ...]],
    default_file: str | None,
    where: str = "step",
) -> Object:
    path = default_file
    if isinstance(value, dict) and "source" in value:
        path = _file_selector(value["source"])
        if path is None:
            raise PlanError(f'{where}.source must be {{"file": "<path listed in sources>"}}.')
        value = {name: part for name, part in value.items() if name != "source"}
    if path is None or (isinstance(value, dict) and "quote" not in value and path == default_file):
        return _step(value, mode, source, request_text, references, where)
    if path not in files:
        raise PlanError(f"{where}.source.file must also be listed in sources.")
    if "fragment" in value:
        raise PlanError(f"{where}.fragment is only for URL sources.")
    if "quote" not in value:
        raise PlanError(f"{where} names its own source file, so it needs a quote from it.")
    quote = _text(value.get("quote"), f"{where}.quote")
    matched = [excerpt for excerpt in files[path] if quote in excerpt]
    if len(matched) != 1:
        raise PlanError(
            f"{where}.quote must appear in exactly one excerpt given for its file in sources."
        )
    excerpt = matched[0]
    start = excerpt.find(quote)
    if excerpt.find(quote, start + 1) >= 0:
        raise PlanError(f"{where}.quote must appear only once in its excerpt.")
    anchor_source = _external_source(_file_locator(path), excerpt, references)
    step: Object = {
        "stepId": _identifier(value.get("stepId"), f"{where}.stepId"),
        "text": _text(value.get("text"), f"{where}.text"),
    }
    if not value.keys() <= {"stepId", "text", "quote"}:
        extra = value.keys() - {"stepId", "text", "quote"}
        raise PlanError(f"{where} has unsupported {_names(extra)}. {_STEP_FIELDS}")
    step["anchor"] = {
        "source": anchor_source,
        "start": start,
        "end": start + len(quote),
        "quote": quote,
    }
    return step


def _unique_object(fields: list[tuple[str, Any]]) -> Object:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("Duplicate JSON property in guide")
    return result


def bind_native_sources(
    service: SourceBinder,
    topic_id: str,
    sources: tuple[NativeSource, ...],
) -> None:
    """Install the immutable guide data through the trusted workspace writer."""

    for source in sources:
        try:
            service.bind_source(topic_id, source.source_id, source.revision, source.text)
        except sqlite3.IntegrityError as error:
            # An exact retry has the same hash for kind, locator and content. The
            # daemon still checks that the immutable binding remains accessible.
            duplicate = str(error) == (
                "UNIQUE constraint failed: external_sources.topic, "
                "external_sources.id, external_sources.revision"
            )
            if not duplicate:
                raise
