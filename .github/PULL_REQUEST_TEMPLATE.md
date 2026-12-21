## Summary

<!-- Briefly describe what this PR changes and why. -->

## Related Issues

- `Closes #<issue>`
- `Part of #<epic>`

## Checklist

### Scope & Ownership
- [ ] Changes are scoped to a disjoint set of files with no unrelated modifications.
- [ ] Public-safe repository hygiene is preserved.

### Local Verification
- [ ] `python -B -m pytest -q`
- [ ] `python -B scripts/check_public_hygiene.py`
- [ ] `fractalpus doctor`

### Security & Zero-Leakage
- [ ] No secrets, credentials, or private tokens are included.
- [ ] No private repository names, local machine paths, usernames, or home directories are included.

### Authorship Disclosure
- [ ] Human-authored
- [ ] AI-assisted (reviewed and verified by a human contributor)
