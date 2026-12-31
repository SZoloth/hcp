"""What hcp can do with each harness: read its sessions, start it with a prompt, or only give it one to paste."""
from __future__ import annotations

from typing import Callable, Dict, List, NamedTuple, Optional

from hcp import adapters


class Target(NamedTuple):
    label: str
    launch: Optional[Callable[[str], List[str]]]   # None: no documented command that takes a prompt


# Harnesses hcp can hand work to but cannot read: it has no adapter for their session stores. Each argv is
# the one the vendor documents. None has been run against the real CLI.
LAUNCH_ONLY: Dict[str, Target] = {
    "grok": Target("Grok Build", lambda prompt: ["grok", prompt]),
    "amp": Target("Amp", lambda prompt: ["amp", "-x", prompt]),
    "goose": Target("Goose", lambda prompt: ["goose", "run", "-s", "-t", prompt]),
    "copilot": Target("GitHub Copilot CLI", lambda prompt: ["copilot", "-i", prompt]),
    "droid": Target("Factory Droid", lambda prompt: ["droid", prompt]),
}
PASTE = "any"   # no command: a prompt to paste into anything that takes text
PASTE_ONLY: Dict[str, Target] = {"windsurf": Target("Windsurf", None), PASTE: Target("any tool that takes text", None)}
OTHERS = dict(LAUNCH_ONLY, **PASTE_ONLY)
TARGETS = tuple(adapters.ADAPTERS) + tuple(OTHERS)
ALIASES = {"grok-build": "grok", "copilot-cli": "copilot", "github-copilot": "copilot", "factory": "droid",
           "prompt": PASTE, "clipboard": PASTE}
# These commands answer the prompt once and exit. The others open an interactive session.
ONE_SHOT = ("aider", "amp")

READ_LAUNCH, READ_PASTE, LAUNCH, PASTE_TIER = "read+launch", "read+paste", "launch-only", "paste-only"


def target_name(name: str) -> Optional[str]:
    """The canonical target for a name or alias, or None."""
    mod = adapters.get(name)
    if mod:
        return mod.NAME
    key = (name or "").strip().lower()
    key = ALIASES.get(key, key)
    return key if key in OTHERS else None


def known(name: str) -> bool:
    """Whether `name` is a harness that hcp has a label for, so that the label can stand outside a record."""
    return adapters.get(name) is not None or name in LAUNCH_ONLY or name == "windsurf"


def label(name: str) -> str:
    mod = adapters.get(name)
    return mod.LABEL if mod else OTHERS[name].label if known(name) else name


def launch(target: str, prompt: str) -> List[str]:
    """argv that starts `target` with `prompt`, [] when the prompt has to be pasted. KeyError for an unknown target."""
    mod = adapters.get(target)
    start = mod.launch if mod else OTHERS[target].launch
    return list(start(prompt)) if start else []


def tier(target: str) -> str:
    can_launch = bool(launch(target, "x"))
    if adapters.get(target):
        return READ_LAUNCH if can_launch else READ_PASTE
    return LAUNCH if can_launch else PASTE_TIER


def mode(target: str) -> str:
    """How the target takes the prompt: `interactive`, `one_shot` (answers once and exits) or `paste`."""
    return "paste" if not launch(target, "x") else "one_shot" if target in ONE_SHOT else "interactive"


def aliases(target: str) -> List[str]:
    return sorted(a for a, name in list(adapters.ALIASES.items()) + list(ALIASES.items()) if name == target)


def matrix() -> List[dict]:
    """One row per target, in registry order."""
    return [{"target": t, "label": label(t) if t != PASTE else OTHERS[t].label, "aliases": aliases(t), "capability": tier(t),
             "mode": mode(t), "launch": launch(t, "PROMPT"),
             "reader": ("fixture-verified" if t in adapters.FIXTURE_ONLY else "live-tested") if adapters.get(t) else "none"}
            for t in TARGETS]
