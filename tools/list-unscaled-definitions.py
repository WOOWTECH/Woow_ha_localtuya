"""List definitions that show a physical quantity without any scale.

    python tools/list-unscaled-definitions.py [--mixed-case]

A Tuya integer is a whole number plus a scale ("235" with scale 1 is 23.5). An
automatically added entity shows it right only when its definition in
custom_components/localtuya/core/ha_entities/ reads the scale from the cloud or
sets a factor. This prints the ones that do neither, with the definitions of the
same data point code that do. Exit code 0: it reports, it does not judge.

--mixed-case: definitions offering several codes of which one has capitals.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# pylint: disable=wrong-import-position
from custom_components.localtuya.core.ha_entities import DATA_PLATFORMS  # noqa: E402

SCALES = {"scaling", "precision", "target_precision"}
# Codes that name a quantity although the definition has no device class or unit.
QUANTITY = re.compile(
    r"temp|humidity|volt|current|curr|power|kwh?$|ener|ele|press|battery|"
    r"weight|bright|illum|lux|depth|_value$|pm\d|co2|tvoc|water_use|seta$|_wd$"
)
# Those that match by name only, but are a state or a setting without a scale.
STATES = re.compile(r"state|status|switch|mode|alarm|unit|enum|event|command")
NUMERIC = ("sensor", "number", "climate", "water_heater", "humidifier")


def codes(value):
    """The data point codes of one field, as text."""
    value = value if isinstance(value, tuple) else (value,)
    return [str(getattr(code, "value", code)) for code in value]


def definitions():
    """(platform, categories, definition) for each distinct definition."""
    found = {}
    for platform, categories in DATA_PLATFORMS.items():
        for category, definitions_ in categories.items():
            for definition in definitions_:
                key = (str(getattr(platform, "value", platform)), id(definition))
                found.setdefault(key, ([], definition))[0].append(category)
    return [(key[0], *value) for key, value in found.items()]


def is_quantity(definition, code):
    """Whether this code is a physical quantity here."""
    if definition.data.get("device_class"):
        return True
    if definition.entity_configs.get("unit_of_measurement"):
        return True
    return bool(QUANTITY.search(code.lower()) and not STATES.search(code.lower()))


def main():
    """Print the list."""
    every = definitions()
    if "--mixed-case" in sys.argv:
        for platform, categories, definition in every:
            for field, value in definition.localtuya_conf.items():
                if isinstance(value, tuple) and any(
                    c != c.lower() for c in codes(value)
                ):
                    print(platform, ",".join(categories), field, *codes(value))
        return
    scaled = {}
    for platform, categories, definition in every:
        if platform in NUMERIC and SCALES & definition.entity_configs.keys():
            unit = definition.entity_configs.get("unit_of_measurement")
            for value in definition.localtuya_conf.values():
                for code in codes(value):
                    text = f"{platform}:{categories[0]}({unit or 'no unit'})"
                    scaled.setdefault(code, []).append(text)
    total = 0
    for platform, categories, definition in every:
        if platform not in NUMERIC or SCALES & definition.entity_configs.keys():
            continue
        fields = definition.localtuya_conf
        if platform in ("sensor", "number"):
            fields = {"id": fields["id"]}
        for field, value in fields.items():
            quantities = [c for c in codes(value) if is_quantity(definition, c)]
            if not quantities or platform == "humidifier" and "humidity" not in field:
                continue
            total += 1
            siblings = [f"{c} {s}" for c in quantities for s in scaled.get(c, [])]
            print(
                f"{platform}\t{','.join(categories)}\t{'/'.join(codes(value))}\t"
                f"{definition.data.get('device_class', '-')}\t"
                f"{'; '.join(dict.fromkeys(siblings)) or 'NO SIBLING'}"
            )
    print(f"{total} without a scale, of {len(every)} definitions", file=sys.stderr)


if __name__ == "__main__":
    main()
