"""The environment variables of a container, and who set them.

What somebody changed by hand has to survive every upgrade and rollback. To recognize it, each
deploy leaves a record in the container's notes: where every variable came from, and a hash of
the value it had there. A variable that no longer matches its record was changed by hand, and
one that is missing was removed by hand.
"""

import hashlib
import re
import secrets
from dataclasses import dataclass, field

# As "NAME=origin ...", hidden in the notes. Notes are readable by more users than the
# environment is, so they never get the values.
RECORD = re.compile(r"\n*<!-- pve-oci, for the next upgrade: (.*?) -->", re.S)

# The origin of a variable that no image and no YAML file may change any more. All other
# variables get a hash, see _from_image() and _from_yaml().
BY_HAND = "by-hand"

# Lines that somebody added to the container's config file. An API token can't set them,
# so they are carried over as ordinary variables.
RAW_KEYS = {"lxc.environment", "lxc.environment.runtime"}


def parse_env(env: str) -> dict[str, str]:
    """Parse the NUL-separated env format of Proxmox."""
    return dict(entry.split("=", 1) for entry in env.split("\0") if "=" in entry)


def format_env(env: dict[str, str]) -> str:
    return "\0".join(f"{name}={value}" for name, value in env.items())


def container_env(config: dict) -> dict[str, str]:
    """All variables of a container, also those from raw lines in its config file."""
    raw = parse_env("\0".join(value for key, value in config.get("lxc", []) if key in RAW_KEYS))
    raw = {name: value for name, value in raw.items() if re.fullmatch(r"\w+", name)}
    return {**raw, **parse_env(config.get("env", ""))}


def read_record(config: dict) -> dict[str, str] | None:
    """The origin of each variable, or None if the container has no record."""
    record = RECORD.search(config.get("description", ""))
    return parse_env("\0".join(record[1].split())) if record else None


def write_record(notes: str, record: dict[str, str]) -> str:
    entries = " ".join(f"{name}={origin}" for name, origin in record.items())
    notes = RECORD.sub("", notes).rstrip("\n")
    return f"{notes}\n\n<!-- pve-oci, for the next upgrade: {entries} -->".lstrip("\n")


def _from_image(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _from_yaml(value: str, salt: str | None = None) -> str:
    """Unlike an image, a YAML file has secrets. The slow hash makes them hard to guess from the notes."""
    salt = salt or secrets.token_hex(4)
    digest = hashlib.scrypt(value.encode(), salt=salt.encode(), n=2**14, r=8, p=1, dklen=6)
    return f"yaml:{salt}:{digest.hex()}"


def _is_from_yaml(origin: str | None) -> bool:
    return bool(origin) and origin.startswith("yaml:")


def _matches(origin: str | None, value: str) -> bool:
    """Whether a variable still has the value that the image or the YAML file gave it."""
    if _is_from_yaml(origin):
        return origin == _from_yaml(value, salt=origin.split(":")[1])
    return origin == _from_image(value)


@dataclass
class Environment:
    """The variables for a new container, and the record that goes with them."""
    variables: dict[str, str] = field(default_factory=dict)
    record: dict[str, str] | None = field(default_factory=dict)
    kept: list[str] = field(default_factory=list)      # set by hand, not to what is asked for now
    unknown: list[str] = field(default_factory=list)   # those of `kept` that nobody may have set
    removed: list[str] = field(default_factory=list)   # by hand, although they are asked for
    left_out: list[str] = field(default_factory=list)  # once set by the YAML file, but not in it now


def environment_for_deploy(image: dict[str, str], yaml: dict[str, str], old_config: dict) -> Environment:
    """The image's variables, then those of the YAML file, then what was changed by hand.

    `old_config` is the container that is being replaced, or empty for the first deploy.
    Without a record nobody knows who set its variables, so all of them count as set by hand.
    """
    old, record = container_env(old_config), read_record(old_config)
    offered = {**image, **yaml}
    new = Environment()

    def origin_of(name: str) -> str:
        return _from_yaml(yaml[name]) if name in yaml else _from_image(image[name])

    for name in dict.fromkeys([*offered, *old, *(record or {})]):
        origin = (record or {}).get(name)
        by_hand = not _matches(origin, old[name]) if name in old else origin is not None

        if _is_from_yaml(origin) and name not in yaml:
            # Not removed: a deploy without the YAML file must not lose the variables.
            new.record[name] = origin
            if name in old:
                new.variables[name] = old[name]
                if not by_hand:
                    new.left_out.append(name)

        elif not by_hand:
            if name in offered:  # else it went away with the old image
                new.variables[name] = offered[name]
                new.record[name] = origin_of(name)

        elif name not in old:
            if name in offered:
                new.removed.append(name)
                new.record[name] = origin_of(name)

        else:
            new.variables[name] = old[name]
            if name not in offered:
                new.record[name] = BY_HAND
            elif old[name] == offered[name]:
                # Whoever put it in the YAML file wants that to be in charge from now on. The
                # image only has the same value by chance, and the next one may have another.
                new.record[name] = origin_of(name) if name in yaml or record is None else BY_HAND
            else:
                new.kept.append(name)
                if origin is None:
                    # Maybe left over from an old image. Without a record, removing it by hand
                    # is enough to get the image's value.
                    new.unknown.append(name)
                else:
                    new.record[name] = origin_of(name)
    return new


def environment_for_rollback(saved_config: dict, current_config: dict) -> Environment:
    """The variables saved before an upgrade, with what was changed by hand since then."""
    current, current_record = container_env(current_config), read_record(current_config)
    saved = container_env(saved_config)
    new = Environment(dict(saved), read_record(saved_config))

    for name in dict.fromkeys([*current, *(current_record or {})]):
        if name not in current:
            if new.variables.pop(name, None) is not None:
                new.removed.append(name)
        elif not _matches((current_record or {}).get(name), current[name]):
            new.variables[name] = current[name]
            if current[name] != saved.get(name):
                new.kept.append(name)
            if current_record and new.record and _matches(new.record.get(name), current[name]):
                new.record[name] = BY_HAND  # equal by chance: the next upgrade must not change it
    return new
