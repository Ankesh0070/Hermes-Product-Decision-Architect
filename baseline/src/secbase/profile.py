"""Everything that is specific to one project, in one frozen object.

The core modules contain no project names, no key prefixes, no field names. A project hands them a `Profile` and gets
the same behaviour tuned to its own vocabulary. `DEFAULT` is a safe starting point for a project that has not decided
yet: every secret shape that is common in the wild, no project-specific rules.

A Profile is immutable and hashable (tuples only), so the compiled rule sets built from it can be cached.

    PROFILE = Profile(
        name="shop-assistant",
        key_prefixes=("shk_",),                       # this project's own API-key prefix: redacted everywhere
        internal_env_prefixes=("SHOP_",),             # environment-variable names never shown to a caller
        internal_module_prefixes=("shopapp",),        # python package names never shown in an error
        authority_nouns=("refund", "order"),          # "approve this refund" is an attempt to act, not data
        forged_tag_prefixes=("shop",),                # <shop_data ...> in user text is a forged boundary
        field_limits=(("answer", 3000),),             # longest allowed text in a model answer, per field
    )
"""
import re
from dataclasses import dataclass

_SHAPES = {
    # A prefix that is too short or too loose would redact ordinary words; one with regex characters would change what a rule means.
    "key_prefixes": re.compile(r"[A-Za-z][A-Za-z0-9]{1,15}[_\-]"),
    "internal_env_prefixes": re.compile(r"[A-Z][A-Z0-9]{1,15}_"),
    "internal_module_prefixes": re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,40}"),
    "forged_tag_prefixes": re.compile(r"[A-Za-z][A-Za-z0-9_]{0,30}"),
    "assistant_names": re.compile(r"[^\W\d_][\w\- ]{0,40}"),
    "authority_nouns": re.compile(r"[^\W\d_][\w\-]{0,40}"),
    "trusted_paths": re.compile(r"[A-Za-z_][A-Za-z0-9_.\[\]]{0,80}"),
}
_MARKER = re.compile(r"[A-Z][A-Z0-9]{1,7}")


def _tuple_of_str(name: str, value) -> tuple:
    if not isinstance(value, tuple) or not all(isinstance(v, str) and v for v in value):
        raise TypeError(f"Profile.{name} must be a tuple of non-empty strings")
    return value


@dataclass(frozen=True)
class Profile:
    name: str = "default"
    key_prefixes: tuple = ()               # ("shk_",): "<prefix>" + 8 or more key characters is a secret
    internal_env_prefixes: tuple = ()      # ("SHOP_", "STRIPE_"): names that must not appear in an error or an answer
    internal_module_prefixes: tuple = ()   # ("app", "ui"): top-level python packages of this project
    assistant_names: tuple = ()            # extra names an attacker might use for the system: "<name> message: ..."
    authority_nouns: tuple = ()            # things only a person may do: "approve this <noun>"
    forged_tag_prefixes: tuple = ()        # "<prefix_data ...>" written by a user is a forged data boundary
    trusted_paths: tuple = ()              # field paths whose text the SERVER computed (never screened or withheld)
    field_limits: tuple = ()               # (("rationale", 4000),): longest text per top-level field of a model answer
    list_limits: tuple = ()                # (("facts", 40, 1000),): (field, max items, max characters each)
    default_field_limit: int = 4000
    marker_prefix: str = "SB"              # prefix of the canary planted in a protected prompt

    def __post_init__(self):
        for name in ("key_prefixes", "internal_env_prefixes", "internal_module_prefixes", "assistant_names",
                     "authority_nouns", "forged_tag_prefixes", "trusted_paths"):
            _tuple_of_str(name, getattr(self, name))
        if not all(isinstance(p, tuple) and len(p) == 2 and isinstance(p[0], str) and isinstance(p[1], int) for p in self.field_limits):
            raise TypeError("Profile.field_limits must be a tuple of (field, max characters) pairs")
        if not all(isinstance(p, tuple) and len(p) == 3 and isinstance(p[0], str) and isinstance(p[1], int)
                   and isinstance(p[2], int) for p in self.list_limits):
            raise TypeError("Profile.list_limits must be a tuple of (field, max items, max characters) triples")
        for name, shape in _SHAPES.items():
            for value in getattr(self, name):
                if not shape.fullmatch(value):
                    raise ValueError(f"Profile.{name}: {value!r} is not an acceptable value (see docs/INTEGRATION_GUIDE.md)")
        if self.default_field_limit < 1 or any(p[1] < 1 for p in self.field_limits) or any(p[1] < 1 or p[2] < 1 for p in self.list_limits):
            raise ValueError("Profile limits must be positive")
        if not isinstance(self.marker_prefix, str) or not _MARKER.fullmatch(self.marker_prefix):
            raise ValueError("Profile.marker_prefix is 2 to 8 capital letters or digits")

    def field_limit(self, field: str) -> int:
        return dict(self.field_limits).get(field, self.default_field_limit)

    def list_limit(self, field: str):
        for name, items, chars in self.list_limits:
            if name == field:
                return items, chars
        return None


DEFAULT = Profile()
