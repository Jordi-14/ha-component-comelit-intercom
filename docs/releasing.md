# Releases

Use the same version convention as homeassistant_nice and homeassistant_salus:

- Git tag: `v2.0.0b3` for a beta, `v2.0.0` for stable.
- Integration version: `2.0.0b3` in `manifest.json` and `const.py`, without the tag's `v` prefix.
- GitHub title: `v2.0.0b3: Keep watched intercom calls active`, with a short description of the change.
- Mark `aN`, `bN` and `rcN` versions as prereleases. Keep the existing stable release as latest.
- Attach `comelit_intercom.zip`, containing the integration files at the archive root.

The Release Assets workflow runs for a version tag, a published release or a manual dispatch. It checks out that exact tag, creates a release if needed and uploads the HACS ZIP. Write the final notes with the concrete changes, installation steps, validation and hardware limitations; generated notes are only an initial draft.

Beta notes should say which earlier beta changes are included, how to enable prereleases in Marketplace/HACS, which version to install and that Home Assistant must restart. Link the test guide and identify the current stable rollback release. Separate automated checks from observations on real equipment. Do not describe a network acknowledgement as proof that a door physically opened.

Do not move published tags or replace code under an existing version. Publish the next beta for functional changes. Titles and notes can be corrected without changing the tag or ZIP.
