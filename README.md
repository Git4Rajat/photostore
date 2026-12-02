# Keepsake

**Your own private photo library, running entirely in your Azure subscription.**

[![Deploy to Azure](https://aka.ms/deploytoazurebutton)](https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fraw.githubusercontent.com%2FGit4Rajat%2Fphotostore%2Fmain%2Fdeploy%2Fazuredeploy.json/createUIDefinitionUri/https%3A%2F%2Fraw.githubusercontent.com%2FGit4Rajat%2Fphotostore%2Fmain%2Fdeploy%2FcreateUiDefinition.json)

**Already deployed?** [Upgrade to the latest release](#upgrading) with the same button, using your existing resource group and app name.

## Prerequisites

- **An Azure subscription** where you can deploy at subscription scope (Owner, or Contributor plus permission to create a resource group). The template creates its own resource group (`<appName>-rg` by default), so there's nothing to set up first.
- **A login email and password** — you choose them in the deploy form; this is how you sign in. No app registrations or admin consent needed.
- **A working email address** — used for password-reset links and for inviting other members (sent through Azure Communication Services, provisioned for you).
- **Public container images** — the button pulls prebuilt images from GHCR, so the [Publish images workflow](.github/workflows/publish-images.yml) must have run and the packages must be set to **Public** (relevant if you fork the project).
- **A modern browser** to use the app. Nothing needs to be installed locally.

The portal button deploys a fully featured library: the owner library is created for your email and wave uploads are enabled. The [Azure CLI fresh-deployment guide](deploy/fresh-wave.md) is only needed for advanced, scripted installs.

## After deploying

When the deployment finishes, open it in the Azure portal and go to **Outputs**. **`appUrl`** is your login page and homepage — open it and sign in with the email and password you chose. Bookmark it. (If share snapshots are enabled, **`homeUrl`** is the address to give to people you share with.) You can reopen **Outputs** any time from the resource group's **Settings → Deployments** page.

## Upgrading

Run the **Deploy to Azure** button again against your existing deployment. The template is incremental, so it updates the container images in place and keeps your photos and library.

[![Upgrade](https://img.shields.io/badge/Upgrade-Keepsake-0078D4?logo=microsoftazure&logoColor=white)](https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fraw.githubusercontent.com%2FGit4Rajat%2Fphotostore%2Fmain%2Fdeploy%2Fazuredeploy.json/createUIDefinitionUri/https%3A%2F%2Fraw.githubusercontent.com%2FGit4Rajat%2Fphotostore%2Fmain%2Fdeploy%2FcreateUiDefinition.json)

- Use the **same subscription, region and app name** as the original deployment.
- Re-enter your email and password. An existing login is kept as it is; the password you type here does not replace it.
- Wait until no upload is running. The update restarts the apps, which interrupts uploads in progress.
- Everyone is signed out once, because the session secret is regenerated.
- A library from an earlier release is moved to the new release automatically when that release lists it as compatible. Otherwise the apps report the library as not qualified for wave uploads, and you upgrade it with [`deploy/upgrade_wave.py`](deploy/upgrade-wave.md).

## Features

Keepsake is your own private photo library — a place to upload, browse, and
rediscover your photos without handing them to a big-tech cloud. It runs
entirely in *your* Azure subscription, so your memories stay yours.

Once your photos are in, Keepsake does the tedious work for you: it makes
fast-loading previews, reads text and locations off your pictures, tags what's
in them, recognizes the people who show up again and again, and lets you search
your whole library in plain language. You organize the rest into albums — by
hand or automatically — and share them with a link.

- **Browse & upload** your whole library in a fast, responsive gallery, with
  automatic thumbnails and support for both photos and videos.
- **Search in plain language** — type *"beach at sunset"* or *"birthday cake"*
  and Keepsake finds matching photos, not just filename matches.
- **Rate, like, and tag** photos, and filter the gallery down to exactly what
  you want (minimum rating, likes, media type, and more).
- **Organize into albums** — build them by hand or let Keepsake create *smart
  albums* automatically by place, date, person, or what's in the picture.
- **Find your people** — Keepsake groups faces into people you can name, so
  you can pull up everyone of a given person in a tap.
- **Share albums** with a public link (optionally protected by an access code),
  and let visitors download the photos.
- **Stay tidy** — Keepsake flags exact and near-duplicate uploads and surfaces
  corrupted files so your library stays clean.

Much of the heavy lifting (thumbnails, text extraction, tagging, face
detection) happens right in your browser, so your photos aren't shipped off to
a third-party AI service to be understood.

## Deep dive

### 📸 Gallery — your whole library

The gallery is the home for every photo and video you've uploaded. From here you
can:

- **Upload** new photos and videos, with automatic thumbnail generation and
  duplicate warnings if a file already exists (exact or visually similar).
- **Search your library in natural language** — semantic search understands what
  a photo *is* of, so "*dog in the snow*" works even when nothing is named that.
- **Filter** by minimum rating, minimum likes, and media type (all / photos /
  videos), and combine filters to narrow things down.
- **Rate ⭐, like ❤️, and tag 🏷️** photos as you go.
- **Select photos** to download in bulk or turn straight into a new album.

### 🗂️ Albums — organize and share

Albums are collections you curate on top of your library. On the Albums page you
can:

- **Create albums by hand** — name an album and add any photos you've selected.
- **Create smart albums automatically**, where Keepsake fills the album for you
  from a rule:
  - **By Location** — places across your library
  - **By Recent Upload** — your latest upload window
  - **By Person** — matched people from face clustering
  - **By Event/Time** — a capture-date window
  - **By Tag/Object** — AI tags and detected objects
- **Search and filter within an album** (by name, minimum rating, liked-only) to
  find a specific shot fast.
- **Share an album as a public link** — optionally locked behind an access code —
  so anyone with the link can view and download the photos, read-only.
- **Download** an entire album (or a selection) as a batch.

### 🧰 Tools — see how your photos were processed

The Tools page is the behind-the-scenes view of everything Keepsake does to
each photo after upload. Every photo runs through a set of processing stages:

- **Thumbnails** — browser-created previews
- **EXIF** — capture date and GPS metadata
- **OCR** — text extracted from the image, in your browser
- **AI vision** — tags and captions generated in your browser
- **Map tagging** — reverse-geocoding GPS into place names
- **Face detection** — detecting and clustering faces, in your browser

For each photo you can see the status of every stage at a glance, and **filter**
to find work that still needs doing — e.g. photos that *failed* a stage or that
have *no data* for a particular process (thumbnail, EXIF, OCR, AI vision, map,
or face). It's where you go to check that processing is complete or to chase
down anything that got stuck. Related: the **Corrupted uploads** view surfaces
files that couldn't be processed at all.

### 👥 People — faces, grouped and named

Keepsake detects faces and clusters photos of the same person together. On the
People page you can:

- **Browse the people** it has found, each as a cluster of face crops.
- **Name a person** so you can recognize and search for them.
- **Search** across your people, and **assign unclustered faces** that haven't
  been grouped yet.
- **Merge clusters** that are actually the same person (with an undo), and
  **split** faces that were grouped by mistake into their own cluster.
- **Confirm or reject** individual faces — mark a low-confidence detection as
  correct, or flag something that isn't really a face.

All face detection and clustering runs in your browser, so faces are recognized
without sending your photos to an outside service.

### How to use the app

This is a quick, task-by-task guide to getting the most out of Keepsake once
you're signed in.

#### Uploading photos

1. Go to the **Gallery** and click **Upload**.
2. Pick one or more photos or videos (you can drag them in).
3. Keepsake uploads each file and immediately starts processing it in the
   background — you'll see thumbnails appear as they're ready.
4. If a file is an **exact or near-duplicate** of something already in your
   library, you'll get a warning before it's added, so you can skip it.

Processing (thumbnails, text, tags, faces, location) keeps running after upload —
you don't have to wait on it. Check progress any time on the **Tools** page.

#### What the icons mean

You'll see the same icons throughout the gallery and on individual photos:

- **⭐ Stars — rating.** Click a star to rate a photo from 1 to 5. Click the same
  star again to clear the rating.
- **❤️ Heart — like.** Click to like a photo; click again to unlike. Likes are a
  quick "favorite" flag, separate from the star rating.
- **🏷️ Tag — tags.** Shows the tags on a photo. AI-generated tags appear
  automatically; you can also add your own.
- **⬇️ Download** — save the photo (or your current selection) to your device.
- **🗑️ Trash — delete** the photo from your library.
- **☑️ Select** — tick photos to act on several at once (bulk download, delete,
  or "make an album from these").
- **🔄 Spinning icon — processing on server.** Only appears if you deployed with
  "On the server" or "Both" processing (see [Choosing where AI processing
  runs](#choosing-where-ai-processing-runs)). Shows while the server (the
  `vision` app) is actively working on that photo; disappears once it finishes.

#### Filtering the gallery

Use the filter controls at the top of the Gallery to narrow things down:

- **Minimum rating** — show only photos at or above a star level.
- **Liked only** — show only photos you've hearted.
- **Media type** — all, photos only, or videos only.
- **Search** — type in plain language (*"beach at sunset"*, *"birthday cake"*)
  and Keepsake finds matching photos by what's *in* them, not just filenames.

Filters combine, so you can, for example, show only liked videos rated 4+.

#### Working with People

The **People** page groups faces that belong to the same person into a cluster
of face crops. From here you can:

- **Name a person** — click a cluster and give it a name. Once named, you can
  search for that person and use them in smart albums.
- **Assign unclustered faces** — faces that weren't confidently grouped show up
  separately; assign them to the right person.
- **Merge clusters** — if two clusters are actually the same person, merge them
  (there's an **undo** if you merge by mistake).
- **Split a cluster** — if faces were grouped together wrongly, split the odd
  ones out into their own cluster.
- **Confirm or reject faces** — confirm a low-confidence face as correct, or
  reject something that isn't really a face.
- **Search people** by name to jump straight to someone.

#### Using the Tools page (and re-running AI actions)

The **Tools** page shows every processing stage each photo goes through:

- **Thumbnails** — fast-loading previews
- **EXIF** — capture date and GPS location
- **OCR** — text read out of the image
- **AI vision** — tags and captions describing the photo
- **Map tagging** — turning GPS into a place name
- **Face detection** — finding and grouping faces

For each photo you can see the status of every stage at a glance. Use the
**filters** to find work that still needs doing — for example, photos that
**failed** a stage or have **no data** for a given process.

**Re-running a stage:** if a photo failed or gave a bad result (a missing tag, a
face that wasn't detected, wrong location), filter to the affected photos and
**re-run** that processing stage on them. This kicks off the AI action again for
those photos without touching anything else. The **Corrupted uploads** view
lists files that couldn't be processed at all.

If you deployed with **"On the server" or "Both"** processing (see [Choosing
where AI processing runs](#choosing-where-ai-processing-runs)), re-running a
stage here also queues it to the `vision` app — this is how you bulk-reprocess an
existing library server-side, with no browser tab needing to stay open.

#### Working with Albums

Albums are collections you build on top of your library.

**Create an album by hand:**

1. In the **Gallery**, select the photos you want (☑️).
2. Choose **Create album** (or "make an album from selection").
3. Give it a name — your new album now holds those photos.

**Create a smart album** (Keepsake fills it automatically from a rule) — on the
**Albums** page choose **New smart album** and pick a rule:

- **By Location** — a place from your library
- **By Recent Upload** — your latest upload window
- **By Person** — a named person from the People page
- **By Event/Time** — a capture-date window
- **By Tag/Object** — an AI tag or detected object

**Add or remove photos in an existing album:**

- **To add:** open the album (or select photos in the Gallery) and use **Add to
  album** to drop the selected photos in.
- **To remove:** open the album, select the photos you want out, and choose
  **Remove from album**. Removing a photo from an album does **not** delete it
  from your library — it only leaves that album.

**Search within an album** by name, minimum rating, or liked-only to find a
specific shot fast, and **download** the whole album (or a selection) as a batch.

#### Sharing an album

1. Open the album you want to share.
2. Choose **Share** to create a **public link**.
3. Optionally set an **access code** so only people with the code can open it.
4. Send the link. Visitors get a **read-only** view — they can browse and
   **download** the photos, but can't change anything.

To stop sharing, open the album's share settings and revoke the link.

#### Changing your password

You can change your password any time from inside the app (see your account
settings). Forgot it? Use **Forgot password?** on the login screen to get a
reset link by email — check your spam folder if it doesn't arrive.

## Technical information

### How deployment works

This provisions the whole app into your own Azure subscription from prebuilt
public container images — no build step required. The template lives at
[`deploy/`](deploy/) (`main.bicep` → compiled `azuredeploy.json`).

For a **fresh wave-enabled library**, use the
[Azure CLI fresh-deployment guide](deploy/fresh-wave.md). It pins all three
images, seeds the durable capability certificate before owner-library creation,
then enables execution and enrollment. The portal button does not run that
bootstrap sequence.

The template deploys at **subscription scope** and **creates its own resource
group** (`<appName>-rg` by default), so you're only asked for a subscription,
a region, and a few details — no need to pick or create a resource group first.

To serve the apps on your own domain (for example behind Cloudflare), see the
[custom domain guide](deploy/custom-domain.md).

### Image updates on wave-active deployments

**Updating images on a wave-active deployment is not supported.** Each
wave-owned library's capability is permanently bound, at enrollment, to the
exact image digest running on every role (`wave_policy.require_capability` —
"Library ownership cannot be rebound"). Redeploying `coreImage`, `webImage`,
or `visionImage` on an existing deployment — even an ordinary bug-fix bump,
not a deliberate wave change — immediately and permanently fails every
in-flight wave's next vision/cluster/index attempt with a generic "This app
deployment is not qualified" conflict, since the deployed image no longer
matches the sealed certificate. There is currently no tool to re-certify or
migrate an existing, populated deployment onto new images (`fresh_wave.py`
explicitly refuses to run against an existing resource group, so it can't be
reused for this). Until such a tool exists, treat a wave-enabled deployment's
images as fixed: the only supported way to pick up new code is a fresh
install via `fresh-wave.md`, not an in-place image update.

### Choosing where AI processing runs

OCR, face detection, vision tagging, and geo/reverse-geocoding can each run
**in your browser**, **on the server** (the default), or **both**. Pick this
in the deploy form's "Photo processing" dropdown (`processingMode` parameter):

| Mode | What happens |
| --- | --- |
| **In your browser** | Legacy processing mode: everything runs client-side. Requires a reasonably capable device; nothing runs until you click "Load browser AI." |
| **On the server** (default) | The browser skips this AI work. A separate `vision` container app processes every upload instead — better for low-power/mobile devices, and it's the only mode that lets you bulk-reprocess an existing library from the **Tools** page (see below) without a browser tab open. Costs more to run (`vision` needs meaningfully more CPU/memory than the rest of the deployment) and only scales up when there's work queued. Required for wave-owned libraries. |
| **Both** | Browser and server both attempt each step; whichever finishes first for a given photo wins, the other is discarded. Roughly doubles compute cost per step — useful mainly for comparing the two paths, not a typical choice. |

The `vision` app pulls a separate public image, `ghcr.io/git4rajat/photostore-ipworker` (digest-pinned)
(also gated behind the [Publish images workflow](.github/workflows/publish-images.yml)
being run and set to Public in GHCR, same as the backend/frontend images
above). It's only deployed at all when you choose "On the server" or "Both" —
in browser mode, no `vision` container app is created.

You can change this later by re-running the deployment with a different
`processingMode` value (Azure Portal → your resource group → Deployments →
Redeploy, or `az deployment group create` with the updated parameter).

### Sign-in — just set an email and password

In the deploy form you set a **login email** and **password**. That's your
sign-in — no Microsoft account, app registrations, or admin consent required.
When the deployment finishes, open the app URL and log in.

- **Forgot your password?** Use "Forgot password?" on the login screen. A reset
  link is emailed to you via Azure Communication Services (provisioned by the
  template with an Azure-managed sender domain — no DNS setup). Reset emails may
  land in your spam folder.
- **The deploy password only sets your first login.** The `owner-password`
  secret is read once, when the app creates your account; changing it later
  doesn't change your password. Use "Forgot password?" or change it in the app.
- **Right after a new install,** the app may need a minute or two before your
  login works while Azure finishes granting it access to storage. It keeps
  retrying for 15 minutes, and every sign-in or "Forgot password?" attempt
  retries too.
- **Change your password** anytime from inside the app.
- **Your email is your sign-in identity.** Set the login **email** (`OWNER_EMAIL`)
  in the deploy form — password-mode sign-in is by email + password, so an empty
  email leaves the owner unable to log in. If you deployed without one, set
  `OWNER_EMAIL` on the `<appName>-core` Container App and restart; the account
  reconciles to that address on the next boot.

### Library sharing and members

From the **Sharing** tab you can invite other people by email. Choose whether
they **join your library** (they see the same photos, as an equal member — up to
15 people including you) or **start their own** fresh library. Invitees get an
email link (valid 72 hours) to set a password and sign in. Only the library
owner can invite or remove members; any member can leave, and switching between
libraries you belong to happens from the same tab. (Sharing requires the reset
email transport above to be configured, since invites are delivered by email.)

**Advanced: Microsoft Entra SSO.** Prefer enterprise single sign-on instead of
a password? Deploy, then run [`deploy/setup-auth.sh`](deploy/setup-auth.sh) in
[Azure Cloud Shell](https://portal.azure.com) to create Entra app
registrations and switch the app to `AUTH_MODE=entra`. This requires rights to
register apps and grant admin consent in your directory. Download the script and
read it before running it; to match your deployment exactly, fetch it from your
release's tag or commit rather than `main`.

### Container images

The button pulls the public images
`ghcr.io/git4rajat/photostore-backend`, `-frontend` and `-ipworker`, pinned by
immutable `@sha256` digest (the Publish workflow rewrites the template
defaults after each qualified release), so a deployment never auto-upgrades. These
must be published (via the [Publish images workflow](.github/workflows/publish-images.yml))
and set to **Public** in GHCR before a deploy can succeed.

### Tuning how aggressively faces get merged

Whether two face crops end up in the same person cluster is controlled by a
preset, read from the `PEOPLE_CLUSTER_PRESET` environment variable (default `strictest`):

| Preset | Same-person link threshold | Behavior |
| --- | --- | --- |
| `strictest` (default) | cosine similarity ≥ 0.80 | Only very confident matches merge — favors leaving similar-looking people as separate clusters over wrongly merging them. |
| `strict` | ≥ 0.76 | Slightly looser than strictest, still errs toward false negatives. |
| `balanced` | ≥ 0.72 | Middle ground — this is the setting that best matched real calibration data in testing. |
| `loose` | ≥ 0.66 | Merges more readily, tolerating more variation in lighting/angle, at higher risk of fusing two different people. |

Switching preset (e.g. to `balanced` for more auto-merging) is just an env var
change on the Container Apps that read it (`core` and `cluster`) — no code change or redeploy of new code
needed. See `_resolve_people_cluster_config` in `backend/app.py` for the full
threshold table and the calibration script
(`backend/scripts/calibrate_face_thresholds.py`) used to derive these numbers
from real face-embedding data.

A new face must also beat the next-best person by `PEOPLE_CLUSTER_ASSIGN_MARGIN`,
so a face that fits two different people equally well starts its own person.
Above `PEOPLE_CLUSTER_ASSIGN_CERTAIN` (default 0.75) that margin is waived: a
face that close to two people is almost always one person already split in
two, and refusing it would only split them further.
