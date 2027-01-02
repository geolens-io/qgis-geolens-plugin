# GeoLens for QGIS

A QGIS plugin for working with GeoLens datasets and publishing layers and web maps. It brings the [GeoLens](https://github.com/geolens-io/geolens) catalog workflow from [GeoLibre](https://github.com/opengeos/GeoLibre) into QGIS.

![The GeoLens panel and Browser entries in QGIS, with major Atlantic hurricane tracks from the GeoLens demo over OpenStreetMap](.github/assets/qgis-geolens.png)

*Basemap © OpenStreetMap contributors.*

## Features

- Keep several saved connections, each with its own server URL and authentication. Add the public GeoLens demo or the GeoLibre datasets server as an anonymous connection from the sample list. Private data uses an API key kept in the QGIS authentication database, or pasted for one session.
- Search the catalog, filter by vector or raster, and sort by best match, title or newest. Each row shows its feature or band count, and hovering shows a quicklook preview.
- Add vector datasets as signed Mapbox Vector Tile layers with automatic token renewal.
- Add raster datasets as server-rendered XYZ tile layers.
- Load vector datasets through OGC API Features, optionally clipped to the current map extent.
- Added layers carry the dataset's title, description, keywords, licence, extent and a link to its GeoLens page in their QGIS layer metadata.
- Open a dataset's GeoLens metadata page.
- Find datasets in the QGIS Browser panel under GeoLens, listed by saved connection. Double-click or drag one onto the map to add its tiles, or right-click to add editable features or open its metadata page.
- Edit loaded feature layers in QGIS and synchronize creates, updates, and deletes back to GeoLens when the server permits editing. Sync sends only the fields you changed, stops if the dataset was re-imported on the server, and reports fields you removed instead of clearing them on the server.
- Publish a project's layers and a web map to GeoLens with **Share as Web Map**, or layers on their own with **Share as Web Layer**. See [Publish layers and web maps](#publish-layers-and-web-maps).
- Open the About dialog from **Web → GeoLens**. The interface is translated into Spanish, French, German and Chinese.

## Install

In QGIS 3.44 through 4.x, open **Plugins → Manage and Install Plugins**, search for **GeoLens** and click **Install Plugin**. Open it from **Web → GeoLens** or the toolbar. The plugin's listing is at [plugins.qgis.org](https://plugins.qgis.org/plugins/geolens_qgis/).

## Install for development

Clone the repository and link its plugin directory into your active QGIS profile:

```bash
git clone https://github.com/geolens-io/qgis-geolens-plugin.git
cd qgis-geolens-plugin
python install.py
```

Restart QGIS, enable **GeoLens** in **Plugins → Manage and Install Plugins**, then open it from **Web → GeoLens** or the toolbar.

The default Linux profile is `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins`. Override it when needed:

```bash
python install.py --plugin-dir /path/to/profile/python/plugins
```

## Usage

1. Pick a saved connection, or click **New** to add one with a name, a server URL and optional authentication. **Add a sample server…** adds the GeoLens demo or the GeoLibre datasets server.
2. Click **Connect**. For a private server, paste an API key first. Tick **Save API key in the QGIS authentication database** to keep it with the connection.
3. Search, filter and select a dataset.
4. Choose **Add tiles** for scalable viewing, or **Add features** for attributes and editing.
5. Pause Sync during upgrades and rollbacks. Wait until your administrator confirms that every GeoLens API instance runs 1.38 or later. Even if you loaded the layer from 1.38, any update or deletion can reach a 1.37 instance. It ignores the feature version and can overwrite or delete newer edits without warning.
6. For an editable feature layer, save your edits. If QGIS groups edits across layers, stop editing the group even if you already saved. Select the layer in the Layers panel, and click **Sync selected GeoLens layer edits**.

GeoLens writes are per-feature and are not transactional. The plugin reports partial failures and requires confirmation before deleting server features.

Wait for Sync to finish before unloading or updating the plugin. If you interrupt Sync, check which edits reached GeoLens before retrying. The server can still apply a request the plugin already sent.

**Synchronize or export before you quit QGIS.** Edits you save in a layer added with **Add features** go to a temporary file on your computer until you synchronize them. The plugin keeps that file when you quit with edits it hasn't sent, so a saved project still shows them, but your system can delete temporary files at any time. If QGIS has shown "Two layers were editing the same file", export both layers before you quit. When there is no room for a second file, the plugin moves the original layer into memory, and a saved project can't keep its edits. Such a layer's source, under **Layer Properties → Information**, starts with `/vsimem/`. After a restart you can't synchronize that layer. Export it, use **Add features** again and apply your edits to the fresh copy.

Keep the `_geolens_gid` column. Leave its value unchanged on existing features and clear it on new copies. If Sync reports that it can't match the IDs, export your edits before reloading the layer with **Add features**.

If the server rejects your update or deletion because someone else edited or deleted the feature, GeoLens keeps their change and yours stays local. Other features can still sync. Export your local edits, then use **Add features** to load a separate copy. Compare the two and apply the changes you want to keep to the fresh copy. Retrying the old copy won't resolve the conflict.

In a layer from **Add features**, QGIS lists number fields as decimal, even those that hold whole numbers in GeoLens. Otherwise its form would round 2.5 to 3 or clear 3,000,000,000 in a field that held only small whole numbers. If you enter a value that doesn't fit the GeoLens field, such as 2.5 in a whole-number field, Sync names the field and sends nothing until you correct it. Whole-number fields with a value of 9,007,199,254,740,992 or more, positive or negative, stay integers in QGIS. A whole-number field that held only smaller values when you loaded it can't take a number that large from QGIS, so Sync names it and sends nothing.

A number or yes/no field that has no values yet appears as text in QGIS. Type a plain number with a decimal point, such as 2.5, or type true or false. Sync sends it as a number or a yes/no value, and the field appears with its own type the next time you use **Add features**.

If Sync reports that QGIS can't read the saved values of a field exactly, nothing was sent. QGIS works out a field's type from its values each time it opens the file, and some values change on the way. In a text field whose values all look like times, `10:11` becomes `10:11:00.000`. If some look like times and the rest like dates, QGIS puts quotation marks around any text you enter. In QGIS 4.4.0, one integer of -1,000,000,000,000,000,000 or lower makes QGIS round all the large integers in that field. Use **Add features** to load a fresh copy, redo your other edits there, and change that field in GeoLens. Moving or deleting a feature or clearing a value doesn't depend on how QGIS reads a field, so Sync still sends such edits when no new value in the field is waiting to be sent.

If Sync reports that QGIS may have changed a number you entered, nothing was sent either. QGIS could keep only whole numbers of a limited size in that field and may have rounded or cleared what you typed. Use **Add features** to load a fresh copy, then redo your edits there.

Sync can't detect these changes, which QGIS makes to a number before it is saved. Check the number in the form or table before you synchronize:

- In a whole-number field that stays an integer in QGIS because of a very large value, the form and the table ignore a decimal point and any digit that doesn't fit, so 2.5 becomes 25. The field calculator rounds 2.5 to 3. In QGIS 3.44 it can also turn a number below -9,223,372,036,854,775,808 into an unrelated one.
- A number too large for a decimal field, such as 1e400, clears the value.
- If QGIS uses an English locale, `1,5` is read as 15. Type `1.5`.
- Decimal numbers keep about 17 digits. Further digits are rounded.

In a whole-number field that stays an integer in QGIS, Sync refuses 9,223,372,036,854,775,807 and -9,223,372,036,854,775,808, because QGIS stores one of them when a number is too large.

Messages about edits that weren't sent stay until you close them. If several features conflict, or to read a message again, open the **GeoLens** tab in the QGIS **Log Messages** panel. It lists all affected server feature IDs.

Synchronize needs GeoLens 1.38 or later and edit access to the dataset. Without either, **Add features** loads the layer read-only and says why. Loading and publishing still work on older servers. If a server goes back to an older version after you loaded a layer, Sync updates and deletes nothing more. Sync needs a version for each feature it updates or deletes. If features changed while loading, the server doesn't provide versions or the downloaded layer contains a negative GeoLens feature ID, you can view that copy but can't sync it. An ID of zero is valid.

After creating a feature on GeoLens 1.38, use **Add features** before editing or deleting it again. The server returns the new ID without a version. Sync keeps the ID, so retrying won't create the feature a second time. If you see a version warning after updating an existing feature, reload it the same way.

Avoid replacing a dataset while someone is adding features. A replacement between the last check and a new feature's arrival can receive that feature. Check the server before trying again.

## Publish layers and web maps

### What you need

- A GeoLens server running 1.35.0 or later. With 1.37.0 or later, the legend also lists each rule of a layer styled by rules.
- A saved connection with an API key that has the **Publish** or **Full** scope. A Publish key can't make anything public.
- A GeoLens account with the upload permission. Publishing a map also needs the permission to edit metadata.

### Share a web map

1. Open **Web → GeoLens → Share as Web Map…** and choose a saved connection. To publish layers without a map, select them in the Layers panel and choose **Share as Web Layer…** instead.
2. Under **General**, enter a name and choose a sharing level. **Private (owner and administrators)** can be widened to groups you pick. For each server, the project remembers the name, description, tags, collection and ticked layers of the last publish. If you share several web layers whose remembered values differ, each layer keeps its own unless you type a value for all of them. If someone renamed the map in GeoLens, the dialog shows that name.
3. Under **Configuration**, choose the layers to include. A layer that is switched off, or is in a group that is switched off, is marked as hidden. It starts unticked unless this project already published it to that server. If you switch a layer on in QGIS while the dialog is open, the mark goes away but the layer stays unticked until you tick it. If you share with everyone, Analyze says how many hidden layers will become public. A layer you untick isn't uploaded and its name isn't sent, unless another layer you publish uses it. If you published it before, it leaves the map, and its dataset and sharing in GeoLens stay as they are. Fields that a layer gets from another one, through a join, an expression or a virtual layer, are published with it. For a join to a table that isn't published itself, Analyze names the layer and the table, and removing the join leaves those fields out. You can publish only a layer's selected features. A layer with a filter publishes only the features that match it, except a layer you added from the same GeoLens server: the map shows its whole dataset, and Analyze warns you.
4. Click **Analyze**. It lists what will be published, what GeoLens can't keep and anything you have to fix first. It can upload files temporarily to check them, but it changes nothing you have published. Edits you haven't saved in QGIS are published too, and Analyze points them out. It also names the fields you hid in a layer's form: GeoLens hides them in pop-ups, but anyone who can open the dataset can read them.

   The plugin asks you to run Analyze again if you then change which layers are included, or an included layer's name, data source, metadata, features, fields, joins, selection, filter, style, opacity, order, group, visibility or scale range, or if you change the basemap. It doesn't notice changes made outside QGIS, such as another program editing the source file or database, edits to a joined table that isn't in the list, edits to an unticked layer that a published layer reads through an expression or a virtual layer, or a script that writes straight to a layer's data provider.
5. Click **Publish** and follow the progress in **GeoLens Jobs**. The result has a link to the map.
6. Save the QGIS project. It holds the links to the map and datasets, and publishing again from it updates them instead of making new ones.

Before a publish replaces anything, a warning names the items. **Compare** lists the changes, and **Publish as new** leaves the existing items alone and creates new ones. You can also tick **Publish as new** before you run Analyze, which helps when an error keeps the update from going through. A new copy never opens to more people than its original without a question: the plugin lists each such item with who can open it now and who could open the copy. By default the copy is shared like its original. If a publish as new stops early, the project remembers the new items. The next publish tries to resume with those items and asks again before it opens a copy to more people. If the map or a dataset was deleted in GeoLens, Analyze says that the publish makes a new one. By default a republish keeps the map's styling if someone edited the layer styling in GeoLens. You can choose to replace it with the project's.

### What carries over

- Vector layers and tables from any source QGIS can read are copied to GeoLens. Tables aren't shown on the map. Layers you added from the same GeoLens server aren't uploaded again. The map uses their existing dataset.
- Dates and timestamps keep their type. A time of day arrives as text, such as 09:05:00. JSON and list fields keep their values.
- Spatial bookmarks, with their rotation.
- Vector styles: single symbol, categorized, graduated, rule-based, heatmap, point cluster and 2.5D. Any other renderer is published as a single symbol.
- Labels that show one field, with their font size, colour, halo and scale range. Expression, rule-based and heatmap labels aren't published. Labels use GeoLens's own font. Analyze says so for a layer whose font isn't the default one.
- Layer order, visibility and opacity. Each top-level group becomes a folder, and groups inside it are folded into that folder.
- GeoTIFF rasters whose data is all in one file, drawn in GeoLens's default raster style. Statistics that QGIS saves beside a GeoTIFF (`.aux.xml`) and external overviews (`.ovr`) aren't needed and aren't uploaded. A GeoTIFF with any other sidecar file is skipped, and so is one whose `.aux.xml` holds anything else, such as a CRS or a no-data value. Other raster formats are skipped too.
- The basemap, when the server offers the same one. Other tile and web service layers are skipped.

Analyze lists each layer it skips and the style settings it knows GeoLens can't keep. Check the published map for smaller differences.

### Limits

- **Another publish can finish after Analyze.** Even if Analyze says a layer is unchanged, the plugin asks before publishing it again. If another session publishes a different version in the meantime, **Continue** can replace that version. Run Analyze again if you're unsure, or choose **Publish as new** to keep both versions.
- On older servers, A099 may say "GeoLens didn't confirm the earlier publish." This can happen if you saved the project while publishing and QGIS closed unexpectedly, even before it sent the request. Wait and run **Analyze** again to find items the server finished creating. If an item is still missing, the plugin can't safely reuse its key. Select that message for the item and click **Run fix** to prepare a new copy. If the earlier publish finishes later, you may get two copies.
- A bug in QGIS, seen on QGIS 4.4 for macOS, can in rare cases keep a background step from starting. If Analyze or Publish shows no progress, click **Cancel Analyze** or **Cancel Publish**, then run Analyze again. If the dialog doesn't get past reading the server's capabilities, close it and open it again.
- The basemap isn't published while an unticked tile layer lies below it.
- Publishing replaces a dataset as a whole. It doesn't merge your features with edits made in GeoLens.
- GeoLens holds a new version of a published dataset that no longer has some of its fields, for example after you remove a join. The job shows **held for review**, and the old fields and values stay until someone accepts it in GeoLens.
- If a published dataset has a row retention rule and its new data has rows older than the rule keeps, GeoLens 1.38.0 or later pauses the rule and deletes no row. When the import that pauses the rule finishes, **GeoLens Jobs** names the dataset, and so does the result if the publish was still waiting for it. While the rule stays paused, a later publish of old rows doesn't report it again. The dataset's page shows the pause until someone saves the rule or turns it off. To turn retention on again, review it under **Structure → Retention** on the dataset's page and save it.
- One publish holds up to 100 datasets and 200 map layers.
- If the project is closed without saving after a publish, its links are lost and the next publish creates new items. Restore them from a copy of the project that still has them.

### Before you change plugin versions

Updating or removing the plugin deletes the temporary files behind layers added with **Add features**. From 0.3.0 on, a file on disk stays if it has edits you haven't synchronized or its layer is in edit mode. A layer the plugin moved into memory lasts only until you close QGIS, so export it first. Still save a copy of those edits, and check recently synchronized features on the server. To go back, install [0.2.2 from GitHub](https://github.com/geolens-io/qgis-geolens-plugin/releases/tag/v0.2.2) with **Install from ZIP**. Published maps and datasets stay on the server.

Plugin 0.2.2 sends no feature versions, even to GeoLens 1.38. If you roll back to 0.2.2, agree on one editor per feature and use **Add features** to load a fresh copy before editing. Sync can overwrite or delete someone else's changes without warning.

## Keys and authentication

Each connection has its own authentication configuration. In the connection dialog you can choose an existing configuration or paste an API key. A pasted key is saved as an API Header configuration (`X-Api-Key`) in the QGIS authentication database, encrypted with the QGIS master password, and the connection uses that configuration. A key pasted in the panel and not saved stays in memory for the QGIS session, for that connection only.

A key or configuration is sent only to the server it was saved for, matched by scheme, host and port. A configuration you create yourself needs its URL set to that server, or the connection won't use it. The connection dialog deselects a configuration that doesn't match the URL you enter, and selects it again if you change the URL back.

Earlier versions kept the key in plain text in the profile settings. Opening the GeoLens panel moves such a key into the authentication database, attaches it to a connection for the server it was saved with, and deletes the plain-text copy. QGIS may ask for your master password. If the move fails or you cancel the prompt, the key stays where it was and the panel tries again in your next QGIS session. Until then the panel fills the key in only for a connection to that server. A key saved without a server URL isn't moved; paste it again.

No key is written to a layer source or a project file. Private vector and raster tiles load with a short-lived signed token that the plugin renews while the layer is open. A saved project keeps the last token, which expires within minutes, so a reopened project shows private tiles again once you re-add the layer from the GeoLens panel.

## Development

Most tests need only PyQt6, which CI runs on Python 3.10 to 3.13 with a Qt stub in place of QGIS:

```bash
pip install PyQt6 pytest
python -m pytest tests -v
python -m compileall -q geolens_qgis
python package_plugin.py
```

Tests that need pytest-qgis are skipped there. CI runs the full suite with pytest-qgis inside the `qgis/qgis` images for QGIS 4.2, QGIS 4.4 and the 3.44 LTR; the workflow pins each image by digest. To do the same locally:

```bash
docker run --rm -v "$PWD":/src:ro -e QT_QPA_PLATFORM=offscreen qgis/qgis:4.2.2 sh -c \
  'cp -r /src /w && cd /w && python3 -m pip install -q --break-system-packages pytest-qgis==5.0.1 && python3 -m pytest tests -q'
```

Use `qgis/qgis:4.4.0` for QGIS 4.4 and `qgis/qgis:3.44.14` for the LTR. The images are built for amd64, so on an ARM machine add `--platform linux/amd64`.

`python scripts/update_translations.py` refreshes the `.ts` files from the `tr()` calls and compiles the `.qm` files; it needs `lrelease`, so run it inside a `qgis/qgis` image.

The generated `dist/geolens_qgis-<version>.zip` has the directory layout expected by the QGIS Plugin Manager.

## Project structure

```text
geolens_qgis/
├── dialogs/
│   ├── geolens_dock.py      # Catalog, layer, and edit-sync panel
│   ├── connection_dialog.py # New and edit connection dialog
│   ├── publish_dialog.py    # Share as Web Map and Share as Web Layer
│   ├── jobs_dock.py         # GeoLens Jobs panel
│   └── result_card.py       # Links and audience after a publish
├── publish/                 # Analyze, export, publish manifest and upload
│   └── style/               # QGIS symbology and labels to GeoLens styles
├── i18n/                    # Spanish, French, German and Chinese translations
├── icons/                   # Toolbar and About SVG assets
├── browser.py               # GeoLens entries in the QGIS Browser panel
├── client.py                # Dependency-free GeoLens API client
├── connection.py            # Server, QGIS auth config and network transport
├── connections.py           # Saved connections and the 0.1.0 settings migration
├── i18n.py                  # tr() helper
├── layer_info.py            # QGIS layer metadata from a dataset record
├── plugin.py                # QGIS lifecycle, menu, toolbar and About dialog
├── metadata.txt
└── LICENSE
tests/                       # API, package, connection, sync, publish and PyQt6 import tests
scripts/
├── update_translations.py   # Translation refresh and .qm build
└── upload_to_qgis_plugin_repo.py
install.py                   # Cross-platform development installer
package_plugin.py            # QGIS repository archive builder
.github/workflows/           # CI and release publishing
```

CI runs pre-commit, Bandit, the PyQt6 smoke tests and the QGIS suites.
Publishing a GitHub release builds and attaches the plugin archive; when QGIS
repository credentials are configured, the same workflow uploads it to
plugins.qgis.org.

## License

MIT
