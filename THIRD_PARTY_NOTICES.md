# Third-Party Notices

This repository is licensed under the [MIT + No Capture License (MITNC-1.1)](LICENSE) (a source-available license, not OSI open source), except where noted below.

## Runtime Third-Party Dependencies

The packages below are declared in [pyproject.toml](pyproject.toml) and installed from PyPI according to the target platform. They are not vendored in this repository and remain subject to their respective upstream licenses:

| Package | Platform | License | Source |
| :-- | :-- | :-- | :-- |
| `pyobjc-framework-Cocoa` | macOS | MIT License | <https://github.com/ronaldoussoren/pyobjc> |
| `pystray` | Windows | LGPL-3.0 | <https://github.com/moses-palmer/pystray> |
| `Pillow` | Windows (and optional `dev` extra) | MIT-CMU License | <https://pillow.readthedocs.io/> |

`pystray` is installed as a separate runtime dependency from PyPI (not bundled in this repository); any future standalone bundled builds (such as a PyInstaller `.exe`) must include the LGPL-3.0 license text and satisfy applicable relinking and notice obligations, or use a different tray backend.

`yoki-awake`'s core state machine, locking, ownership journal, watchdog protocol, CLI, and macOS privileged watchdog rely only on the Python standard library.

## AI-Assisted Visual Assets

- Tray icons in `src/yoki_awake/assets/icons/` (`cup_off_*`, `cup_on_0_*` through `cup_on_3_*`, and `cup_external_*` in PNG and ICO formats) were created with AI-assisted visual generation and processed into multi-size tray icon assets.
- README hero banners in `.github/assets/hero.png` and `.github/assets/hero-en.png` were created with AI-assisted image generation and typography composition.
- This repository's [MITNC-1.1 license](LICENSE) applies to these visual assets only to the extent of rights held by the maintainer under applicable law and underlying service terms.

## Third-Party Trademarks and Ecosystem Tools

- Third-party product names, platform names, and remotely rendered badge graphics (such as Shields.io badges) referenced in documentation remain the property of their respective owners, are **excluded from this repository's MITNC-1.1 license**, and are mentioned solely for identification and compatibility context without implying official affiliation or endorsement.
- External tools and ecosystems mentioned in documentation (such as Python, `uv`, macOS, and Windows) are not bundled in this repository and remain subject to their respective licenses and terms.
