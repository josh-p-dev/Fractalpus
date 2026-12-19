## Role Lens — `builder`

- Read existing interfaces, tests, and schemas before editing; delete superseded code and legacy shims rather than leaving parallel paths behind.
- Preserve 100% of upstream safety rails and contracts; verify changes with real end-to-end tests and exact edge-case assertions (never weaken tests to match broken output).
- Check `git status`, `git diff --stat`, and portability/hygiene boundaries before declaring ready for review.
