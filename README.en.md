# STEP NameFixer

> **English**: current document · **中文**: [README.md](README.md)

**Automatically detect and repair GBK-encoded Chinese text (component names, descriptions, etc.) in STEP files for better CAD interoperability.**

STEP NameFixer is a lightweight Python utility that solves a common CAD interoperability problem: **Chinese names appear garbled when opening STEP files in Fusion 360 or other CAD software.**

Some CAD programs — especially certain versions of SolidWorks — export Chinese text in STEP files using **GBK encoding**. When these files are imported into software that expects standard Unicode representations (e.g., Fusion 360), the geometry stays intact but the names become garbled:

```text
舵盘驱动件垫板
```

may appear as:

```text
�������
```

STEP NameFixer scans STEP files, detects the encoding of **every string** in the file (PRODUCT component names, descriptions, file names, entity/feature names, etc.), and converts confirmed GBK strings into the **STEP Part 21 standard `\X2\...\X0\` Unicode representation** — without touching any CAD geometry.

## Screenshots

| Before (garbled in Fusion 360) | After (Chinese displayed correctly) |
| --- | --- |
| ![Before](before.png) | ![After](after.png) |

## Features

- Automatically scan `.step` / `.stp` files (current directory, specific files/folders, or drag & drop onto the script on Windows)
- Detect the encoding of **every string** in the file: ASCII / UTF-8 / STEP Unicode (`\X2\` / `\X4\`) / GBK / unknown
- Convert only strings **confidently identified as GBK**; everything else is preserved as-is
- Triple GBK validation (must contain basic-range CJK ideographs, CJK ratio above threshold, and round-trip encoding consistency) to minimize false positives
- Correctly handles STEP escaping: doubled single quotes `''`, backslashes encoded as `\X2\005C\X0\`, non-BMP characters (emoji, etc.) emitted as UTF-16 surrogate pairs
- Correctly handles string / `/* */` comment boundaries (quotes inside comments and `/*` inside strings never interfere), ensuring accurate per-string parsing
- Built-in **self-check** after conversion: re-analyzes the output and refuses to write if any GBK strings remain
- Writes to a **new file** (`*_UTF8_fixed.step`) — **never overwrites the source**; atomic writes, no half-written files on failure
- Large files are read via `mmap` with linear-time scanning and stitching (two O(n²) pitfalls were found and fixed); scan progress shown in sequential mode
- `--jobs N` parallel processing with automatic fallback to sequential mode when the process pool is unavailable
- Two safety policies: `strict` (default) and `convert-gbk-only`
- Python standard library only — **zero third-party dependencies**

## Requirements

- Python 3.7+ (3.9+ recommended; the `--jobs` cancellation feature needs 3.9+)
- No third-party dependencies

## Usage

Place `STEP_NameFixer.py` in the same directory as your STEP files:

```text
project/
├── STEP_NameFixer.py
├── assembly.step
├── robot.step
└── chassis.stp
```

Run:

```bash
python STEP_NameFixer.py
```

The program scans the script's directory automatically. If confirmed GBK strings are found, a new file is generated:

```text
assembly.step
assembly_UTF8_fixed.step
```

The original file is never overwritten.

> **Double-click on Windows**: put the script next to your STEP files and double-click it. The window stays open for you to press Enter when done (a message box is shown when there is no console). Use `--no-prompt` for scripts / CI.
>
> **Drag & drop**: to process files elsewhere without moving them, drag STEP files or folders **onto the script icon** (equivalent to `python STEP_NameFixer.py <path>`).

### Common commands

```bash
# Process the current directory (default)
python STEP_NameFixer.py

# Process specific files (drag & drop works on Windows)
python STEP_NameFixer.py a.step b.stp

# Process a folder recursively
python STEP_NameFixer.py folder/ -r

# Analyze only, write nothing (preview)
python STEP_NameFixer.py --dry-run

# Convert only confirmed GBK strings; leave others (e.g. UTF-8) untouched
python STEP_NameFixer.py --policy convert-gbk-only

# Process multiple files in parallel
python STEP_NameFixer.py --jobs 4
```

### Full options

| Option | Description |
| --- | --- |
| `files-or-dirs ...` | STEP/STP files or directories to process; defaults to the script's directory |
| `-r, --recursive` | Recurse into subdirectories |
| `--dry-run` | Analyze and report only; write nothing |
| `--policy {strict, convert-gbk-only}` | Safety policy; default `strict` |
| `--jobs N` | Number of parallel worker processes; default 1 (sequential mode shows scan progress) |
| `--no-prompt` | Do not wait for a key press at the end (for scripts / CI) |
| `--no-progress` | Disable large-file scan progress display |
| `-v, --verbose` | Print full tracebacks on errors |
| `--version` | Print version and exit |

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | All succeeded (including "nothing to fix / safely skipped") |
| `1` | At least one file failed, or no STEP files found |
| `2` | Command-line argument error |

## How it works

The program scans **every string** in a STEP Part 21 file (PRODUCT component names, descriptions, file names, entity/feature names, etc.). The conversion pipeline:

```text
GBK bytes
    ↓
Unicode text
    ↓
STEP Part 21 extended character representation
    ↓
\X2\...\X0\
```

Note: the program does **not** simply replace GBK bytes with UTF-8 bytes. It converts the decoded Unicode text into the STEP-specific `\X2\...\X0\` representation, which is the proper way for STEP interoperability.

### Encoding detection

Each string is classified in the following order:

1. **ASCII** — all bytes < 128, passed through
2. **STEP Unicode** — contains `\X2\` / `\X4\` (including lowercase variants) and is structurally complete (every escape closed by `\X0\`, all other bytes ASCII); otherwise treated as unknown
3. **UTF-8** — decodes as UTF-8 **and the result contains basic-range CJK ideographs**. The ideograph requirement matters because GBK byte sequences are frequently *also* valid UTF-8 (e.g., GBK "未知" = `CE B4 D6 AA` decodes as UTF-8 into δ + Hebrew letters); conversely, genuine UTF-8 Chinese byte sequences are often *also* valid GBK, so UTF-8 is checked before GBK
4. **GBK** — all three checks must pass:
   - The decoded text contains basic-range CJK ideographs (U+4E00–U+9FFF)
   - CJK characters (incl. fullwidth forms) account for ≥ 5% of the text (a deliberately low floor that only filters "mostly ASCII with stray GBK bytes"; too high a threshold would reject legitimate names with long ASCII prefixes, e.g. `RoboMaster 主控模块 MC02 2019 (1).step` is only ~12% CJK)
   - Re-encoding the text as GBK reproduces the original bytes exactly (round-trip consistency)
5. **Unknown** — none of the above; handled as "rather skip than corrupt"

### Safety & robustness design

- **String / comment boundaries**: a single pass correctly distinguishes strings from `/* */` comments — quotes inside comments are not treated as string boundaries and `/*` inside strings is not treated as a comment start
- **Backslash handling**: STEP Part 21 has no backslash escape, so a literal backslash (e.g., in a path) is encoded as `\X2\005C\X0\` instead of being emitted raw (which would collide with escape sequences)
- **Post-conversion self-check**: the output is re-analyzed and the write is aborted if any GBK strings remain
- **Atomic writes**: data is written to a temp file and atomically moved via `os.replace`; a failure never leaves a half-written file
- **Large-file performance**: `mmap` for analysis, linear-time scanning and stitching (two O(n²) issues were found and fixed); files over 4 MB show a scan progress line in a terminal

## Safety policies

The program is conservative: a file is modified **only when strings can be reliably identified as GBK**.

### strict (default)

If **any** string has an encoding that cannot be reliably determined, the whole file is **skipped**.

UTF-8 / STEP Unicode strings are already correct, standard representations and are kept as-is — they are **not** a reason to skip the file. Only confirmed GBK strings are converted.

### convert-gbk-only

Even if some strings cannot be determined, only strings **confidently identified as GBK** are converted; everything else (UTF-8, STEP Unicode, ASCII, undetermined) is preserved. Useful for mixed-encoding files where you don't want to abandon fixing the garbled text just because a few strings are ambiguous.

> This is a deliberate trade-off: **when the encoding cannot be determined with sufficient confidence, preserving the original STEP file is safer than attempting a conversion.**

## Limitations

STEP is a broad standard and different CAD systems implement text encoding differently.

STEP NameFixer currently focuses on this specific scenario:

> **GBK-encoded Chinese text (all strings) in STEP files.**

It is not a general-purpose STEP repair or conversion library. Files using other encoding schemes or containing non-standard metadata are safely skipped.

One more caveat: **GBK and Latin-1 (cp1252) have byte-level ambiguity that cannot be 100% resolved in theory.** The triple validation keeps the false-positive rate very low, but we still recommend:

- Use `--dry-run` first to preview the conversions on important files
- The output is always a **new file**; the original is always kept for comparison

## Feedback

For issues or feature requests, please open an issue at [GitHub Issues](https://github.com/Zayn-Zhong/STEP-NameFixer-for-Fusion360/issues) and include:

- Program version (`python STEP_NameFixer.py --version`)
- The full output when the problem occurs (use `-v` for a detailed traceback)
- A sample file that fails to process, if possible

## License

[MIT License](LICENSE)

Copyright (c) 2025 Zayn-Zhong
