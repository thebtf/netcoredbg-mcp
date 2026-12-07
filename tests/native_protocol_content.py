"""Capture and compare installed prompt/resource content over an open MCP wire.

This module is one component of AC-043-2 (read-only prompt and resource content),
not a qualification of that criterion. It drives ordinary ``prompts/list``,
``prompts/get``, ``resources/list``, ``resources/read`` and
``resources/templates/list`` requests over an already-open
:class:`tests.native_replacement_probe.RecordingWire` peer, keeps every record
bound to the peer's own stdio request id and reply, and compares two captures by
rendered content rather than by catalog name.

Three properties this module does not give up:

* A record that is not byte-equal to a real wire exchange cannot be compared. A
  copied, edited or invented reply fails :func:`verify_capture` instead of
  passing as an observation, and an edit made after binding is refused by
  :func:`compare`.
* A matching prompt or resource *name* is never the observation. Descriptions,
  message roles and boundaries, rendered bodies, refusal payloads, resource value
  and JSON type, and the tool/argument/URI references embedded in the prompt text
  are compared.
* Reference recognition uses the released catalog merged with the candidate's, so
  prose and third-party tool names never become a "missing tool" claim, and a tool
  only the candidate advertises is still read as a reference. Resolution then runs
  against each side's own installed catalog, so a released reference the candidate
  cannot satisfy is a regression and not a name match.

The native legacy route discloses its limits by prepending a fixed notice to the
first message of every rendered prompt. :data:`NOTICE` is that literal text. The
notice is measured, reported and removed by exactly that prefix; the remainder is
compared, the removal is recorded, and acceptance stays withheld while any
reference cannot be satisfied.
"""

from __future__ import annotations

import hashlib
import json
import re

# The exact compatibility notice the native legacy route prepends to message 0.
# Source: host/NetCoreDbg.Mcp.Stateless/LegacyPrompts.cs (NativeLimit).
NOTICE = (
    "Native legacy mode: some UI tools and other commands or arguments may not yet be available. "
    "Check tools/list schemas; Python and native sessions do not share debug state.\n\n"
)

# Documented shape of the four released resources: the prompt guide's own resource
# list plus src/netcoredbg_mcp/server.py. Used only to check that the *released*
# capture still matches its own contract; a deviation is reported as a
# reference-side mismatch, never blamed on the candidate.
RESOURCE_CONTRACT = {
    "debug://breakpoints": "object",
    "debug://output": "text",
    "debug://state": "object",
    "debug://threads": "array",
}

# Realistic argument values for the released prompts that declare arguments. An
# argument this table does not know gets a deterministic placeholder derived from
# its name, so both sides of a comparison send the same request.
PROMPT_ARGUMENTS = {
    "investigate": {"symptom": "NullReferenceException", "app_type": "console"},
    "debug-scenario": {
        "problem": "button click does not save",
        "app_type": "console",
        "file_hint": "MainViewModel.cs",
    },
}

# Selectors and literal signs from the pinned 0.23.17 prompt bodies. Reuse the
# ordinary arity requests where their arguments already select the same row.
INVESTIGATION_PLAYBOOKS = (
    ("null", "NullReferenceException", "NullReferenceException Investigation",
     'add_breakpoint(file="...", line=<assignment_line>)'),
    ("invalid-operation", "InvalidOperationException", "InvalidOperationException Investigation",
     "get_exception_context()"),
    ("cancellation", "OperationCanceledException",
     "TaskCanceledException / OperationCanceledException Investigation", "get_exception_context()"),
    ("dispose", "ObjectDisposedException", "ObjectDisposedException Investigation",
     'add_function_breakpoint(function_name="Dispose")'),
    ("deadlock", "deadlock", "Deadlock Investigation", "get_call_stack(thread_id=<each>)"),
    ("crash", "crash", "App Crash Investigation", "get_output()"),
    ("performance", "slow collection processing", "Performance Issue Investigation",
     'evaluate_expression("collection.Count")'),
)


def prompt_branches():
    """Yield a case ID, ordinary request, line signs and literal tool references."""
    for case, symptom, heading, call in INVESTIGATION_PLAYBOOKS:
        yield (f"investigate/{case}", "investigate", {"symptom": symptom, "app_type": "console"},
               ("App type: console", f"## {heading}"), (call,), ())

    yield ("investigate/keyword-precedence", "investigate", {"symptom": "  CRASH before NULL  "},
           ("App type: gui", "## NullReferenceException Investigation",
            "**GUI app reminder:** App UI is frozen while stopped. Resume after inspecting. "
            "Set breakpoints only after window is visible."),
           ('add_breakpoint(file="...", line=<assignment_line>)',), ("## App Crash Investigation",))

    symptom = {"symptom": "Unexpected arithmetic result"}
    generic = "No specific playbook for this symptom. Follow the general approach:"
    gui = "Interact with UI to reproduce: ui_click, ui_send_keys, etc."
    console = "Let the app run and reproduce the issue."
    yield ("investigate/generic-default-gui", "investigate", symptom,
           ("App type: gui", generic, gui), ("ui_get_window_tree()",), (console,))
    yield ("investigate/generic-console", "investigate", {**symptom, "app_type": "console"},
           ("App type: console", generic, console), ("step_out()",),
           (gui, "Wait for window: ui_get_window_tree()"))

    scenario = PROMPT_ARGUMENTS["debug-scenario"]
    problem = {"problem": scenario["problem"]}
    file_hint = scenario["file_hint"]
    function = 'add_function_breakpoint(function_name="<MethodName>")'
    hinted = f'add_breakpoint(file="{file_hint}", line=<suspected_line>)'
    unhinted = 'add_breakpoint(file="<file.cs>", line=<N>)'
    for app in ("gui", "console"):
        app_args = problem if app == "gui" else {**problem, "app_type": app}
        if app == "gui":
            heading = "## Step 2: Wait for window"
            other = "## Step 3: Run to breakpoint"
            calls = ("ui_get_window_tree()", 'ui_click(automation_id="<trigger_element>")')
        else:
            heading = "## Step 3: Run to breakpoint"
            other = "## Step 2: Wait for window"
            calls = ("continue_execution()",)
        yield (f"debug-scenario/{app}-without-hint", "debug-scenario", app_args,
               (heading,), (*calls, function, unhinted), (other, hinted))
        yield (f"debug-scenario/{app}-with-hint", "debug-scenario", {**app_args, "file_hint": file_hint},
               (heading,), (*calls, hinted), (other, function, unhinted))


# Requests a client makes that must be refused. An unknown name and a non-string
# argument are ordinary client mistakes, not transport failures.
NEGATIVE_PROMPTS = (
    {"label": "unknown-prompt", "name": "not-a-prompt", "arguments": None},
    {"label": "invalid-argument-type", "name": "investigate", "arguments": {"symptom": 5}},
)

FAMILIES = (
    ("prompts/list", "prompts", "name"),
    ("resources/list", "resources", "uri"),
    ("resources/templates/list", "resourceTemplates", "uriTemplate"),
    ("tools/list", "tools", "name"),
)

IDENTITY = re.compile(r"(?<![\w./:_-])([A-Za-z][A-Za-z0-9_-]*)\(")
KEYWORD = re.compile(r"(?<![\w.])([a-z][a-z0-9_]*)\s*=(?!=)")
URI = re.compile(r"(?<![\w/])debug://[A-Za-z0-9_]+")

MAX_PAGES = 1000


# ── canonical encoding ───────────────────────────────────────────────────


def encoded(value):
    """Canonical JSON bytes, so two captures compare by content and not by order."""
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def text_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


# ── catalogs ─────────────────────────────────────────────────────────────


def catalog_view(catalog):
    """Project an installed capture catalog onto the facts comparisons need."""
    prompts = catalog.get("prompts") or {}
    resources = catalog.get("resources") or {}
    templates = catalog.get("resourceTemplates") or {}
    tools = catalog.get("tools") or {}
    for label, family in (
        ("prompts", prompts),
        ("resources", resources),
        ("resourceTemplates", templates),
        ("tools", tools),
    ):
        require(isinstance(family, dict), f"catalog has no {label} mapping")
    return {
        "prompts": {
            name: {
                "description": entry.get("description"),
                "arguments": [
                    {"name": argument.get("name"), "required": argument.get("required") is True}
                    for argument in entry.get("arguments") or []
                ],
            }
            for name, entry in prompts.items()
        },
        "resources": {
            uri: {"name": entry.get("name"), "mimeType": entry.get("mimeType")}
            for uri, entry in resources.items()
        },
        "resourceTemplates": sorted(templates),
        "tools": {
            name: {
                "properties": sorted((entry.get("inputSchema") or {}).get("properties") or {}),
                "required": sorted((entry.get("inputSchema") or {}).get("required") or []),
            }
            for name, entry in tools.items()
        },
    }


def declared_arguments(prompts):
    """Per-prompt argument name → required flag, in declaration order."""
    return {
        name: {
            argument["name"]: argument["required"] is True
            for argument in entry["arguments"]
            if isinstance(argument.get("name"), str)
        }
        for name, entry in prompts.items()
    }


def argument_value(prompt, argument):
    return PROMPT_ARGUMENTS.get(prompt, {}).get(argument, f"<{argument}>")


def prompt_variants(prompts):
    """Ordinary positive and negative requests covering every prompt argument.

    Each prompt gets an argument-less request, one request with an empty argument
    object, one request omitting each required argument in turn, one request with
    exactly the required arguments (which exercises every optional argument's own
    default), one request per optional argument on its own and one request with
    every argument supplied. Branch rows extend those requests before the client
    mistakes in :data:`NEGATIVE_PROMPTS`.
    """
    variants = []
    for name in sorted(prompts):
        arguments = declared_arguments({name: prompts[name]})[name]
        required = sorted(key for key, flag in arguments.items() if flag)
        optional = sorted(key for key, flag in arguments.items() if not flag)
        supplied = {key: argument_value(name, key) for key in required}

        variants.append({"label": f"{name}/omitted", "name": name, "arguments": None})
        for key in required:
            variants.append(
                {
                    "label": f"{name}/missing:{key}",
                    "name": name,
                    "arguments": {k: v for k, v in supplied.items() if k != key},
                }
            )
        variants.append({"label": f"{name}/empty", "name": name, "arguments": {}})
        if required:
            variants.append(
                {"label": f"{name}/required-only", "name": name, "arguments": dict(supplied)}
            )
        for key in optional:
            variants.append(
                {
                    "label": f"{name}/supplied:{key}",
                    "name": name,
                    "arguments": {**supplied, key: argument_value(name, key)},
                }
            )
        if arguments:
            variants.append(
                {
                    "label": f"{name}/all-arguments",
                    "name": name,
                    "arguments": {key: argument_value(name, key) for key in sorted(arguments)},
                }
            )
    for case, name, arguments, _, _, _ in prompt_branches():
        if name in prompts:
            variants.append({"label": case, "name": name, "arguments": arguments})
    for negative in NEGATIVE_PROMPTS:
        variants.append(dict(negative))
    return deduplicated(variants)


def variant_identity(variant):
    """The request a variant produces, which is what it actually covers."""
    return encoded(prompt_request(variant)["params"])


def deduplicated(variants):
    """Drop variants whose request another variant already makes.

    With one optional argument, "supply every argument" and "supply that optional
    argument" are the same request; keeping both would ask the peer the same thing
    twice and make a duplicate look like extra coverage.
    """
    seen = set()
    kept = []
    for variant in variants:
        identity = variant_identity(variant)
        if identity in seen:
            continue
        seen.add(identity)
        kept.append(variant)
    return kept


def label_by_request(prompts):
    """Map each variant's own request to the label that variant carries."""
    return {
        variant_identity(variant): variant["label"]
        for variant in prompt_variants(prompts)
    }


def prompt_request(variant):
    params = {"name": variant["name"]}
    if variant["arguments"] is not None:
        params["arguments"] = dict(variant["arguments"])
    return {"method": "prompts/get", "params": params}


# ── capture over an open peer ────────────────────────────────────────────


async def list_family(wire, method, field, key):
    """Page one list request to exhaustion, keeping every raw exchange."""
    params = {}
    entries = {}
    pages = []
    cursors = set()
    exchanges = []
    while True:
        exchange = await wire.call(method, params)
        response = exchange["response"]
        require("result" in response, f"{method} failed: {response.get('error')}")
        result = response["result"]
        batch = result.get(field)
        require(isinstance(batch, list), f"{method} returned no {field} list")
        exchanges.append(exchange)
        pages.append(len(batch))
        for entry in batch:
            identity = entry.get(key)
            require(
                isinstance(identity, str) and identity not in entries,
                f"{method} returned an invalid or duplicate {field} identity",
            )
            entries[identity] = entry
        cursor = result.get("nextCursor")
        if cursor is None:
            break
        require(
            isinstance(cursor, str) and cursor not in cursors and len(pages) < MAX_PAGES,
            f"{method} returned an unusable cursor",
        )
        cursors.add(cursor)
        params = {"cursor": cursor}
    return {"order": list(entries), "pages": pages, "entries": entries, "exchanges": exchanges}


def observed_catalog(lists):
    """The catalog a peer just listed, in the shape :func:`catalog_view` accepts."""
    return {
        "prompts": lists["prompts"]["entries"],
        "resources": lists["resources"]["entries"],
        "resourceTemplates": {
            uri: {"uriTemplate": uri} for uri in lists["resourceTemplates"]["entries"]
        },
        "tools": lists["tools"]["entries"],
    }


async def capture(wire, catalog):
    """Drive prompts and resources over an open peer and record the raw exchanges.

    ``wire`` is an already-initialized
    :class:`tests.native_replacement_probe.RecordingWire`; ``catalog`` is the
    catalog that peer reported (``capture()["catalog"]``). All four list requests
    are re-issued here, so the supplied catalog is checked against the same peer
    and every fact compared later is bound to a real exchange. Nothing here
    spawns a process, imports a server, or registers a client.
    """
    require(isinstance(catalog, dict), "capture needs the peer's observed catalog")
    lists = {}
    for method, field, key in FAMILIES:
        lists[field] = await list_family(wire, method, field, key)
    listed = catalog_view(observed_catalog(lists))
    declared = catalog_view(catalog)
    for family in ("prompts", "resources", "resourceTemplates", "tools"):
        require(
            digest(declared[family]) == digest(listed[family]),
            f"supplied catalog disagrees with the {family} this peer lists",
        )

    record = {"catalog": declared, "lists": lists, "prompts": [], "resources": []}
    for variant in prompt_variants(declared["prompts"]):
        request = prompt_request(variant)
        exchange = await wire.call(request["method"], request["params"])
        record["prompts"].append(
            {
                "label": variant["label"],
                "name": variant["name"],
                "params": request["params"],
                "request": exchange["request"],
                "response": exchange["response"],
            }
        )
    for uri in catalog_order(lists, "resources"):
        exchange = await wire.call("resources/read", {"uri": uri})
        record["resources"].append(
            {"uri": uri, "request": exchange["request"], "response": exchange["response"]}
        )
    return record


def catalog_order(lists, family):
    record = lists.get(family)
    require(isinstance(record, dict), f"capture has no {family} list record")
    return list(record["order"])


# ── binding to the peer's own wire frames ────────────────────────────────


def exchanges_of(record):
    """Every request/reply pair the capture kept, list requests first."""
    found = []
    lists = record.get("lists") or {}
    for family in ("prompts", "resources", "resourceTemplates", "tools"):
        found.extend((lists.get(family) or {}).get("exchanges") or [])
    found.extend(record.get("prompts") or [])
    found.extend(record.get("resources") or [])
    return found


def record_identity(item):
    """Identity of one record, derived from its own wire request and nothing else.

    A stored ``label``, ``name`` or ``uri`` is a claim; the request is the
    observation. Comparison uses this, so relabeling a record cannot make it stand
    for a different obligation.
    """
    request = item["request"]
    method = request.get("method")
    params = request.get("params") or {}
    if method == "prompts/get":
        require(isinstance(params.get("name"), str), "prompts/get without a string name")
        return {"kind": "prompt", "name": params["name"], "params": params}
    if method == "resources/read":
        require(isinstance(params.get("uri"), str), "resources/read without a string uri")
        return {"kind": "resource", "uri": params["uri"], "params": params}
    raise ValueError(f"content record carries an unexpected method {method!r}")


def catalog_of(record):
    """The catalog this capture actually listed, rebuilt from its list exchanges."""
    lists = record.get("lists") or {}
    for family in ("prompts", "resources", "resourceTemplates", "tools"):
        entries = (lists.get(family) or {}).get("exchanges") or []
        require(entries, f"capture has no {family} list exchange")
    return catalog_view(observed_catalog(lists))


def binding_of(record):
    """Digest of everything a comparison reads: exchanges, claims and the stored catalog.

    The listed catalog is not a separate field here: it is rebuilt from the list
    exchanges, which are already in ``records``, so editing a listing already
    changes this digest. ``stored_catalog`` is added because it is a claim the
    comparison trusts, not a value it can re-derive.
    """
    return digest(
        {
            "records": [
                {
                    "request": item["request"],
                    "response": item["response"],
                    "claims": {
                        key: item[key]
                        for key in ("label", "name", "uri", "params")
                        if key in item
                    },
                }
                for item in exchanges_of(record)
            ],
            "stored_catalog": record.get("catalog"),
        }
    )


def verify_capture(record, wire):
    """Ground a capture in the peer's own frames before it may be compared.

    Three things are enforced, in this order:

    1. Every record's request and reply are byte-equal to a real exchange on the
       peer, correlated by the peer's own request id.
    2. Every record's identity comes from its request, and the record's own claim
       agrees with it, so relabeling cannot attach a reply to another obligation.
    3. The prompts and resources the record claims to cover are exactly what the
       capture's own listed catalog calls for, so a variant, URI or catalog entry
       can neither be dropped nor added to make the report look complete.

    On success the record is stamped with its binding, which :func:`compare`
    requires; an edit made afterwards changes the binding and is refused there.
    """
    by_id = {}
    for exchange in wire:
        key = exchange["request"].get("id")
        require(type(key) is int, "wire exchange without an integer request id")
        require(key not in by_id, "duplicate wire request id")
        by_id[key] = exchange
    require(bool(by_id), "the peer recorded no exchanges")
    seen = set()
    for item in exchanges_of(record):
        request, response = item["request"], item["response"]
        key = request.get("id")
        label = item.get("label") or item.get("uri") or request.get("method")
        require(type(key) is int, f"{label} has no integer request id")
        require(key not in seen, f"capture reused request id {key} for {label}")
        seen.add(key)
        require(key in by_id, f"capture record {label} is missing from the raw wire")
        source = by_id[key]
        require(
            encoded(request) == encoded(source["request"]),
            f"capture record {label} request is not the raw wire request",
        )
        require(
            encoded(response) == encoded(source["response"]),
            f"capture record {label} reply is not the raw wire reply",
        )
        require(
            type(response.get("id")) is int and response["id"] == key,
            f"capture record {label} replies to a different request",
        )
        require(
            request.get("jsonrpc") == "2.0" and response.get("jsonrpc") == "2.0",
            f"capture record {label} is not a JSON-RPC exchange",
        )

    listed = catalog_of(record)
    stored = record.get("catalog")
    require(
        isinstance(stored, dict) and digest(stored) == digest(listed),
        "capture catalog is not the catalog its own list exchanges report",
    )

    for item in record["prompts"]:
        identity = record_identity(item)
        require(identity["kind"] == "prompt", f"{item['label']} is not a prompts/get record")
        require(
            item.get("name") == identity["name"],
            f"prompt record {item['label']} claims a name its request does not ask for",
        )
        require(
            encoded(item.get("params")) == encoded(identity["params"]),
            f"prompt record {item['label']} claims params its request does not carry",
        )
        expected_label = label_by_request(listed["prompts"]).get(encoded(identity["params"]))
        require(
            expected_label is not None and item.get("label") == expected_label,
            f"prompt record {item['label']} does not carry the label its request produces "
            f"({expected_label})",
        )

    for item in record["resources"]:
        identity = record_identity(item)
        require(identity["kind"] == "resource", f"{item['uri']} is not a resources/read record")
        require(
            item.get("uri") == identity["uri"],
            f"resource record {item['uri']} claims a uri its request does not read",
        )

    expected_prompts = sorted(
        (
            variant["name"],
            encoded(prompt_request(variant)["params"]),
        )
        for variant in prompt_variants(listed["prompts"])
    )
    claimed_prompts = sorted(
        (record_identity(item)["name"], encoded(record_identity(item)["params"]))
        for item in record["prompts"]
    )
    require(
        claimed_prompts == expected_prompts,
        "the capture's prompt requests are not exactly the variants its own catalog calls for; "
        "a dropped, duplicated or substituted request cannot stand for another obligation",
    )
    expected_resources = catalog_order(record["lists"], "resources")
    claimed_resources = [record_identity(item)["uri"] for item in record["resources"]]
    require(
        claimed_resources == expected_resources,
        "the capture does not read exactly the resources its own listing advertises",
    )

    used = binding_of(record)
    record["binding"] = used
    record["catalog_sha256"] = digest(listed)
    return used


def require_bound(record, label):
    require(isinstance(record, dict), f"{label} capture is not a mapping")
    binding = record.get("binding")
    require(
        isinstance(binding, str) and len(binding) == 64,
        f"{label} capture was never bound to a wire",
    )
    require(
        binding == binding_of(record),
        f"{label} capture changed after it was bound; capture it again from the peer",
    )


# ── references embedded in the prompt text ───────────────────────────────


def balanced_argument(text, start):
    """The text between the parenthesis at ``start`` and its matching close."""
    depth = 0
    for index in range(start, len(text)):
        character = text[index]
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1 : index]
    return text[start + 1 :]


def call_sites(text):
    """Bare ``identifier(...)`` call sites, in text order.

    Only a bare identifier immediately followed by ``(`` is prompt syntax for a
    call. A member call (``customer.Name(``), a path, or a URI is not, and a name
    without the call parenthesis is a mention rather than a reference.
    """
    found = []
    for match in IDENTITY.finditer(text):
        body = balanced_argument(text, match.end() - 1)
        found.append(
            {
                "name": match.group(1),
                "call": text[match.start() : match.end() + len(body) + 1],
                "arguments": sorted(set(KEYWORD.findall(body))),
            }
        )
    return found


def references(text, catalog):
    """Classify each call site and every debug URI in one rendered body.

    Recognition uses one catalog: the released catalog for the released text, the
    installed catalog for the candidate's. A name absent from that catalog is
    ``unrecognised`` — prose, a third-party tool, or a client-side helper such as
    ``send_request`` — and carries no claim in either direction. Classification and
    resolution therefore never collapse into the same test, so a name that exists
    with the wrong arguments stays a resolved name with missing arguments.
    """
    found = []
    for site in call_sites(text):
        for kind, family in (("tool", "tools"), ("prompt", "prompts")):
            if site["name"] in catalog[family]:
                found.append(
                    {
                        "kind": kind,
                        "name": site["name"],
                        "arguments": site["arguments"],
                        "call": site["call"],
                    }
                )
                break
        else:
            found.append(
                {
                    "kind": "unrecognised",
                    "name": site["name"],
                    "arguments": site["arguments"],
                    "call": site["call"],
                }
            )
    for uri in URI.findall(text):
        found.append(
            {
                "kind": "resource" if uri in catalog["resources"] else "unrecognised",
                "name": uri,
                "arguments": [],
                "call": uri,
            }
        )
    return found


def reference_key(entry):
    if entry["kind"] in ("tool", "prompt"):
        return f"{entry['kind']}:{entry['name']}({','.join(entry['arguments'])})"
    return f"{entry['kind']}:{entry['name']}"


def reference_index(renders, catalog):
    index = {"tool": {}, "prompt": {}, "resource": {}, "unrecognised": {}}
    for render in renders:
        for entry in references(render["text"], catalog):
            record = index[entry["kind"]].setdefault(
                reference_key(entry),
                {
                    "kind": entry["kind"],
                    "name": entry["name"],
                    "arguments": list(entry["arguments"]),
                    "sources": [],
                },
            )
            if render["source"] not in record["sources"]:
                record["sources"].append(render["source"])
    return index


def resolve(entry, view):
    """Where one reference stands against one installed catalog.

    Name absence and argument absence are reported separately, because a missing
    tool and a renamed argument are different defects and only the first means the
    reference does not exist.
    """
    if entry["kind"] == "resource":
        return {
            "name_missing": entry["name"] not in view["resources"],
            "missing_arguments": [],
        }
    family = view["tools"] if entry["kind"] == "tool" else view["prompts"]
    declared = family.get(entry["name"])
    if declared is None:
        return {"name_missing": True, "missing_arguments": []}
    properties = declared.get("properties")
    if properties is None:
        properties = [item["name"] for item in declared.get("arguments") or []]
    return {
        "name_missing": False,
        "missing_arguments": [item for item in entry["arguments"] if item not in properties],
    }


# ── compatibility notice ─────────────────────────────────────────────────


def strip_notice(text, notice=NOTICE):
    """Measure the exactly-known prefix, if it is present, and return what it hides."""
    present = text.startswith(notice)
    common = 0
    for left, right in zip(text, notice):
        if left != right:
            break
        common += 1
    body = text[len(notice) :] if present else text
    return {
        "present": present,
        "known_prefix": present,
        "matched_prefix_length": common,
        "notice_length": len(notice),
        "text_sha256": text_digest(text),
        "body_sha256": text_digest(body),
        "body": body,
    }


def measure_notice(text, notice=NOTICE):
    """Notice facts for a message that must not carry the notice at all."""
    return {
        "present": text.startswith(notice),
        "known_prefix": False,
        "matched_prefix_length": 0,
        "notice_length": len(notice),
        "text_sha256": text_digest(text),
        "body_sha256": text_digest(text),
        "body": text,
    }


# ── normalization ────────────────────────────────────────────────────────


def json_type(text):
    """The JSON value type a resource body carries, keeping text and empty bodies apart."""
    if not isinstance(text, str):
        return "absent"
    if text == "":
        return "text"
    try:
        value = json.loads(text)
    except ValueError:
        return "text"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return "text"


def value_digest(text):
    """Digest of the body's *value*: JSON-equal bodies agree regardless of whitespace."""
    if not isinstance(text, str):
        return None
    try:
        return digest(json.loads(text))
    except ValueError:
        return text_digest(text)


def rendered(record, notice=NOTICE):
    """Normalize a capture into per-request facts that comparison can use.

    Prompt bodies keep their literal text. Where the exact notice is present it is
    measured and removed for body comparison, and the record says so. A text that
    merely resembles the notice keeps every character it had.
    """
    prompts = []
    for item in record["prompts"]:
        identity = record_identity(item)
        response = item["response"]
        entry = {
            "label": item.get("label"),
            "name": identity["name"],
            "params": identity["params"],
            "key": f"prompt:{identity['name']}?{json.dumps(identity['params'].get('arguments'), sort_keys=True, ensure_ascii=False)}",
            "request": item["request"],
            "response": response,
            "notice": None,
            "messages": [],
            "error": None,
            "description": None,
        }
        if "error" in response:
            entry["error"] = response["error"]
        else:
            result = response.get("result") or {}
            entry["description"] = result.get("description")
            for position, message in enumerate(result.get("messages") or []):
                content = message.get("content") or {}
                text = content.get("text")
                text = text if isinstance(text, str) else ""
                measured = (
                    strip_notice(text, notice) if position == 0 else measure_notice(text, notice)
                )
                if position == 0:
                    entry["notice"] = measured
                entry["messages"].append(
                    {
                        "role": message.get("role"),
                        "content_type": content.get("type"),
                        "text": text,
                        "body": measured["body"],
                        "notice_present": measured["present"],
                        "text_sha256": measured["text_sha256"],
                        "body_sha256": measured["body_sha256"],
                    }
                )
        prompts.append(entry)

    resources = []
    for item in record["resources"]:
        identity = record_identity(item)
        response = item["response"]
        entry = {
            "uri": identity["uri"],
            "key": f"resource:{identity['uri']}",
            "request": item["request"],
            "response": response,
            "contents": [],
            "error": None,
        }
        if "error" in response:
            entry["error"] = response["error"]
        else:
            for content in (response.get("result") or {}).get("contents") or []:
                text = content.get("text")
                entry["contents"].append(
                    {
                        "uri": content.get("uri"),
                        "mimeType": content.get("mimeType"),
                        "text": text if isinstance(text, str) else None,
                        "text_sha256": text_digest(text) if isinstance(text, str) else None,
                        "json_type": json_type(text),
                        "value_sha256": value_digest(text),
                    }
                )
        resources.append(entry)

    templates = record["lists"]["resourceTemplates"]
    return {
        "prompts": prompts,
        "resources": resources,
        "templates": {
            "order": list(templates["order"]),
            "pages": list(templates["pages"]),
            "entries": {name: digest(entry) for name, entry in templates["entries"].items()},
        },
    }


# ── comparison ───────────────────────────────────────────────────────────


# Deliberate guide corrections: #470 describes DAP continue; the other spellings
# come from the installed tool schemas and get_scopes' actual response fields.
GUIDE_CORRECTIONS = (
    ("continue-all-threads", "continue_execution(thread_id=current) to resume only that thread",
     "continue_execution(thread_id=current) requests that the adapter resumes all threads; thread_id selects the active thread."),
    ("get-variables-argument", "get_variables(ref=", "get_variables(variables_reference="),
    ("set-variable-argument", "set_variable(ref=", "set_variable(variables_reference="),
    ("fresh-scope-value", "new_scopes[0].ref", 'new_scopes["data"][0]["variablesReference"]'),
    ("realize-item-argument", 'ui_realize_virtualized_item(container_automation_id="VirtList", property=',
     'ui_realize_virtualized_item(container_automation_id="VirtList", prop_name='),
    ("realize-item-example", 'container_automation_id="CueDataGrid",\n    property="AutomationId"',
     'container_automation_id="CueDataGrid",\n    prop_name="AutomationId"'),
)


GUI_FALLBACK_OLD = (
    "If FlaUIBridge.exe is available, interactions use FlaUI (UIA3) for reliable\n"
    "access to WPF patterns (SelectionItem, ExpandCollapse, Value). Without it,\n"
    "pywinauto is used as fallback — works for most controls."
)
GUI_FALLBACK_NEW = (
    "If FlaUIBridge.exe is available, interactions use FlaUI (UIA3) for reliable\n"
    "access to WPF patterns (SelectionItem, ExpandCollapse, Value). Without the bridge,\n"
    "supported operations can use native Windows UI Automation. Tools that need the\n"
    "bridge refuse the request when it is unavailable."
)

EXCEPTION_OUTPUT_OLD = "\nReturns exception info + call stack + local variables + recent output in ONE call.\n"
EXCEPTION_OUTPUT_NEW = (
    "\nReturns exception info + call stack + local variables in one call. "
    "Use `get_output_tail(lines=30)` for recent output.\n"
)

INVESTIGATE_OUTPUT_OLD = (
    "\nThis returns exception info + call stack + variables + recent output.\n",
    "\nThis returns exception info + call stack + variables + recent output in ONE call.\n",
)

INVESTIGATE_CRASH_OLD = '''### Step 1: Catch everything
```
configure_exceptions(filters=["all"])
start_debug(program="...", build_project="...")
```

### Step 2: Reproduce the crash
If GUI app: interact with UI to trigger crash path.
If console: let it run — exception will be caught.'''
INVESTIGATE_CRASH_NEW = '''### Step 1: Start and configure the debug session
```
start_debug(program="...", build_project="...", stop_at_entry=True)
configure_exceptions(filters=["all"])
```

### Step 2: Reproduce the crash
```
continue_execution()
```
If the crash needs GUI input, reproduce it after resuming.'''


INVESTIGATE_NULL_HEADING = "## NullReferenceException Investigation\n"
INVESTIGATE_NULL_OLD = '''### Step 5: Verify fix
```
set_variable(variables_reference=..., name="suspect", value="new object()")
continue_execution()
# If it works → confirms the null was the issue
```'''
INVESTIGATE_NULL_NEW = '''### Step 5: Verify fix
Fix the assignment that produced null, or handle null before the dereference if null is valid.
Save the source. Make sure the debug launch has `build_project` set.
Remove the diagnostic breakpoint if you no longer need it.
```
restart_debug(rebuild=True)
continue_execution()  # if the debugger stops
```
Use the same input. Confirm the formerly failing operation completes and produces the expected result.'''

INVESTIGATE_QUERY_OLD = '''
evaluate_expression("query.ToQueryString()")  # N+1 query?
```'''
INVESTIGATE_QUERY_NEW = '''
```

For an EF Core query, assign `var sql = query.ToQueryString();` in the app.
Break on the next line and read the `sql` local with `get_variables`.
This shows the SQL for one query. Count executed commands separately when investigating N+1 queries.'''


def explained_body_changes(released, candidate, *, prompt_name=None, message_index=None):
    if released == candidate:
        return []
    if prompt_name == "debug-exception" and message_index == 2:
        if released.count(EXCEPTION_OUTPUT_OLD) == 1 and released.replace(EXCEPTION_OUTPUT_OLD, EXCEPTION_OUTPUT_NEW) == candidate:
            return ["exception-output-tail"]
        return None
    applied = []
    if prompt_name == "debug-gui" and message_index == 0 and released.count(GUI_FALLBACK_OLD) == 1:
        released = released.replace(GUI_FALLBACK_OLD, GUI_FALLBACK_NEW)
        applied.append("native-gui-fallback")
    if prompt_name == "investigate" and message_index == 0:
        if released.count(INVESTIGATE_QUERY_OLD) == 1:
            released = released.replace(INVESTIGATE_QUERY_OLD, INVESTIGATE_QUERY_NEW)
            applied.append("investigate-read-compiled-query-sql")
        if released.count(INVESTIGATE_CRASH_OLD) == 1:
            released = released.replace(INVESTIGATE_CRASH_OLD, INVESTIGATE_CRASH_NEW)
            applied.append("investigate-crash-launch-first")
        for old in INVESTIGATE_OUTPUT_OLD:
            if released.count(old) == 1:
                released = released.replace(old, EXCEPTION_OUTPUT_NEW)
                applied.append("investigate-output-tail")
                break
    for label, old, new in GUIDE_CORRECTIONS:
        if old in released:
            released = released.replace(old, new)
            applied.append(label)
    if (prompt_name == "investigate" and message_index == 0 and INVESTIGATE_NULL_NEW in candidate
            and released.count(INVESTIGATE_NULL_HEADING) == 1):
        prefix, heading, rest = released.partition(INVESTIGATE_NULL_HEADING)
        branch, separator, suffix = rest.partition("\n## ")
        if branch.count(INVESTIGATE_NULL_OLD) == 1:
            released = prefix + heading + branch.replace(INVESTIGATE_NULL_OLD, INVESTIGATE_NULL_NEW) + separator + suffix
            applied.append("investigate-null-source-repair")
    return applied if released == candidate else None


def observe_prompt_branch(entry, catalog, required_lines, expected_calls, forbidden_lines):
    """Read branch signs and selected references from one wire-bound render."""
    if entry is None:
        return {"findings": ["no response to this request"]}
    observation = {"requestId": entry["request"]["id"], "label": entry["label"],
                   "references": [], "findings": []}
    findings = observation["findings"]
    if entry["error"] is not None:
        findings.append(f"render refused: {entry['error']}")
        return observation
    messages = entry["messages"]
    if len(messages) != 1 or (messages[0]["role"], messages[0]["content_type"]) != ("user", "text"):
        findings.append("expected exactly one user text message")
        return observation

    message = messages[0]
    text = message["body"]
    observation["bodySha256"] = message["body_sha256"]
    lines = set(text.splitlines())
    observation["signs"] = [line for line in required_lines if line in lines]
    findings.extend(f"missing line: {line}" for line in required_lines if line not in lines)
    findings.extend(f"unexpected line: {line}" for line in forbidden_lines if line in lines)
    selected = {entry["call"]: entry for entry in references(text, catalog)
                if entry["call"] in expected_calls}
    for call in expected_calls:
        entry = selected.get(call)
        if entry is None:
            findings.append(f"missing reference: {call}")
        elif entry["kind"] != "tool":
            findings.append(f"reference is not a published tool: {call}")
        else:
            resolution = resolve(entry, catalog)
            observation["references"].append({**entry, **resolution})
            if resolution["missing_arguments"]:
                findings.append(f"reference uses unpublished arguments: {call}")
    return observation


def compare_prompt_branches(left, right, reference_catalog, candidate_catalog, findings):
    """Index branch renders for later aggregation without executing their examples.

    Keep comparison.json with the raw capture and frames. Reuse an earlier
    tool-effect observation only when its original render and following call
    cover the same published example. A supported reference alone is render evidence.
    """
    peers = {
        "reference": ({encoded(entry["params"]): entry for entry in left}, reference_catalog),
        "candidate": ({encoded(entry["params"]): entry for entry in right}, candidate_catalog),
    }
    report = {}
    for case, name, arguments, lines, calls, forbidden in prompt_branches():
        params = {"name": name, "arguments": arguments}
        row = report[case] = {"params": params}
        for side, (entries, catalog) in peers.items():
            row[side] = observe_prompt_branch(entries.get(encoded(params)), catalog, lines, calls, forbidden)
            findings.extend(f"{case} {side}: {issue}" for issue in row[side]["findings"])
    return report


def compare(reference, candidate, notice=NOTICE, *, check_branches=False):
    """Compare two bound captures by content and return a report with its verdict.

    ``complete`` is withheld while any prompt reference cannot be satisfied by the
    candidate's installed catalog, while any prompt body, description, role
    boundary, refusal reply, resource value or resource type differs, or while the
    compatibility notice is unaccounted for. Installed comparisons also enable
    check_branches to check the matrix against both peers' catalog and exact replies.
    The notice is never dropped silently:
    either the exact documented prefix is found and recorded, or the report says it
    is absent or altered.
    """
    require_bound(reference, "reference")
    require_bound(candidate, "candidate")
    left = rendered(reference, notice)
    right = rendered(candidate, notice)
    findings = []
    report = {
        "prompts": [],
        "resources": [],
        "templates": None,
        "references": None,
        "notice": None,
        "findings": findings,
        "complete": False,
    }

    left_catalog = catalog_of(reference)
    right_catalog = catalog_of(candidate)
    missing = sorted(set(left_catalog["prompts"]) - set(right_catalog["prompts"]))
    extra = sorted(set(right_catalog["prompts"]) - set(left_catalog["prompts"]))
    if missing:
        findings.append(f"candidate omits prompts: {missing}")
    if extra:
        findings.append(f"candidate adds prompts: {extra}")

    by_key = {entry["key"]: entry for entry in right["prompts"]}
    notices = []
    for expected in left["prompts"]:
        label = expected["label"]
        actual = by_key.get(expected["key"])
        row = {
            "label": label,
            "key": expected["key"],
            "name": expected["name"],
            "params": expected["params"],
            "present": actual is not None,
            "description_match": False,
            "roles": None,
            "boundary_match": False,
            "body_match": False,
            "notice": None,
            "error": None,
            "content_types": None,
        }
        report["prompts"].append(row)
        if actual is None:
            findings.append(
                f"{expected['key']}: candidate never answered this request"
            )
            continue
        row["description_match"] = actual["description"] == expected["description"]
        if not row["description_match"]:
            findings.append(f"{expected['key']}: description differs")
        if expected["error"] or actual["error"]:
            before, after = expected["error"], actual["error"]
            row["error"] = {"reference": before, "candidate": after}
            same = before is not None and after is not None and encoded(before) == encoded(after)
            empty = not expected["messages"] and not actual["messages"]
            row["boundary_match"] = same and empty
            row["body_match"] = row["boundary_match"]
            if not row["body_match"]:
                findings.append(f"{expected['key']}: refusal reply differs: {row['error']}")
            continue
        row["roles"] = [message["role"] for message in actual["messages"]]
        row["content_types"] = [message["content_type"] for message in actual["messages"]]
        row["boundary_match"] = len(expected["messages"]) == len(actual["messages"]) and [
            message["role"] for message in expected["messages"]
        ] == row["roles"]
        if not row["boundary_match"]:
            findings.append(f"{expected['key']}: message count or roles differ")
        measured = actual["notice"] or measure_notice("", notice)
        row["notice"] = {
            "present": measured["present"],
            "known_prefix": measured["known_prefix"],
            "matched_prefix_length": measured["matched_prefix_length"],
            "notice_length": measured["notice_length"],
        }
        notices.append(row["notice"])
        pairs = list(zip(expected["messages"], actual["messages"]))
        row["body_match"] = row["boundary_match"] and bool(pairs) and all(
            before["body_sha256"] == after["body_sha256"] for before, after in pairs
        )
        if not row["body_match"]:
            changed = [
                position
                for position, (before, after) in enumerate(pairs)
                if before["body_sha256"] != after["body_sha256"]
            ]
            explained = {
                i: explained_body_changes(pairs[i][0]["body"], pairs[i][1]["body"],
                                          prompt_name=expected["name"], message_index=i)
                for i in changed
            }
            if row["boundary_match"] and changed and all(explained.values()):
                row["documentedBodyChanges"] = list(explained.values())
            else:
                findings.append(f"{expected['key']}: rendered body differs at messages {changed}")
        row["content_types_match"] = row["content_types"] == [
            message["content_type"] for message in expected["messages"]
        ]
        if not row["content_types_match"]:
            findings.append(
                f"{expected['key']}: message content types differ {row['content_types']}"
            )
            row["body_match"] = False
        if any(message["notice_present"] for message in actual["messages"][1:]):
            findings.append(f"{expected['key']}: compatibility notice outside message 0")
            row["body_match"] = False

    rendered_count = sum(1 for row in report["prompts"] if row["present"] and row["error"] is None)
    expected_notices = sum(
        1 for expected in left["prompts"] if not expected["error"] and expected["messages"]
    )
    report["notice"] = {
        "known_prefix": notice,
        "known_length": len(notice),
        "occurrences": sum(1 for value in notices if value["present"]),
        "candidate_renders": rendered_count,
        "expected_occurrences": expected_notices,
        "absent": sum(1 for value in notices if not value["present"]),
        "altered_prefix_lengths": sorted(
            {
                value["matched_prefix_length"]
                for value in notices
                if not value["present"] and value["matched_prefix_length"] > 0
            }
        ),
        "applied": any(value["present"] for value in notices),
    }
    if rendered_count == 0:
        findings.append(
            "candidate rendered no prompt body, so the compatibility notice cannot be accounted for"
        )
    if report["notice"]["altered_prefix_lengths"]:
        findings.append(
            "candidate message 0 begins with a truncated or altered copy of the known notice "
            f"(longest matching prefix {report['notice']['altered_prefix_lengths']} of "
            f"{len(notice)}); it was not stripped and the body is compared literally"
        )

    if check_branches:
        report["promptBranches"] = compare_prompt_branches(
            left["prompts"], right["prompts"], left_catalog, right_catalog, findings
        )
    report["resources"] = compare_resources(left["resources"], right["resources"], findings)
    report["templates"] = compare_templates(left["templates"], right["templates"], findings)
    report["references"] = compare_references(left, right, left_catalog, right_catalog)
    for bucket in ("candidate_regressions", "candidate_new_references", "released_unresolved"):
        blocking = sorted(
            key for key, entry in report["references"][bucket].items() if entry["blocks"]
        )
        if blocking:
            findings.append(f"{bucket}: {blocking}")

    report["complete"] = not findings
    return report


def compare_resources(expected, actual, findings):
    by_key = {entry["key"]: entry for entry in actual}
    rows = []
    for reference in expected:
        uri = reference["uri"]
        candidate = by_key.get(reference["key"])
        row = {
            "uri": uri,
            "present": candidate is not None,
            "error": None,
            "uri_match": False,
            "mimeType": None,
            "mimeType_match": False,
            "type": None,
            "type_match": False,
            "value_match": False,
            "contract": RESOURCE_CONTRACT.get(uri),
            "contract_match": None,
            "sample": None,
        }
        rows.append(row)
        if candidate is None:
            findings.append(f"resource {uri}: candidate never answered resources/read")
            continue
        if reference["error"] or candidate["error"]:
            row["error"] = {"reference": reference["error"], "candidate": candidate["error"]}
            # The thread list needs a live DAP session. An identical idle rejection
            # is error parity here, never evidence for a successful active read.
            row["matchedIdleRefusal"] = (uri == "debug://threads" and reference["error"] == candidate["error"] == {
                "code": 0, "message": "Error reading resource debug://threads: DAP client not running"})
            if not row["matchedIdleRefusal"]:
                findings.append(f"resource {uri}: read refused: {row['error']}")
            continue
        before_contents = reference["contents"]
        after_contents = candidate["contents"]
        row["mimeType"] = {
            "reference": [item["mimeType"] for item in before_contents],
            "candidate": [item["mimeType"] for item in after_contents],
        }
        if len(before_contents) != 1 or len(after_contents) != 1:
            findings.append(f"resource {uri}: expected exactly one content item")
            continue
        before, after = before_contents[0], after_contents[0]
        row["uri_match"] = after["uri"] == before["uri"] == uri
        if not row["uri_match"]:
            findings.append(f"resource {uri}: content uri differs {after['uri']!r}")
        row["mimeType_match"] = after["mimeType"] == before["mimeType"]
        if not row["mimeType_match"]:
            findings.append(f"resource {uri}: mimeType differs {row['mimeType']}")
        row["type"] = {"reference": before["json_type"], "candidate": after["json_type"]}
        row["type_match"] = before["json_type"] == after["json_type"]
        if not row["type_match"]:
            findings.append(f"resource {uri}: body type differs {row['type']}")
        row["value_match"] = before["value_sha256"] == after["value_sha256"]
        if not row["value_match"]:
            findings.append(f"resource {uri}: body value differs")
        if row["contract"] is not None:
            row["contract_match"] = before["json_type"] == row["contract"]
            if not row["contract_match"]:
                findings.append(
                    f"resource {uri}: released body is {before['json_type']}, "
                    f"documented contract is {row['contract']}"
                )
        row["sample"] = {"reference": before["text"], "candidate": after["text"]}
    declared = {entry["key"] for entry in expected}
    for key in sorted(set(by_key) - declared):
        findings.append(f"candidate answered a resource the reference never read: {key}")
    return rows


def compare_templates(expected, actual, findings):
    row = {
        "reference": list(expected["order"]),
        "candidate": list(actual["order"]),
        "empty": not expected["order"] and not actual["order"],
        "entries": {"reference": expected["entries"], "candidate": actual["entries"]},
    }
    if row["reference"] != row["candidate"]:
        findings.append(f"resource templates differ: {row['reference']} / {row['candidate']}")
    if not row["empty"]:
        findings.append(
            "a resource template was advertised; the released contract advertises none, so "
            "this needs an explicit contract change before it can be accepted"
        )
    return row


def compare_references(left, right, reference_catalog, candidate_catalog):
    """Resolve prompt references against the released and the installed catalogs.

    Each side is classified against its own catalog, so prose and third-party tool
    names never become a "missing tool" claim. A released reference is then
    resolved against the candidate's installed catalog to decide what the
    candidate actually delivers:

    * ``resolved``: the candidate name exists and declares every named argument.
    * ``released_unresolved``: the released text names an argument the released
      schema itself lacks. A defect in the reference, reported apart from the
      candidate; it blocks only while the candidate inherits it.
    * ``candidate_regressions``: a released reference the candidate either no
      longer renders, or renders with no such name in its installed catalog.
    * ``candidate_new_references``: a reference only the candidate text makes,
      which the candidate's own catalog cannot satisfy.
    * ``candidate_only``: a reference only the candidate text makes, satisfied.
    * ``unrecognised``: names in neither catalog; prose, counted neither way.
    """
    released = reference_index(renders_of(left), reference_catalog)
    installed = reference_index(renders_of(right), candidate_catalog)

    report: dict = {
        "released": {},
        "installed": {},
        "resolved": {},
        "released_unresolved": {},
        "candidate_regressions": {},
        "candidate_new_references": {},
        "candidate_only": {},
        "unrecognised": {},
    }

    for kind in ("tool", "prompt", "resource"):
        for key, entry in sorted(released[kind].items()):
            on_released = resolve(entry, reference_catalog)
            on_candidate = installed[kind].get(key)
            candidate_state = resolve(on_candidate, candidate_catalog) if on_candidate else None
            row = {
                "name": entry["name"],
                "arguments": entry["arguments"],
                "sources": entry["sources"],
                "released_state": on_released,
                "candidate_state": candidate_state,
            }
            if on_released["missing_arguments"]:
                replacement = {"get_variables": ("ref", "variables_reference"),
                               "set_variable": ("ref", "variables_reference"),
                               "ui_realize_virtualized_item": ("property", "prop_name")}.get(entry["name"])
                corrected = None
                if replacement and on_candidate is None and on_released["missing_arguments"] == [replacement[0]]:
                    arguments = sorted(replacement[1] if arg == replacement[0] else arg for arg in entry["arguments"])
                    corrected_key = reference_key({**entry, "arguments": arguments})
                    target = installed[kind].get(corrected_key)
                    if target and set(entry["sources"]) <= set(target["sources"]):
                        target_state = resolve(target, candidate_catalog)
                        if not target_state["name_missing"] and not target_state["missing_arguments"]:
                            corrected = corrected_key
                report["released_unresolved"][key] = {
                    **row,
                    "correctedReference": corrected,
                    "blocks": corrected is None and not (
                        candidate_state is not None
                        and not candidate_state["name_missing"]
                        and not candidate_state["missing_arguments"]
                    ),
                    "note": "the released prompt text names an argument its own schema lacks",
                }
                continue
            if on_candidate is None:
                report["candidate_regressions"][key] = {
                    **row,
                    "blocks": True,
                    "reason": "the candidate rendering no longer makes this released reference",
                }
                continue
            if candidate_state is None or candidate_state["name_missing"]:
                report["candidate_regressions"][key] = {
                    **row,
                    "blocks": True,
                    "reason": "the installed catalog does not declare this released reference",
                }
                continue
            if candidate_state["missing_arguments"]:
                report["candidate_regressions"][key] = {
                    **row,
                    "blocks": True,
                    "reason": "the installed catalog does not declare these named arguments",
                }
                continue
            report["resolved"][key] = {**row, "blocks": False}

    for kind in ("tool", "prompt", "resource"):
        for key, entry in sorted(installed[kind].items()):
            if key in released[kind]:
                continue
            state = resolve(entry, candidate_catalog)
            row = {
                "name": entry["name"],
                "arguments": entry["arguments"],
                "sources": entry["sources"],
                "candidate_state": state,
            }
            if state["missing_arguments"]:
                report["candidate_new_references"][key] = {
                    **row,
                    "blocks": True,
                    "reason": "the candidate text names an argument its installed catalog lacks",
                }
            else:
                report["candidate_only"][key] = {**row, "blocks": False}

    for source, entries in (("candidate", installed), ("released", released)):
        for key, entry in sorted(entries["unrecognised"].items()):
            plain = f"{entry['name']}"
            report["unrecognised"].setdefault(
                plain,
                {
                    "name": plain,
                    "sources": [],
                    "seen_in": [],
                    "note": "neither catalog declares this identifier; read as prose, "
                    "counted neither for nor against acceptance",
                },
            )
            record = report["unrecognised"][plain]
            for origin in entry["sources"]:
                if origin not in record["sources"]:
                    record["sources"].append(origin)
            if source not in record["seen_in"]:
                record["seen_in"].append(source)

    report["counts"] = {
        bucket: len(entries) for bucket, entries in report.items() if isinstance(entries, dict)
    }
    report["blocking"] = sorted(
        f"{bucket}:{key}"
        for bucket in ("released_unresolved", "candidate_regressions", "candidate_new_references")
        for key, entry in report[bucket].items()
        if entry["blocks"]
    )
    report["unresolved_total"] = len(report["blocking"])
    return report


def renders_of(normalized):
    """Prompt faces for reference extraction: body text plus the source it came from."""
    faces = []
    for prompt in normalized["prompts"]:
        if prompt["error"]:
            continue
        for position, message in enumerate(prompt["messages"]):
            faces.append({"source": f"{prompt['label']}#{position}", "text": message["body"]})
    return faces


# ── limits of this component ─────────────────────────────────────────────


LIMITATIONS = (
    "Covers the read-only prompt and resource content slice: prompts/list and prompts/get, "
    "resources/list, resources/read and resources/templates/list. Subscription notifications, "
    "roots, cancellation, progress, mux ownership and EOF belong to other components of "
    "AC-043-1/AC-043-2 and are not observed here.",
    "Compares two captures of the same requests; it does not decide which capture is correct. "
    "The released side is the reference by definition, so a released defect is reported as "
    "released_unresolved and is neither repaired nor accepted on the candidate's behalf.",
    "Reference recognition reads bare identifier(...) call sites and debug:// URIs from the "
    "rendered text. A tool named without a call parenthesis, an identifier that merely resembles "
    "a tool name, and a call written with a receiver (obj.name(...)) are not references; such "
    "identifiers are listed under unrecognised and are counted neither for nor against the "
    "candidate.",
    "Argument names are read only from top-level key=value keywords inside the call parenthesis. "
    "Nested keys, positional values and ellipses make no argument claim, so a wrong positional "
    "argument is not detected.",
    "The compatibility notice is checked as the exact documented prefix of message 0. A "
    "paraphrase, a reflow, or a notice in another message is reported as absent or altered and is "
    "never stripped as if it were the known text; the body then stays literally compared.",
    "Resource bodies are compared by JSON value type and value digest for the observed request. "
    "That proves the observed value and its type, not the live update semantics of the resource.",
    "The tools catalog is re-listed from the same peer and must agree with the supplied catalog, "
    "so reference resolution is grounded in the installed runtime rather than in a fixture. It "
    "proves only that a name and its top-level arguments are advertised, not that the tool works.",
    "Both captures must come from the same installed peer family and negotiated protocol. A "
    "released capture compared against a candidate on a different protocol version is not "
    "detected by this module.",
)


def report_summary(report):
    """Compact, assertable view of a comparison report."""
    return {
        "complete": report["complete"],
        "findings": list(report["findings"]),
        "prompts": len(report["prompts"]),
        "rendered": sum(1 for row in report["prompts"] if row["present"]),
        "bodies": sum(1 for row in report["prompts"] if row["body_match"]),
        "refusals": sum(1 for row in report["prompts"] if row["error"] is not None),
        "notice_present": report["notice"]["occurrences"],
        "notice_absent": report["notice"]["absent"],
        "notice_altered_lengths": report["notice"]["altered_prefix_lengths"],
        "resources": len(report["resources"]),
        "resource_values": sum(1 for row in report["resources"] if row["value_match"]),
        "templates_empty": report["templates"]["empty"],
        "references": report["references"]["counts"],
        "blocking": list(report["references"]["blocking"]),
        "unresolved_total": report["references"]["unresolved_total"],
    }
