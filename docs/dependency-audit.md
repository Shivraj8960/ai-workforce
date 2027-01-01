# Dependency audit policy

CI reports all findings from pip-audit. A temporary CI-only exception applies
to Pillow 13.0.0 / CVE-2026-137940 until 2027-01-15 UTC. The upstream advisory
requires an application to use ImageMath integer division or modulo on
untrusted mode-I images. The source guard in
`backend/test_pillow_surface.py` checks shipped Python files for direct
ImageMath references. It does not detect every possible dynamic import.

The exception does not patch Pillow. New findings, an expired exception, or a
failed source guard fail CI. Release publication requires a separate unfiltered
audit, which continues to fail while the affected version is installed.
Upgrade to an official patched wheel and remove the exception when available.

Advisory https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9
