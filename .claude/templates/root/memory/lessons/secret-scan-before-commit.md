---
name: secret-scan-before-commit
description: Scan staged changes for keys, tokens and passwords before every commit and before copying anything from outside git into this folder; report the kind of secret, never its value
type: feedback
confidence: repeated
---
Anything committed can end up pushed, and anything injected into context ends up in the
transcript. A script that copies files from outside git into this folder must scan for secrets
first, and so must every commit.

**Why:** A mirror script once copied a settings file with passwords into a synced folder and it
was pushed before anyone looked.

**How to apply:** The `secret-in-commit` guard blocks `git commit` when staged lines look like a
secret. With `commit -a` or `git add` in the same command it reads the other changed files too.
When it fires: unstage the file or remove the value, tell the user which KIND of secret it was
(API key, token, password), never print the value. Keep secrets in `private/` (git-ignored)
or outside the folder.
