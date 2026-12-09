# Trail Log map server

Serves your own free maps to the app:

| File | What it is | Free source | Credit to show on the map |
|---|---|---|---|
| `roads.pmtiles` | Roads, places, labels | OpenStreetMap (through Protomaps) | © OpenStreetMap contributors |
| `imagery.pmtiles` | Satellite map, 10 m per pixel, cloud-free | Sentinel-2 (Copernicus) | Contains modified Copernicus Sentinel data (year) |

The server turns each file into ordinary map tiles:

```
https://YOUR-DOMAIN/roads/{z}/{x}/{y}.mvt
https://YOUR-DOMAIN/imagery/{z}/{x}/{y}.jpg
```

Everything in this folder was tested on a Windows PC with Docker (compose file, builder image, roads and
imagery builds for a small area, serving real tiles). A full-size build has not been timed.

## What is in the folder

- `docker-compose.yml`: three services. `tiles` serves the map files. `style` serves the map style (`/style.json`). `builder` makes the files, and sits idle until you start a job.
- `Dockerfile.builder`: the builder image (Python, the pmtiles tool, Sentinel-2 libraries).
- `style/`: the map style file and the small web server that serves it. The file is generated from the app's own style code; a unit test keeps the two identical.
- `scripts/build_roads.sh`: cuts your area out of the newest Protomaps OpenStreetMap build (minutes).
- `scripts/build_imagery.sh` / `build_imagery.py`: builds the satellite map (hours).
- `scripts/area.sh`: the areas. `AREA=start` is about 200 km x 190 km around your first desert trips.
  `central` is Riyadh to the Eastern Province. `ksa` is the whole country.
  Or set your own: `BBOX=minLon,minLat,maxLon,maxLat`.

## Before you start

1. **Can phones reach the server from the internet?** Turn Wi-Fi off on a phone and open
   your server's web address. If it only opens inside a company network or VPN, the app will not work in the desert.
2. **HTTPS.** The app needs an `https` address. Coolify creates the certificate for you once a public domain points at the server.
3. **Disk space.** Check with `df -h` in the Coolify terminal. Plan for:
   - `start` area: about 1 GB of finished maps plus 8 to 10 GB of temporary downloads while building.
   - Bigger areas need proportionally more. `ksa` imagery needs about 150 GB free (see "Whole of Saudi Arabia").
4. **The server is shared.** Tell its owner. The builder is limited to 6 CPUs and 8 GB of memory in `docker-compose.yml`.

## Step 1: get this folder into a Git repository

Coolify builds from a Git repository. Use this repository directly, or copy this folder into your own.
If the repository is private, Coolify needs a deploy key or a GitHub App to read it. A public repository needs nothing.

## Step 2: deploy in Coolify

1. Open your project, then **+ New Resource**, then **Private Repository (with Deploy Key)** or
   **Public Repository** if you made it public.
2. Pick the repository and branch. Set **Build Pack** to **Docker Compose**. Leave the Compose location as `/docker-compose.yml`.
3. In the resource's settings, give the **`tiles`** service a domain such as `https://maps.example.com`
   (port 8080). Create a DNS record for that name pointing at the server, or ask whoever manages the domain.
   Also give the **`style`** service the same host with the path `/style.json` (port 80). The app's offline
   downloader needs the map style at a web address, and this tiny service serves it.
   (Coolify removes the path before passing the request on, so the service answers at both `/` and `/style.json`.)
4. Press **Deploy**. All three services should show as running.

## Step 3: build the maps

In Coolify open the resource, choose the **builder** service, then **Terminal**.

Roads (minutes):

```
AREA=start /app/build_roads.sh
```

Satellite map (hours). Run it in the background so closing the browser does not stop it:

```
AREA=start nohup /app/build_imagery.sh > /work/imagery.log 2>&1 &
tail -f /work/imagery.log
```

The log shows the scenes found, the downloads, and `N/M tiles`. When it prints `Done:` the file is ready.
The `tiles` service finds new files by itself. There is no need to restart it.

## Step 4: check it

Open these in a browser (use your own domain). Tile numbers must be real ones for your area:

- A roads tile, for example `https://maps.example.com/roads/14/10362/7006.mvt`, should download a small file (not "Archive not found").
- A satellite tile, for example `https://maps.example.com/imagery/14/10362/7006.jpg`, should show a picture once the imagery build has finished.
- The information pages `/roads.json` and `/imagery.json` only work if you add `--public-url=https://maps.example.com` to the `tiles` command in `docker-compose.yml`. The app does not need them.

Then put the address in `secrets.properties` as described under "Pointing the app at your server" below.

## Colours

Sentinel-2 desert sand looks washed out with the standard settings, so the builder uses its own stretch.
To try other looks on one tile without a full build:

```
python /app/build_imagery.py --bbox 47.685,25.185,47.695,25.195 --remote --preview /work/try.jpg \
  --black 0.03 --white 0.42 --gamma 1.6 --saturation 0.65
```

The defaults are those values. Lower `--white` or raise `--gamma` for a brighter picture. Lower `--saturation` for calmer colours.

## Whole of Saudi Arabia (plain 10 m map)

`AREA=ksa` builds the whole country, clipped to its outline (the sea and the neighbouring countries are left out):
about 430,000 tiles at zoom 14. The build works in blocks of 3 degrees, so only one block of Sentinel-2 scenes is on disk
at a time, and if it stops (restart, power cut) you start the same command again and it continues where it left off.

1. **Disk.** Expect roughly 30 to 55 GB for the finished file, plus the same again while building, plus about 20 GB of scenes.
   Have about 150 GB free (`df -h` in the Coolify terminal). This is an estimate: the first blocks will show the real size.
2. In the **builder** terminal:
   ```
   AREA=ksa nohup /app/build_imagery.sh --chunk-deg 3 --workers 6 > /work/imagery_ksa.log 2>&1 &
   tail -f /work/imagery_ksa.log
   ```
   It takes about a day or two. The map file in `/data` is only replaced at the very end, so the running map keeps working.
3. If some blocks could not be downloaded (the log says "skipped"), nothing is written yet. Run the same command again
   to retry just those blocks.
4. To start over from nothing, delete `/work/tiles.sqlite` first.

## World overview and the Middle East (roads and names)

The app draws land, sea, borders and place names from two files, so a zoomed-out map is never blank:

- `world.pmtiles`: the whole world at low detail (zoom 0 to 6, about 45 MB). The app stretches it at closer zooms.
- `roads.pmtiles`: roads and names in detail. `AREA=me` covers the Middle East, Egypt and Turkey to Iran and Yemen
  (about 4.3 GB, minutes to build). It replaces the Saudi-only file.

In the **builder** terminal:

```
/app/build_world.sh
AREA=me /app/build_roads.sh
```

The `tiles` service serves them at `/world/{z}/{x}/{y}.mvt` and `/roads/{z}/{x}/{y}.mvt` without a restart.
The `style` service also serves a roads-only style at `/style.json/roads`, which Saved maps uses to keep a whole country.

## Filling holes in the satellite map

Older builds picked, for some Sentinel-2 grid squares, only scenes from the edge of a satellite pass. Those cover a
sliver of the square, so the rest of it stayed empty (square holes in the map). The builder now prefers full scenes.
To repair a finished map without building it all again, run the same command with `--fill-gaps`. It keeps every tile
that is there and only builds the missing or partly empty ones inside the country, then writes the map again:

```
AREA=ksa setsid nohup /app/build_imagery.sh --chunk-deg 3 --workers 6 --fill-gaps >> /work/imagery_fill.log 2>&1 < /dev/null &
tail -f /work/imagery_fill.log
```

It needs free disk for one more copy of the map while it runs. Lower zoom tiles past the border are now see-through
(WebP), so the app's land and sea show there instead of sand-coloured squares.

## Live location sharing

The `live` service lets friends in one group see each other's position and route in the app. There is no web page:
the map is only in the app. No accounts: a group is a long random link the app makes and the user sends by WhatsApp.

1. In Coolify give the **`live`** service the same domain as the maps with the path `/live` (port 8090), and a
   second entry for the path `/.well-known/assetlinks.json`. Android checks that file so group links open the app
   instead of the browser. Put the release signing key in `ASSETLINKS` in `docker-compose.yml` before publishing.
2. Check it: `https://YOUR-DOMAIN/live/health` should answer `{"ok":true}`.
3. Opening a group link in a browser (someone without the app) sends them to the app on Google Play.
   Set `PLAY_URL` in `docker-compose.yml` once the app id is final.

**Shared trails.** The app can also send a saved trip to friends as a link (`/live/t/<id>#<key>`). The trip is locked
on the phone (AES-GCM) and the key stays after the `#`, which browsers never send, so the server can't read it.
The app opens the full trip. A browser (or an iPhone without the app) gets a page with the end point only, and
Google Play / App Store buttons. Links are deleted when the owner turns them off, or after 90 days. For the iPhone
app later: set `AASA` and `APP_STORE_URL` in `docker-compose.yml`, and add a Coolify path entry for
`/.well-known/apple-app-site-association`.

What it keeps: each phone's name, its positions while sharing, and when it last sent. Everything about a phone is
deleted 24 hours after it last sent anything. There is no access log. A group holds up to 20 phones, and each phone
keeps at most its newest 20,000 points.

The server holds people's locations while they share. Tell the server's owner.

Test it on a PC (Python 3.10 or newer, no extra libraries): `cd live` then `python -m unittest test_live`.

## Keeping it fresh

Run the imagery build again once or twice a year. It uses the clearest scenes of the last 365 days.
If you want to keep the downloaded scenes between runs, add `--keep-cache`.

## Pointing the app at your server

The app already supports this (tested against a local copy of this server). Add one line to `secrets.properties`
next to the project's `build.gradle.kts` and rebuild:

```
MAP_SERVER_URL=https://maps.example.com
```

- With the line set, the app uses your server for the satellite map, roads, place names, trip pictures and offline downloads.
  The credits ("i" button on the map and the Settings screen) name OpenStreetMap and Copernicus Sentinel.
- Without it, the app keeps using MapTiler, as before.
- The road check ("is this point on a main road") reads the Protomaps road names, so it works with the new roads.
- For a quick test build without editing the file: `gradlew assembleDebug -PMAP_SERVER_URL=https://...`

## Limits to know

- 10 m per pixel: highways, dunes and big tracks show. Narrow tracks and small buildings do not.
- No labels or roads are drawn on the satellite map yet. The app draws them from `roads.pmtiles` and needs a font source for text.
- The tiles are public. Anyone who knows the address can load them. Add rate limiting in Coolify if that worries you.
