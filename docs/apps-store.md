# Publishing on the Odoo Apps store (apps.odoo.com)

The repository is prepared for the store; publishing is the founder's step, from Fivenines'
odoo.com account. Nothing here publishes anything by itself.

## What the store expects (checked on 2026-11-30)

| Point | What we found | Source |
|---|---|---|
| Repository and series | Registered as `ssh://git@github.com/<org>/<repo>#<branch>`; the branch is named exactly like the series (`16.0`, `17.0`...). The same module name on several series branches is one listing with several versions. | [Apps FAQ](https://apps.odoo.com/apps/faq), [forum](https://www.odoo.com/forum/help-1/how-to-create-repository-in-odoo-app-store-133701), [publisher's write-up](https://flexigotech.com/en/blog/publicar-modulo-odoo-app-store.html) |
| Layout | Each module in its own folder at the repository root (a manifest at the root itself gives "No module found"). Ours: `fivenines_monitoring/` at the root. | [forum](https://www.odoo.com/forum/help-1/repository-module-odoo-apps-260555), [example PR](https://github.com/buya-v/asla_odoo_client/pull/6) |
| Version | "should include the Odoo version and follow major-minor-bugfix semantics (e.g. 10.0.1.1.3)"; "any error will unpublish all the modules from your repository". Our tree keeps `x.y`; each series branch carries `<serie>.x.y` (below). | [Vendor guidelines](https://apps.odoo.com/apps/vendor-guidelines), "Application Manifest" |
| Description | `static/description/index.html`: no JavaScript, Bootstrap classes, only the color, font-\*, margin-\*, padding-\* and border-\* attributes, images from `static/description` (PNG, GIF, JPEG), every other external link invalidated, in English. The manifest's `website` key carries fivenines.io. | [Vendor guidelines](https://apps.odoo.com/apps/vendor-guidelines), [Apps FAQ](https://apps.odoo.com/apps/faq) |
| Images | The cover image (thumbnail) is the manifest's `images` key (first entry); "the first picture with a name ending with '_screenshot' will be selected and displayed as big screenshot". The icon is `static/description/icon.png`. Not in the FAQ, seen on our listing (2026-11-30): the card of "Apps you published" also shows the first `_screenshot` picture, cropped. So the banner is both: `banner_screenshot.png`, first in `images`, and the only `_screenshot` file (a test checks it). | [Apps FAQ](https://apps.odoo.com/apps/faq), our 19.0 listing |
| License | The `license` key is mandatory (default "Other Proprietary"); LGPL-3 is the recommended open-source license. Without a price, the app is free. | [Vendor guidelines](https://apps.odoo.com/apps/vendor-guidelines), [Apps FAQ](https://apps.odoo.com/apps/faq) |
| Deploy on Odoo.sh | Shown by default on a free app, with nothing in the manifest (no official page states it; an accepted forum answer does, and listed free apps show it). | [forum](https://www.odoo.com/forum/help-1/information-in-manifest-for-module-on-appsodoocom-233931) |
| Odoo Online | Not supported: it installs no third-party module. | issue #23 |

## The series branches

The store reads `16.0` ... `20.0`. They are never edited by hand: on every release tag, the
release workflow (`series-branches` job) moves them with `tools/sync_series_branches.sh`. Each
branch gets one commit per release, on top of the tag, that only sets the manifest version to
`<serie>.x.y` (the guideline above); its parents are the previous branch head and the tag, so
the push is a fast-forward, never forced. A branch edited by hand, or a tag older than the
branch's release, makes the job fail. By hand (e.g. the first sync):
Actions > "Series branches" > Run workflow (tag, dry run first).

A database installed from the store (`<serie>.x.y`) and one installed from the zip (`x.y`,
which Odoo prefixes with the serie) hold the same installed version, and the next release's
`migrations/x.y/` runs from either: CI checks both on every serie
(`FIVENINES_FROM_SERIE` / `FIVENINES_TO_SERIE` in `tools/check_release_zip.sh`).

## Before publishing

1. Done (2026-11-30): the store page's images are real.
   - `banner_screenshot.png` (1120x560): the cover, the big screenshot and the card. The
     marketing pages' gradient, the Fivenines mark, the words and the "Odoo databases" page in a
     window (module 1.7, the founder's choice "B"; its copy of that page is
     `tools/store_banner/databases.png`).
   - `settings.png`: the module's settings screen in Odoo, with real figures (a push that
     counted requests and workers), cropped to the form.
   - `databases.png`: the Fivenines "Odoo databases" page, in the "Group: health" view.
   - `database.png`: one database's page (acme-production: its KPIs and two 24 h charts).

   The two Fivenines pages come from a fivenines_server development database with demo data, the
   "Demo" organization, cropped to the page content (no sidebar, no account). Refresh them the
   same way, keeping the file names, and never name another file `..._screenshot.png`: the banner
   stays the cover, the big screenshot and the card (a test checks it).

   **Same height (module 1.8):** the store page shows `databases.png` and `database.png` side by
   side, so they have identical pixel sizes (1356x743 today; a test checks it). Crop both to the
   same height. The list shot uses the "Group: health" view so that a row divider lands on that
   shared height, rather than a row cut in half.
2. Release (the tag moves the series branches).

## Publishing (the founder, from Fivenines' odoo.com account)

1. On https://apps.odoo.com/apps/upload register ONE series first:
   `ssh://git@github.com/Five-Nines-io/fivenines_odoo.git#19.0` (public repository: nothing to
   authorize).
2. Check its listing: the version reads `19.0.x.y`, the description, cover and screenshots show,
   "Deploy on Odoo.sh" is there, and the module installs (Download, or Deploy on Odoo.sh on a
   test project).
3. Then register `#16.0`, `#17.0`, `#18.0` and `#20.0`.

## Regenerating the images

- `python3 tools/make_icon.py fivenines_monitoring/static/description/icon.png`
- `tools/render_banner.sh` (the banner, `banner_screenshot.png`): renders
  `tools/store_banner/banner.html` in headless Chrome at 1120x560, scale 1, with its own copy of
  the list page (`tools/store_banner/databases.png`, the one approved with banner B) in its
  window. Needs google-chrome or chromium and the network (Inter from Google Fonts). Replacing
  that copy changes the banner: a founder's call.
- `python3 tools/screenshot_settings.py <odoo url> <database> <out.png>` (the settings screen of
  a running Odoo enrolled to the stub, after real traffic and a push that counted it, so "Last
  push" reads requests and workers), then crop to the form and downscale to 1600 px wide.
- `databases.png` and `database.png`: screenshots of the Fivenines pages on a fivenines_server
  development database with demo data (the "Demo" organization), see "Before publishing".
