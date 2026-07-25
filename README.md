# CK3 Graphics Diet

**Your huge Crusader Kings III mod list crashes on load, and it is not a broken mod. It is a ceiling on interface graphics.**

This tool finds the uncompressed `.dds` files shipped by the mods you already own, generates DXT5 versions **at the same resolution** into a local mod that loads last, and gets you back under the ceiling. On a 288-mod playset it turned **720 MB of interface graphics into 157 MB** and the game went from crashing every time to reaching the main menu.

It ships no artwork. It reads your installation and writes to your installation.

---

## The diagnosis (this is the part worth reading)

If you run a big mod list, you have probably seen this: the game loads for ten or fifteen minutes and dies with `EXCEPTION_ACCESS_VIOLATION`. You bisect. You find a culprit. You remove it. **It still crashes.** You bisect again, find a different culprit, remove it, and it still crashes. After a week you have five "culprits" and a game that does not start.

Every crash dies at the same place. The last line of `debug.log` is truncated mid-write:

```
[..] Database Node Init Time: CGraphicalUnitTypeAccoladesBigIllustrationsDatabase - 155 ms
[..] Database Node Init Time: CHouseAspirationTypeSmallIconDatabase - 432 ms - 538 ms including dependenc
```

That is the game building its interface icon databases, right before the main menu appears. No installed mod adds house aspirations, so nothing is "breaking" that node. It is simply where the fuel runs out.

### The evidence that it is a ceiling, not a culprit

Holding one specific pair of mods fixed and varying the rest of the list, the outcome tracks the *total*, and does not care which mod is added last:

| original mods enabled | result |
|---|---|
| 29, 34, 35, 35, 35, 36, 36, 36 | reaches the menu |
| 37, 40, 52 | crashes |

The three mods that could each be "the 37th" were all innocent on their own **and in pairs**. Only the total mattered.

Two controls confirm it:

- **Same count, less graphics.** Take the crashing 37-mod set, swap one graphics-heavy mod for a mod with zero graphics files. Same number of mods, ~880 fewer images. **It reaches the menu.**
- **Same mods, less graphics.** Take the exact same crashing 37-mod set and add nothing but a recompressed-graphics override. **It reaches the menu.**

So bisection can never converge: whichever mod sits on the boundary looks guilty, and removing it just lets another mod take its place.

### Why it happens

Many mods ship `.dds` files **uncompressed**, at 4 bytes per pixel. Measured on one real playset:

| mod | uncompressed interface graphics |
|---|---|
| Muslim Enhancements | 153 MB of 207 MB (a single 1920x1080 bookmark: **8.3 MB**) |
| Oriental Empires | 158 MB |
| RICE | 88 MB |
| Character UI Overhaul | 67 MB |

The weight is not in the small icons. It is in **bookmarks, loading screens and event illustrations**, which are exactly what the game loads as it prepares the main menu.

DXT5 (BC3) stores the same image at 1 byte per pixel. Same dimensions, same look, a quarter of the footprint.

---

## Quick start

Requires Python 3.8+. Nothing else.

```bash
python3 ck3_gfx_diet.py scan            # how much is there to gain?
python3 ck3_gfx_diet.py build --enable  # generate the mod and put it last in the playset
```

Then launch the game. If you skip `--enable`, enable the generated mod yourself and **put it last in the load order** — it works by overriding, so anything loading after it wins.

```
$ python3 ck3_gfx_diet.py scan
mod folder:      /home/you/Documents/Paradox Interactive/Crusader Kings III/mod
workshop folder: /steam/steamapps/workshop/content/1158310
  load order read from dlc_load.json (288 enabled mods)

scanning 288 mods (this can take a few minutes on a cold disk)
  scanning 132/288 mods, 21 files so far...
scanned 288 mods in 47.2s
uncompressed files found: 5,563
  they take now  720 MB
  after the diet 157 MB
  SAVED          563 MB

heaviest files:
     9.8 MB  2200x880   gfx/interface/illustrations/decisions/ce_decision_medieval_town.dds
     7.9 MB  1920x1080  gfx/interface/bookmarks/bm_1066_caliphates_in_turmoil.dds
```

Still crashing after the diet? Add `--resize 50`, which halves each side of the biggest illustrations for another factor of four. Visually it costs you a slightly softer bookmark; mechanically it buys a lot of room.

## Options

| option | what it does |
|---|---|
| `--all-installed` | scan every installed mod (default: only the ones in your playset) |
| `--resize 50` | scale each side to 50%, another 4x saving on top of DXT5 |
| `--min-kb N` | skip files under N KB (default 32) |
| `--out-name NAME` | name of the generated mod (default `zz_gfx_diet`) |
| `--enable` | add the mod last in `dlc_load.json` and in the launcher database (backs both up first) |
| `--force` | reconvert files already produced by a previous run |
| `--jobs N` | parallel conversions |
| `--mod-dir` / `--workshop-dir` | force the paths if autodetection gets them wrong |
| `--include-portraits` | also convert `gfx/portraits` — **not recommended**, see below |

## How it works

1. Reads the **real load order** from `dlc_load.json`, and by default only looks at the mods actually in your playset. This matters: when two mods ship the same file path, the game keeps the last one, and the diet has to recompress *that* one.
2. Scans `gfx/interface` for `.dds` files whose size is about 4 bytes per pixel, meaning uncompressed. Already-compressed files are skipped, not touched.
3. Re-encodes each to DXT5 at the same resolution, into `mod/zz_gfx_diet/` with the same relative path, so it overrides by position in the load order.
4. Writes the `.mod` descriptor. Nothing in your existing mods is modified, ever.

It is **idempotent**: rerun it after subscribing to new mods and it only converts what is new.

Four encoders, in order of preference: `texconv` (DirectXTex), ImageMagick, the built-in encoder accelerated with numpy, and the built-in encoder in pure Python. The built-in one is a complete BC3 encoder (bounding-box endpoints plus a least-squares refinement pass); measured against ImageMagick on real mod files it comes out slightly ahead on RMSE at byte-identical file sizes.

## What it deliberately does not do

- **It does not touch `gfx/portraits` by default.** Gene textures, normal maps and masks have to be in the exact formats the game expects, and recompressing them can wreck faces. The `--include-portraits` flag exists, prints a warning, and you probably should not use it.
- **It does not modify your installed mods.** Everything goes into one new folder you can delete.
- **It does not resize by default.** Same pixels unless you ask for `--resize`.
- **A file that fails to convert is left out**, so the mod's original is used and you never get a missing image.

## Do not publish what it generates

The generated mod contains recompressed copies of other authors' artwork. Keep it local. The tool is the thing that is shareable, which is exactly why it works this way.

If you are a mod author reading this: `scan` doubles as a bug report on your own mod. Recompressing your bookmarks and illustrations to DXT5 costs your users nothing visually and saves them tens or hundreds of megabytes. Six or seven of the heaviest mods fixing this upstream would make this tool unnecessary.

## Is `scan` safe to run?

Yes. `scan` opens files for reading and prints. It writes nothing at all. Only `build` creates
anything, and it only ever creates one new mod folder. `--enable` is the single flag that
touches your setup: it appends one line to `dlc_load.json` and one row to the launcher
database, backing both up first.

## Caveats

- Rerun the tool after a heavy mod updates, otherwise the diet keeps overriding with the older image.
- Tested on CK3 1.19 with a 288-mod playset on Windows and WSL.
- The graphics ceiling is not a documented number. It clearly depends on total interface graphics and probably on your GPU and driver too. The diet moves you away from it; it does not make it infinite.

## Licence

MIT. No warranty. If it eats your playset, you still have the backups it made.
