"""Onboarding profile: who the user is, what the assistant is called, how they want to work.

  python onboarding.py show                    the profile (JSON) + which fields are still missing
  python onboarding.py set key=value [...]     fill or change fields (also refreshes memory/Core.md)
  python onboarding.py missing                 missing required fields, one per line
  python onboarding.py brief                   the session-start line (empty when complete)
  python onboarding.py skip <key>              the user declined a field; stop asking for it

Why: an assistant that does not know who it works for gives generic answers. Setup asks for
these fields, but people skip questions on day one. Until every required field is filled (or
explicitly skipped), each session start carries one short reminder that asks the assistant to
collect one or two of them naturally, at a good moment, not as a questionnaire.

The profile lives in .claude/installed.json under "profile". `assistant_name`, `user_name` and
`language` stay top-level there (setup.py and the templates read them).
The "About" block of memory/Core.md between the profile markers is regenerated from it;
everything else in Core.md is the user's.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

# key -> (question the assistant asks, required?)
FIELDS = [
    ("user_name", "What is your name?", True),
    ("address_as", "How should I address you (first name, nickname, formal)?", True),
    ("assistant_name", "What should I be called?", True),
    ("language", "Which language should I speak?", True),
    ("tone", "How should I talk: short and direct, detailed, playful, formal?", True),
    ("role", "What do you do (job, field, company)?", True),
    ("current_work", "What are you working on right now?", True),
    ("goals", "What matters most in the next few months?", True),
    ("devices", "Which machines do you work on (Windows/Mac/Linux, which is main)?", True),
    ("tools", "Which tools do you use daily (editors, CAD, languages, services)?", False),
    ("boundaries", "Anything I must never do or always ask first?", False),
]
TOP_LEVEL = {"user_name", "assistant_name", "language"}
START, END = "<!-- profile:start -->", "<!-- profile:end -->"
CORE = os.path.join(lib.MEMORY_DIR, "Core.md")
LABELS = {"user_name": "Name", "address_as": "Address as", "assistant_name": "Assistant",
          "language": "Language", "tone": "Tone", "role": "Role", "current_work": "Working on",
          "goals": "Goals", "devices": "Machines", "tools": "Tools", "boundaries": "Boundaries"}
DEFAULTS = {"assistant_name": "Assistant", "user_name": "the user"}


def load():
    cfg = lib.config()
    prof = dict(cfg.get("profile") or {})
    for k in TOP_LEVEL:
        v = cfg.get(k)
        if v and v != DEFAULTS.get(k):
            prof[k] = v
    return cfg, prof


def missing(prof=None):
    if prof is None:
        prof = load()[1]
    skipped = set(prof.get("_skipped") or [])
    return [k for k, _, req in FIELDS if req and k not in skipped and not str(prof.get(k) or "").strip()]


def core_block(prof):
    lines = [START, "## About %s" % (prof.get("user_name") or "the user"), ""]
    for k, _, _ in FIELDS:
        v = str(prof.get(k) or "").strip()
        if v and k != "assistant_name":
            lines.append("- **%s:** %s" % (LABELS[k], v))
    todo = missing(prof)
    if todo:
        lines.append("")
        lines.append("_Still unknown: %s. Ask when it fits; save with `onboarding.py set`._" % ", ".join(todo))
    lines.append(END)
    return "\n".join(lines)


def sync_core(prof):
    text = lib.read_text(CORE, "")
    if not text:
        return False
    block = core_block(prof)
    if START in text and END in text:
        new = text[:text.index(START)] + block + text[text.index(END) + len(END):]
    else:  # older Core.md: replace the template "About" section if present, else append
        m = re.search(r"^## About .*?(?=^## |\Z)", text, flags=re.M | re.S)
        new = (text[:m.start()] + block + "\n\n" + text[m.end():]) if m else text.rstrip() + "\n\n" + block + "\n"
    if new != text:
        lib.write_text(CORE, new)
        return True
    return False


def save(cfg, prof):
    cfg = dict(cfg)
    for k in TOP_LEVEL:
        if prof.get(k):
            cfg[k] = prof[k]
    cfg["profile"] = {k: v for k, v in prof.items() if k not in TOP_LEVEL}
    lib.write_json(lib.INSTALLED, cfg)
    sync_core(prof)


def set_fields(pairs):
    known = {k for k, _, _ in FIELDS}
    cfg, prof = load()
    if not cfg:
        raise SystemExit("not installed yet: run the setup skill first")
    changed = []
    for p in pairs:
        if "=" not in p:
            raise SystemExit("expected key=value, got: %s" % p)
        k, v = p.split("=", 1)
        k = k.strip()
        if k not in known:
            raise SystemExit("unknown field: %s (known: %s)" % (k, ", ".join(sorted(known))))
        prof[k] = v.strip()
        prof["_skipped"] = [s for s in prof.get("_skipped") or [] if s != k]
        changed.append(k)
    save(cfg, prof)
    if {"assistant_name", "user_name", "language"} & set(changed):
        import setup  # identity changed: CLAUDE.md, Core.md and the skills carry the old one
        setup.rename_identity(cfg, lib.config())
        setup.apply()
    return changed


def brief():
    cfg, prof = load()
    if not cfg:
        return ""
    todo = missing(prof)
    if not todo:
        return ""
    qs = {k: q for k, q, _ in FIELDS}
    ask = "; ".join("%s (%s)" % (k, qs[k]) for k in todo[:4])
    return ("[Onboarding] The profile is incomplete. Still missing: %s. Early in this session, at a "
            "natural moment, ask for one or two of these (not a questionnaire, not while the user is "
            "in the middle of urgent work). Save answers with `python .claude/scripts/onboarding.py set "
            "key=\"value\"`. If the user does not want to answer one: `onboarding.py skip <key>`. This "
            "reminder repeats every session until the profile is complete." % ask)


def main(argv):
    cmd = argv[0] if argv else "show"
    if cmd == "show":
        cfg, prof = load()
        print(json.dumps({"profile": prof, "missing": missing(prof)}, ensure_ascii=False, indent=2))
    elif cmd == "set":
        print("saved: " + ", ".join(set_fields(argv[1:])))
        rest = missing()
        print("missing: " + (", ".join(rest) if rest else "nothing - profile complete"))
    elif cmd == "missing":
        print("\n".join(missing()))
    elif cmd == "skip":
        cfg, prof = load()
        prof["_skipped"] = sorted(set(prof.get("_skipped") or []) | set(argv[1:]))
        save(cfg, prof)
        print("skipped: " + ", ".join(argv[1:]))
    elif cmd == "brief":
        print(brief())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
