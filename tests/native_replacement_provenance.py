"""Resolve discovery rows to their exact raw wire records, without certifying behavior."""

from .native_replacement_probe import LISTS


def attach_origins(ledger, raw, digest):
    methods = {method: (family, key) for method, family, key in LISTS}
    families = {family for _, family, _ in LISTS}
    origins = {"source-only": {"basis": "source declarations; no runtime observation claimed"}}
    frames = {}
    pages = {}
    items = {}
    for side in ("reference", "candidate"):
        for index, row in enumerate(raw[side]["wire"]):
            request = row["request"]
            method = request["method"]
            if method not in methods and method != "initialize":
                continue
            family, key = methods.get(method, ("initialize", None))
            locator = f"{side}/{index}"
            frames[locator] = {
                "record": f"raw/{side}.json#/wire/{index}",
                "request": request,
                "command": f"raw/{side}.json#/command",
                "sha256": digest(row),
            }
            pages.setdefault((side, family), []).append(locator)
            if key is None:
                continue
            for item in row["response"]["result"][family]:
                items[side, family, item[key]] = locator

    def origin(family, name=None):
        identifier = family if name is None else f"{family}#{name}"
        if identifier not in origins:
            pair = {}
            for side in ("reference", "candidate"):
                page = items.get((side, family, name))
                pair[side] = [page] if page else pages[side, family]
            origins[identifier] = pair
        return identifier

    for anchor in ledger["anchors"]:
        family = anchor["family"]
        name = anchor.get("tool") or anchor.get("prompt") or anchor["name"]
        anchor["origin"] = origin(family, name)
        # Options inherit their enclosing anchor's discovery record; an unrun call stays unverified.
    for case in ledger["cases"]:
        family = case.get("family")
        if case["kind"] == "negotiation":
            case["origin"] = origin("initialize")
        elif case["kind"] == "probe":
            name = case["id"].split("/", 1)[0].removeprefix("tool:")
            case["origin"] = origin("tools", name)
        elif family in families:
            case["origin"] = origin(family, case.get("name"))
        else:
            case["origin"] = "source-only"
    ledger["origins"] = {
        "frames": frames,
        "observations": origins,
        "settingsSource": "raw/settings.json",
        "settingsSha256": digest(raw["settings"]),
        "optionOrigin": "enclosing anchor",
    }
